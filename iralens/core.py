# -*- coding: utf-8 -*-
"""The IraLens facade — the one and only AI-facing interface.

Everything the controlling AI can do with the Internet goes through this
class (directly, via the CLI, or via the MCP server). There is no other
entry point, and nothing below it is exposed: sources, the browser engine,
and their backends are internal implementation details.
"""

from __future__ import annotations

import math
import threading
from contextlib import contextmanager
from urllib.parse import urlsplit
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Union

from . import content_guard, errors
from .config import Config
from .engine.native import BrowserEngine
from .handoff import DEFAULT_HANDOFF_MODE, PENDING, RESOLVED, SUCCEEDED, ChallengeStore, normalize_handoff_mode, safe_report
from .model import Artifact
from .search.schema import SearchFilters, SearchOptions, SearchResponse

if TYPE_CHECKING:  # pragma: no cover
    from .research.schema import ResearchReport
    from .tasks.runner import TaskRunner
    from .tasks.schema import TaskOptions, TaskReport
    from .tasks.service import TaskService
from .security import normalize_public_http_url, public_message
from .session import Session
from .sources import ALL_SOURCES, get_source, route_url
from .sources.web import WebSource


def scan_artifact(artifact: Artifact) -> Artifact:
    """Apply the content guard to an artifact, centrally.

    The guard used to run only inside the web source, so artifacts produced
    by the Reddit, RSS and other source adapters carried **no** injection
    flags at all — a guarantee that is not central is not a guarantee.
    Every artifact now leaves this module scanned, and says so.

    Flagged content is never dropped: the flag travels with the artifact so
    the consumer can decide.
    """
    if not isinstance(artifact, Artifact):
        return artifact
    text = f"{artifact.title}\n{artifact.content}"
    flags = set(content_guard.scan(text))
    existing = artifact.provenance.get("security_flags")
    if isinstance(existing, (list, tuple)):
        flags.update(str(f) for f in existing)
    merged = sorted(flags)
    artifact.provenance["security_flags"] = merged
    artifact.provenance["scanned"] = True
    for flag in merged:
        warning = f"security:{flag}"
        if warning not in artifact.warnings:
            artifact.warnings.append(warning)
    return artifact


def searxng_capability(settings: Any) -> Dict[str, Any]:
    """The doctor capability line for the self-hosted SearXNG lane.

    Honest by construction: with no instances configured the status is
    `not_configured` — never `ok` — because the lane is pointed at nothing.
    Doctor performs no network probe, so `configured` means exactly that an
    instance is set; reachability is proven by an actual search (the backend
    tracks per-instance health and cooldowns). Instance labels are
    scheme+host(+port) only: credentials, paths and queries from a configured
    value are never echoed into a report.
    """
    labels: List[str] = []
    for instance in tuple(getattr(settings, "searxng_instances", ()) or ()):
        text = str(instance).strip()
        if not text:
            continue
        try:
            parts = urlsplit(text if "://" in text else f"https://{text}")
            host = parts.hostname or ""
            port = parts.port
        except ValueError:
            labels.append("[unparseable instance]")
            continue
        if not host:
            labels.append("[unparseable instance]")
            continue
        label = f"{parts.scheme.lower() or 'https'}://{host}"
        if port:
            label += f":{port}"
        labels.append(label)
    if not labels:
        return {
            "status": "not_configured", "configured": False, "instance_count": 0,
            "instances": [],
            "hint": ("set IRALENS_SEARXNG_INSTANCES to a private SearXNG instance "
                     "(see docs/getting-started.md); no public instances are bundled"),
        }
    return {"status": "configured", "configured": True,
            "instance_count": len(labels), "instances": labels}


class Context:
    """Shared services handed to sources (internal)."""

    def __init__(self, config: Config, session: Session, engine_factory, handoff_options=None) -> None:
        self.config = config
        self.session = session
        self._engine_factory = engine_factory
        self._handoff_options = handoff_options

    def engine(self) -> BrowserEngine:
        return self._engine_factory()

    def handoff_options(self) -> Dict[str, Any]:
        return self._handoff_options() if callable(self._handoff_options) else {}


@dataclass
class _HandoffPolicy:
    mode: str = DEFAULT_HANDOFF_MODE
    timeout: float = 900.0
    callback: Optional[Callable[[errors.HumanVerificationRequiredError], Any]] = None
    wait: Optional[bool] = None

    @property
    def blocking(self) -> bool:
        return self.wait if self.wait is not None else self.callback is not None


@dataclass
class _HandoffOperation:
    paused: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    handoffs: List[str] = field(default_factory=list)
    current: Optional[errors.HumanVerificationRequiredError] = None
    result: Any = None
    error: Optional[BaseException] = None


class IraLens:
    """One unified Internet-access system."""

    def __init__(
        self,
        config: Optional[Config] = None,
        session: Optional[Session] = None,
        *,
        handoff: Optional[str] = None,
        handoff_timeout: Optional[float] = None,
        handoff_callback: Optional[Callable[[errors.HumanVerificationRequiredError], Any]] = None,
        handoff_wait: Optional[bool] = None,
        handoff_timeout_seconds: Optional[float] = None,
        on_handoff: Optional[Callable[[errors.HumanVerificationRequiredError], Any]] = None,
        challenge_store: Optional[ChallengeStore] = None,
    ) -> None:
        self.config = config or Config()
        self.session = session or Session()
        self._engine: Optional[BrowserEngine] = None
        self.challenge_store = challenge_store or ChallengeStore()
        self._handoff_defaults: Dict[str, Any] = {"handoff": handoff,
                                                   "handoff_timeout": handoff_timeout if handoff_timeout is not None else handoff_timeout_seconds,
                                                   "handoff_callback": handoff_callback if handoff_callback is not None else on_handoff,
                                                   "handoff_wait": handoff_wait}
        self._handoff_local = threading.local()
        self._handoff_operations: Dict[str, _HandoffOperation] = {}
        self._handoff_lock = threading.RLock()
        self._context = Context(self.config, self.session, self._engine_handle, self._context_handoff)
        self._task_service: Optional[TaskService] = None
        self._task_base_factory: Optional[Callable[[], TaskRunner]] = None
        self._task_hook_factory: Optional[Callable[[], TaskRunner]] = None

    # ------------------------------------------------------------------ core
    def _engine_handle(self) -> BrowserEngine:
        if self._engine is None:
            self._engine = BrowserEngine(config=self.config, session=self.session)
        return self._engine

    def engine(self) -> BrowserEngine:
        """The shared browser engine handle (advanced/internal use)."""
        return self._engine_handle()

    def set_handoff(self, handoff: Optional[str] = None, *, timeout: Optional[float] = None,
                    callback: Optional[Callable[[errors.HumanVerificationRequiredError], Any]] = None,
                    wait: Optional[bool] = None) -> None:
        """Set per-facade defaults; explicit operation options still win."""
        if handoff is not None:
            self._handoff_defaults["handoff"] = handoff
        if timeout is not None:
            self._handoff_defaults["handoff_timeout"] = timeout
        if callback is not None:
            self._handoff_defaults["handoff_callback"] = callback
        if wait is not None:
            self._handoff_defaults["handoff_wait"] = wait
        self._policy()

    def _policy(self, handoff: Optional[str] = None, timeout: Optional[float] = None,
                callback: Optional[Callable[[errors.HumanVerificationRequiredError], Any]] = None,
                wait: Optional[bool] = None) -> _HandoffPolicy:
        from .settings import Settings

        settings = Settings.from_config(self.config)
        mode = handoff if handoff is not None else self._handoff_defaults.get("handoff")
        if mode is None:
            mode = settings.challenge_handoff
        try:
            mode = normalize_handoff_mode(mode)
        except ValueError as exc:
            raise errors.InvalidInputError(str(exc)) from exc
        seconds = timeout if timeout is not None else self._handoff_defaults.get("handoff_timeout")
        if seconds is None:
            seconds = settings.challenge_handoff_timeout_seconds
        try:
            seconds = float(seconds)
        except (TypeError, ValueError) as exc:
            raise errors.InvalidInputError("handoff timeout must be a non-negative number") from exc
        if not math.isfinite(seconds) or seconds < 0:
            raise errors.InvalidInputError("handoff timeout must be a finite non-negative number")
        cb = callback if callback is not None else self._handoff_defaults.get("handoff_callback")
        if cb is not None and not callable(cb):
            raise errors.InvalidInputError("handoff callback must be callable")
        blocking = wait if wait is not None else self._handoff_defaults.get("handoff_wait")
        return _HandoffPolicy(str(mode), seconds, cb, blocking)

    def _context_handoff(self) -> Dict[str, Any]:
        policy = getattr(self._handoff_local, "policy", None) or self._policy()
        return {"handoff": policy.mode, "handoff_timeout": policy.timeout}

    @contextmanager
    def _handoff_scope(self, policy: _HandoffPolicy, operation: Optional[_HandoffOperation]):
        previous = getattr(self._handoff_local, "policy", None), getattr(self._handoff_local, "operation", None)
        self._handoff_local.policy, self._handoff_local.operation = policy, operation
        try:
            yield
        finally:
            self._handoff_local.policy, self._handoff_local.operation = previous

    def _run_handoff(self, work: Callable[[], Any], policy: _HandoffPolicy) -> Any:
        if policy.mode == "off":
            with self._handoff_scope(policy, None):
                return work()
        if policy.callback is not None and policy.blocking is None:
            policy = _HandoffPolicy(policy.mode, policy.timeout, policy.callback, True)
        operation = _HandoffOperation()
        if policy.blocking:
            with self._handoff_scope(policy, operation):
                try:
                    operation.result = work()
                    return operation.result
                except BaseException as exc:
                    operation.error = exc
                    raise
                finally:
                    operation.done.set()

        def target() -> None:
            with self._handoff_scope(policy, operation):
                try:
                    operation.result = work()
                except BaseException as exc:
                    operation.error = exc
                finally:
                    operation.done.set()

        threading.Thread(target=target, name="iralens-human-handoff", daemon=True).start()
        while not operation.done.is_set():
            if operation.paused.is_set() and operation.current is not None:
                raise operation.current
            operation.done.wait(0.05)
        if operation.error is not None:
            raise operation.error
        return operation.result

    def _signal_callback(self, error: errors.HumanVerificationRequiredError, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, dict):
            self.challenge_resolve(error.handoff_id, answer=value.get("answer"), done=value.get("done"),
                                   cookies=value.get("cookies"), storage_state=value.get("storage_state"))
        elif value is True or (isinstance(value, str) and value.strip().lower() == "done"):
            self.challenge_resolve(error.handoff_id, done=True)
        elif value is False or (isinstance(value, str) and value.strip().lower() in ("skip", "abort")):
            self.challenge_abort(error.handoff_id)
        elif isinstance(value, str) and value.strip():
            self.challenge_resolve(error.handoff_id, answer=value)

    def _pause(self, error: errors.HumanVerificationRequiredError, resume: Callable[[], Any]) -> Any:
        policy = getattr(self._handoff_local, "policy", None) or self._policy()
        if policy.mode != "ask":
            raise error
        operation = getattr(self._handoff_local, "operation", None)
        if operation is not None:
            with self._handoff_lock:
                self._handoff_operations[error.handoff_id] = operation
                operation.handoffs.append(error.handoff_id)
                operation.current = error
                operation.paused.set()
        try:
            if policy.callback is not None:
                try:
                    self._signal_callback(error, policy.callback(error))
                except errors.InvalidInputError:
                    raise
                except Exception as exc:
                    self.challenge_store.abort(error.handoff_id)
                    record = self.challenge_store.get(error.handoff_id)
                    raise self.challenge_store.fallback(record, reason=f"operator callback failed ({type(exc).__name__})") from exc
            record = self.challenge_store.wait(error.handoff_id)
            if record.get("status") not in (RESOLVED, SUCCEEDED):
                raise self.challenge_store.fallback(record)
            try:
                return resume()
            except errors.IraLensError as exc:
                verdict = getattr(exc, "verdict", None)
                report = verdict.to_dict() if verdict is not None and hasattr(verdict, "to_dict") else verdict if isinstance(verdict, dict) else None
                self.challenge_store.finish(error.handoff_id, success=False, note=exc.message, report=report)
                raise
        finally:
            if operation is not None and operation.current is error:
                with self._handoff_lock:
                    operation.current = None

    def challenge_status(self, handoff_id: str) -> Dict[str, Any]:
        """Inspect a handoff and, in this process, its original operation."""
        record = self.challenge_store.get(handoff_id)
        with self._handoff_lock:
            operation = self._handoff_operations.get(handoff_id)
        if operation is not None:
            state: Dict[str, Any] = {"status": "completed" if operation.done.is_set() else "running"}
            if operation.current is not None and operation.current.handoff_id != handoff_id:
                state["next_handoff"] = operation.current.to_dict()
            if operation.done.is_set():
                if operation.error is not None:
                    state["status"] = "failed"
                    state["error"] = operation.error.to_dict() if isinstance(operation.error, errors.IraLensError) else {
                        "error": "internal_error", "message": public_message(operation.error)}
                elif operation.result is not None:
                    state["result"] = operation.result.to_dict() if hasattr(operation.result, "to_dict") else operation.result
                    record["result"] = state["result"]
            record["operation"] = state
        return record

    def challenge_resolve(self, handoff_id: str, answer: Optional[str] = None, done: Optional[bool] = None, *,
                         cookies: Optional[List[Dict[str, Any]]] = None,
                         storage_state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Signal an operator answer/done; the original operation resumes itself."""
        self.challenge_store.resolve(handoff_id, answer=answer, done=done, cookies=cookies, storage_state=storage_state)
        return self.challenge_status(handoff_id)

    def challenge_wait(self, handoff_id: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        """Wait for an operator signal (or the record deadline), without exposing the answer."""
        self.challenge_store.wait(handoff_id, timeout=timeout)
        return self.challenge_status(handoff_id)

    def challenge_abort(self, handoff_id: str) -> Dict[str, Any]:
        """Abort a handoff; a waiting read fails honestly and research skips it."""
        self.challenge_store.abort(handoff_id)
        return self.challenge_status(handoff_id)

    def challenges_list(self) -> List[Dict[str, Any]]:
        return self.challenge_store.list()

    def challenge_list(self) -> List[Dict[str, Any]]:
        return self.challenges_list()

    # ------------------------------------------------------------- discovery
    def search(self, query: str, limit: int = 8, backend: str = "") -> List[Artifact]:
        """Search the open web. Returns unified artifacts with provenance.

        The signature of this legacy form is deliberately unchanged. Use
        `search_api` for pagination and cross-query de-duplication, or
        `sweep` to run many queries with de-duplication applied.

        A query that names a page ("https://react.dev/learn") is a *read*
        request: the page is read and returned, because searching for the
        text of a URL returns whatever happens to rank highest for it.
        """
        named = self._read_named_page(query)
        if named is not None:
            return [named]
        source = get_source("web-search")
        assert source is not None
        params: Dict[str, Any] = {"query": query, "limit": limit, "backend": backend}
        results = source.fetch("query", params, self._context)
        results = results if isinstance(results, list) else [results]
        self.session.last_query = query
        for artifact in results:
            self.session.record_discovery(
                artifact.url, title=artifact.title, source=artifact.source,
                found_via=f"search:{query}",
            )
            scan_artifact(artifact)
        return results

    def search_api(
        self,
        query: str,
        filters: Optional[Union[Dict[str, Any], "SearchFilters"]] = None,
        options: Optional[Union[Dict[str, Any], "SearchOptions"]] = None,
    ) -> "SearchResponse":
        """Structured search: ranked results, per-engine outcomes, fallbacks,
        filter report, dedup log, cache status. `search()` stays the simple form.

        filters: date_from, date_to (yyyy-mm-dd), include_domains, exclude_domains,
                 file_type, language, region.
        options: max_results, engines, reformulate, cache (use|bypass|refresh),
                 timeout_seconds (optional provider-chain budget, capped by settings).
        """
        from .search.schema import SearchFilters as _Filters, SearchOptions as _Options

        f = filters if isinstance(filters, _Filters) else _Filters.build(**(filters or {}))
        raw = dict(options) if isinstance(options, dict) else {}
        o = options if isinstance(options, _Options) else _Options(**{
            "max_results": 8, **raw,
            "engines": tuple(raw.get("engines") or ()),
            "exclude_urls": tuple(raw.get("exclude_urls") or ()),
        })
        named = self._read_named_page(query)
        if named is not None:
            from .search.urlrequest import read_response
            response = read_response(query, named.url, named,
                                     max_chars=self._page_chars())
            self.session.last_query = query
            return response
        engine = self._search_engine()
        response = engine.search(query, filters=f, options=o, context=self._context)
        self.session.last_query = query
        from .search import to_artifacts as _to_artifacts
        for artifact in _to_artifacts(response, query):
            self.session.record_discovery(
                artifact.url, title=artifact.title, source=artifact.source,
                found_via=f"search:{query}",
            )
        return response

    def sweep(self, queries: List[str], *, limit: int = 8,
              options: Optional[Dict[str, Any]] = None) -> List[Artifact]:
        """Run several queries and return one de-duplicated corpus.

        De-duplication inside a single response cannot stop a sweep from
        returning the same pages over and over: the same URL comes back for
        the second, third and fourth query, and the result budget is spent
        on pages the caller already has. Here every URL seen in an earlier
        query is excluded from the later ones.
        """
        seen: List[str] = []
        seen_set = set()
        out: List[Artifact] = []
        for query in queries or []:
            opts = dict(options or {})
            opts["exclude_urls"] = tuple(seen)
            response = self.search_api(query, options=opts)
            from .search import to_artifacts as _to_artifacts
            for artifact in _to_artifacts(response, query):
                key = artifact.url
                if key in seen_set:
                    continue
                seen_set.add(key)
                seen.append(key)
                out.append(artifact)
        return out

    def research(self, question: str, options: Optional[Dict[str, Any]] = None, *,
                 handoff: Optional[str] = None, handoff_timeout: Optional[float] = None,
                 handoff_callback: Optional[Callable[[errors.HumanVerificationRequiredError], Any]] = None,
                 handoff_wait: Optional[bool] = None) -> "ResearchReport":
        """Multi-round research with a cited report and optional human handoff."""
        opts = dict(options or {})
        handoff = opts.pop("handoff", handoff)
        handoff_timeout = opts.pop("handoff_timeout_seconds", opts.pop("handoff_timeout", handoff_timeout))
        handoff_callback = opts.pop("handoff_callback", opts.pop("on_handoff", handoff_callback))
        handoff_wait = opts.pop("handoff_wait", handoff_wait)
        policy = self._policy(handoff, handoff_timeout, handoff_callback, handoff_wait)
        return self._run_handoff(lambda: self._research(question, opts), policy)

    def _research(self, question: str, options: Optional[Dict[str, Any]]) -> "ResearchReport":
        from .research import ResearchPlanner
        from .research.schema import ResearchOptions
        from .settings import Settings

        settings = Settings.from_config(self.config)
        opts = ResearchOptions.build(
            options,
            max_rounds=settings.research_max_rounds,
            max_queries=settings.research_max_queries,
            min_sources=settings.research_min_sources,
            max_results=settings.search_max_results,
            read_top_n=settings.research_read_top_n,
        )
        engine = self._search_engine()

        def search(text: str) -> SearchResponse:
            return engine.search(text, options=SearchOptions(max_results=opts.max_results, reformulate=False),
                                 context=self._context)

        web = get_source("web")
        assert isinstance(web, WebSource)

        def reader(url: str) -> Artifact:
            # Keep metadata: the planner records operator-verified reads in
            # its trace. The text budget is still bounded before analysis.
            max_chars = settings.research_page_chars * 4
            try:
                return web.read_url(url, self._context, mode="auto", max_chars=max_chars)
            except errors.HumanVerificationRequiredError as exc:
                handoff_id = exc.handoff_id
                return self._pause(exc, lambda: self._resume_read(web, url, max_chars, handoff_id))

        report = ResearchPlanner(settings, search, reader=reader).run(question, opts)
        self.session.last_query = question
        for src in report.sources:
            self.session.record_discovery(src["url"], title=src["title"], source="web-search",
                                          found_via=f"research:{question}")
        return report

    def task(self, request: str = "", options: Optional[Union[Dict[str, Any], "TaskOptions"]] = None, *,
             task_id: str = "", action: str = "run", answer: str = "", wait: bool = True, start: bool = True,
             planner: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
             summarizer: Optional[Callable[[Any], str]] = None,
             on_progress: Optional[Callable[[Any], None]] = None) -> "TaskReport":
        """Task-first Internet access: resolve, discover, verify, and persist progress.

        The optional planner/summarizer can propose structure or wording only;
        verification is always computed from read source passages by IraLens.
        """
        from .tasks.schema import TaskOptions
        from .tasks.service import TaskService

        opts = options if isinstance(options, TaskOptions) else TaskOptions.build(options)
        if not isinstance(wait, bool):
            raise errors.InvalidInputError("wait must be a boolean")
        if self._task_service is None:
            from .tasks.runner import TaskRunner
            from .tasks.store import TaskStore

            def search(query: str, *, engines=(), filters=None, limit=8, timeout_seconds=None, cache=True):
                from .search.schema import SearchOptions
                return self.search_api(query, filters=filters or {}, options=SearchOptions(
                    max_results=limit, engines=tuple(engines), reformulate=False,
                    timeout_seconds=timeout_seconds, cache="use" if cache else "bypass"))

            def reader(url: str, *, mode="static", max_chars=12000):
                if mode == "auto":
                    return self.open(url, mode="auto", max_chars=max_chars, handoff="off")
                return self.read(url, mode="static", max_chars=max_chars, handoff="off")

            def archive(url: str, *, timeout=8.0):
                from .search.providers.adapters.wayback import find_snapshot
                return find_snapshot(url, timeout=max(1, int(timeout)))

            store = TaskStore()
            self._task_base_factory = lambda: TaskRunner(search, reader, store=store, archive=archive)
            self._task_service = TaskService(self._task_base_factory, store=store)
        if summarizer is not None or on_progress is not None:
            # A caller can supply a new summary/progress hook without changing
            # the shared task store or the in-flight request registry.
            previous = self._task_base_factory if self._task_service.runner_factory is self._task_hook_factory else self._task_service.runner_factory
            if previous is None:
                previous = self._task_service.runner_factory
            factory = previous
            def with_hooks():
                runner = factory()
                if summarizer is not None:
                    runner.summarizer = summarizer
                if on_progress is not None:
                    runner.on_progress = on_progress
                return runner
            self._task_hook_factory = with_hooks
            self._task_service.runner_factory = with_hooks
        elif self._task_hook_factory is not None and self._task_service.runner_factory is self._task_hook_factory:
            if self._task_base_factory is not None:
                self._task_service.runner_factory = self._task_base_factory
            self._task_hook_factory = None
        report = self._task_service.task(request, opts, task_id=task_id, action=action, answer=answer, wait=wait, planner=planner, start=start)
        if request:
            self.session.last_query = request
        return report

    def _search_engine(self):
        source = get_source("web-search")
        assert source is not None
        return source.search_engine(self._context)

    def _page_chars(self) -> int:
        """How much page text a read of a named page keeps."""
        from .settings import Settings
        return max(1000, int(Settings.from_config(self.config).research_page_chars))

    def _read_named_page(self, query: str) -> Optional[Artifact]:
        """Read the page a query names, if it names one.

        Returns the artifact, or ``None`` when the query is not a read
        request, or when the page could not be read — in which case the
        search still runs and says what happened.
        """
        from .search.urlrequest import read_request

        request = read_request(query)
        if request is None:
            return None
        url, _shape = request
        try:
            return self.open(url, mode="auto", max_chars=self._page_chars())
        except Exception:
            # A page that cannot be read must not take the search down with
            # it: the caller still gets whatever the engines can find for
            # the query text, and the reason is reported to them.
            return None

    def open(
        self,
        url: str,
        mode: str = "auto",
        max_chars: int = 20000,
        discovered_from: Optional[str] = None,
        *,
        handoff: Optional[str] = None,
        handoff_timeout: Optional[float] = None,
        handoff_callback: Optional[Callable[[errors.HumanVerificationRequiredError], Any]] = None,
        handoff_wait: Optional[bool] = None,
    ) -> Artifact:
        """Open any URL; handoff can pause, call back, or wait for a human."""
        policy = self._policy(handoff, handoff_timeout, handoff_callback, handoff_wait)
        return self._run_handoff(lambda: self._open(url, mode, max_chars, discovered_from), policy)

    def _resume_read(self, web: WebSource, url: str, max_chars: int, handoff_id: str) -> Artifact:
        navigation = self.engine().resume_challenge(handoff_id)
        if not isinstance(navigation, dict):
            navigation = {}
        artifact = web.read_after_handoff(url, self._context, navigation, max_chars=max_chars)
        return self._mark_handoff_artifact(artifact, handoff_id)

    def _mark_handoff_artifact(self, artifact: Artifact, handoff_id: str) -> Artifact:
        record = self.challenge_store.get(handoff_id)
        if record.get("status") == RESOLVED:
            report = {**record.get("challenge", {}), "solver": "human-operator", "outcome": "solved", "handoff_id": handoff_id}
            record = self.challenge_store.finish(handoff_id, success=True, report=report)
        if record.get("status") == SUCCEEDED:
            stamp = record.get("read_after_operator_verification_at") or ""
            if stamp:
                artifact.metadata["read_after_operator_verification_at"] = stamp
                artifact.provenance["read_after_operator_verification_at"] = stamp
                artifact.provenance["operator_verified_at"] = stamp
            artifact.metadata["handoff_id"] = handoff_id
            artifact.provenance["handoff_id"] = handoff_id
            report = record.get("report") or {**record.get("challenge", {}), "solver": "human-operator", "outcome": "solved", "handoff_id": handoff_id}
            artifact.metadata.setdefault("challenge", safe_report(report))
            artifact.provenance.setdefault("challenge", safe_report(report))
        return artifact

    def _open(self, url: str, mode: str, max_chars: int, discovered_from: Optional[str]) -> Artifact:
        try:
            safe_url = normalize_public_http_url(url)
        except ValueError as exc:
            raise errors.SecurityBlockedError(
                "URL rejected by the security policy (only public http/https allowed)",
                detail=str(exc),
            ) from exc

        artifact: Optional[Artifact] = None
        source = route_url(safe_url)

        if mode in ("auto", "source") and source is not None:
            try:
                artifact = source.read_url(safe_url, self._context)
            except errors.HumanVerificationRequiredError as exc:
                handoff_id = exc.handoff_id

                def resume() -> Artifact:
                    navigation = self.engine().resume_challenge(handoff_id)
                    after = getattr(source, "read_after_handoff", None)
                    if callable(after):
                        result = after(safe_url, self._context, navigation)
                    else:
                        result = source.read_url(safe_url, self._context)
                    return self._mark_handoff_artifact(result, handoff_id)

                artifact = self._pause(exc, resume)
            except errors.OperationUnsupportedError:
                if mode == "source":
                    raise
            except (errors.AuthRequiredError, errors.SourceUnavailableError):
                if mode == "source":
                    raise
                # mode == "auto": fall through to the generic web path.
                artifact = None
        elif mode == "source":
            raise errors.OperationUnsupportedError(
                "no specialized source handles this URL", hint="use mode=auto or mode=browser"
            )

        if artifact is None:
            web = get_source("web")
            assert isinstance(web, WebSource)
            web_mode = "browser" if mode == "browser" else ("static" if mode == "static" else "auto")
            budget = max(1, int(max_chars))
            try:
                artifact = web.read_url(safe_url, self._context, mode=web_mode, max_chars=budget)
            except errors.HumanVerificationRequiredError as exc:
                handoff_id = exc.handoff_id
                artifact = self._pause(exc, lambda: self._resume_read(web, safe_url, budget, handoff_id))

        if discovered_from:
            artifact.discovered_from = discovered_from
        else:
            # The provenance is whatever actually surfaced this URL. The
            # session's `last_query` is only the most recent query, and
            # using it here attributes a stale search to an unrelated page.
            recorded = self.session.found_via_for(artifact.url)
            if recorded:
                artifact.discovered_from = recorded
            else:
                artifact.discovered_from = "open"

        self.session.record_open(
            artifact.url, title=artifact.title, source=artifact.source,
            method=artifact.retrieval_method,
        )
        # Central guard: every artifact that leaves the facade is scanned.
        return scan_artifact(artifact)

    def read(self, url: str, mode: str = "auto", **kwargs: Any) -> Artifact:
        """Read a page (static-reader-first shorthand for `open`)."""
        if mode == "auto":
            mode = "static"
        return self.open(url, mode=mode, **kwargs)

    def scrape(self, urls: List[str], mode: str = "static") -> List[Any]:
        """Bulk-read many URLs; per-URL failures never abort the batch.

        Returns one entry per URL: an `Artifact` on success, or the unified
        error dict on failure.
        """
        results: List[Any] = []
        for url in urls:
            try:
                results.append(self.open(url, mode=mode))
            except errors.IraLensError as exc:
                results.append({"url": url, **exc.to_dict()})
        return results

    # ------------------------------------------------------- source registry
    def fetch(self, source: str, op: str, **params: Any) -> Union[Artifact, List[Artifact], Any]:
        """Run a specialized source operation: fetch('github','search_repos',query=...)."""
        src = get_source(source)
        if src is None:
            raise errors.OperationUnsupportedError(
                f"unknown source '{source}'",
                hint=f"available: {', '.join(s.name for s in ALL_SOURCES)}",
            )
        result = src.fetch(op, params, self._context)
        items = result if isinstance(result, list) else [result] if isinstance(result, Artifact) else []
        for item in items:
            if isinstance(item, Artifact) and item.url:
                self.session.record_discovery(
                    item.url, title=item.title, source=item.source,
                    found_via=f"source:{source}:{op}",
                )
                scan_artifact(item)
        return result

    def sources(self) -> List[Dict[str, Any]]:
        """Catalog of specialized sources with their operations."""
        return [
            {
                "name": s.name,
                "description": s.description,
                "tier": s.tier,
                "operations": {
                    op: spec.get("description", "") for op, spec in s.operations.items()
                },
            }
            for s in ALL_SOURCES
        ]

    def source_status(self) -> Dict[str, Any]:
        """Health of every source (one doctor for the whole system)."""
        out: Dict[str, Any] = {}
        for s in ALL_SOURCES:
            try:
                health = s.health(self._context)
            except Exception as exc:
                out[s.name] = {"status": "error", "message": public_message(exc)}
                continue
            out[s.name] = health.to_dict()
        return out

    def providers_status(self) -> Dict[str, Any]:
        """Provider mesh catalog + quota spend (M1).

        Keys are reported as set/not-set — never their values. Quota spend is
        local state (`~/.iralens/state/provider-quota.json`); nothing here
        phones home.
        """
        from .search.providers import QuotaTracker, build_default_registry
        from .search.providers.adapters import build_mesh_backends
        from .settings import Settings

        settings = Settings.from_config(self.config)
        registry = build_default_registry(
            build_mesh_backends(),
            configured={
                "brave": bool(settings.brave_api_key.strip()),
                "tavily": bool(settings.tavily_api_key.strip()),
                "google-pse": bool(settings.google_pse_api_key.strip()
                                   and settings.google_pse_cx.strip()),
                "searxng": bool(settings.searxng_instances),
            })
        return {
            "providers": registry.describe(),
            "quota": QuotaTracker().snapshot(registry.specs()),
            "set_keys": {
                "brave_api_key": bool(settings.brave_api_key.strip()),
                "tavily_api_key": bool(settings.tavily_api_key.strip()),
                "google_pse_api_key": bool(settings.google_pse_api_key.strip()),
                "google_pse_cx": bool(settings.google_pse_cx.strip()),
            },
            "hint": "set a key with `iralens configure <key>=<value>`",
        }

    def doctor(self) -> Dict[str, Any]:
        """Unified capability report: engine, PDF tools and every source."""
        from .extract import pdf_capabilities
        from .settings import Settings

        engine_health = self._engine_handle().health()
        settings = Settings.from_config(self.config)
        pdf_health = pdf_capabilities(ocr_enabled=settings.pdf_ocr_enabled)
        policy = self._policy()
        reported = self._engine_handle().handoff_status() if hasattr(self._engine_handle(), "handoff_status") else {}
        supported = reported.get("supported") if isinstance(reported, dict) else None
        handoff = {"supported": supported, "available": engine_health.get("status") == "ok" and supported is True,
                   "mode": policy.mode, "enabled": policy.mode == "ask", "timeout_seconds": policy.timeout,
                   "screenshot": reported.get("screenshot", "dom") if supported else None, "pixel_perfect": False,
                   "note": ("captures visible page text, controls and images; cross-origin iframe content is not rendered; "
                            "no automatic solving, and only captcha/bot_challenge are eligible" if supported else
                            "the selected engine has not confirmed human handoff support")}
        return {"browser": engine_health, "pdf": pdf_health, "human_handoff": handoff,
                "searxng": searxng_capability(settings),
                "sources": self.source_status(), "providers": self.providers_status()}

    # ---------------------------------------------------------------- browser
    def navigate(self, url: str, wait_until: str = "load", *, handoff: Optional[str] = None,
                 handoff_timeout: Optional[float] = None,
                 handoff_callback: Optional[Callable[[errors.HumanVerificationRequiredError], Any]] = None,
                 handoff_wait: Optional[bool] = None) -> Any:
        policy = self._policy(handoff, handoff_timeout, handoff_callback, handoff_wait)
        return self._run_handoff(lambda: self._navigate(url, wait_until), policy)

    def _navigate(self, url: str, wait_until: str) -> Any:
        try:
            safe_url = normalize_public_http_url(url)
        except ValueError as exc:
            raise errors.SecurityBlockedError("URL rejected by the security policy") from exc
        options = self._context_handoff()
        try:
            if options["handoff"] == "ask":
                result = self.engine().navigate(safe_url, wait_until=wait_until, handoff="ask",
                                                 handoff_timeout=options["handoff_timeout"])
            else:
                result = self.engine().navigate(safe_url, wait_until=wait_until, handoff="off")
        except errors.HumanVerificationRequiredError as exc:
            handoff_id = exc.handoff_id
            result = self._pause(exc, lambda: self.engine().resume_challenge(handoff_id))
        current = self.engine().current_url_title()
        self.session.record_open(
            current.get("url") or safe_url, title=current.get("title", ""),
            source="web", method="browser",
        )
        return result

    def back(self) -> Any:
        return self.engine().back()

    def forward(self) -> Any:
        return self.engine().forward()

    def reload(self) -> Any:
        return self.engine().reload()

    def snapshot(self, max_chars: int = 4000) -> Any:
        return self.engine().snapshot(max_chars)

    def page_markdown(self, max_chars: int = 20000) -> Any:
        return self.engine().markdown(max_chars)

    def links(self, limit: int = 100, internal_only: bool = False) -> Any:
        return self.engine().links(limit, internal_only)

    def click(self, selector: str) -> Any:
        return self.engine().click(selector)

    def fill(self, selector: str, value: str) -> Any:
        return self.engine().fill(selector, value)

    def type_text(self, text: str, selector: Optional[str] = None) -> Any:
        return self.engine().type_text(text, selector)

    def press_key(self, key: str, selector: Optional[str] = None) -> Any:
        return self.engine().press_key(key, selector)

    def select_option(self, selector: str, value: str) -> Any:
        return self.engine().select_option(selector, value)

    def scroll(self, direction: str = "down", amount: Optional[int] = None, selector: Optional[str] = None) -> Any:
        return self.engine().scroll(direction, amount, selector)

    def evaluate_js(self, expression: str) -> Any:
        return self.engine().evaluate_js(expression)

    def wait_for(self, selector: str, timeout: int = 30) -> Any:
        return self.engine().wait_for(selector, timeout)

    def wait_for_text(self, text: str, timeout: int = 30) -> Any:
        return self.engine().wait_for_text(text, timeout)

    def find_in_page(self, query: str, case_sensitive: bool = False) -> Any:
        return self.engine().find_in_page(query, case_sensitive)

    def forms_detect(self) -> Any:
        return self.engine().forms_detect()

    def forms_fill(self, values: Dict[str, str]) -> Any:
        return self.engine().forms_fill(values)

    def extract(self, schema: Dict[str, str]) -> Any:
        return self.engine().extract(schema)

    def count(self, selector: str) -> Any:
        return self.engine().count(selector)

    def attribute(self, selector: str, name: str) -> Any:
        return self.engine().attribute(selector, name)

    def interactive_elements(self) -> Any:
        return self.engine().interactive_elements()

    def screenshot(self, path: Optional[str] = None, width: Optional[int] = None, height: Optional[int] = None) -> Any:
        block = self.engine().screenshot(width, height)
        if path:
            saved = self.engine().save_media(block, Path(path).expanduser())
            return {"path": str(saved), "bytes": saved.stat().st_size}
        return block

    def pdf(self, path: Optional[str] = None, landscape: bool = False) -> Any:
        block = self.engine().pdf(landscape)
        if path:
            saved = self.engine().save_media(block, Path(path).expanduser())
            return {"path": str(saved), "bytes": saved.stat().st_size}
        return block

    # ------------------------------------------------------------ cookies etc
    def cookies_get(self) -> Any:
        return self.engine().cookies_get()

    def cookies_set(self, name: str, value: str, domain: str = "", path: str = "/", *,
                    secure: Optional[bool] = None, http_only: Optional[bool] = None,
                    same_site: Optional[str] = None, expires: Optional[int] = None) -> Any:
        if secure is None and http_only is None and same_site is None and expires is None:
            return self.engine().cookies_set(name, value, domain, path)
        return self.engine().cookies_set(name, value, domain, path, secure=secure, http_only=http_only,
                                         same_site=same_site, expires=expires)

    def cookies_clear(self) -> Any:
        return self.engine().cookies_clear()

    def storage_state(self) -> Any:
        return self.engine().storage_state()

    def set_storage_state(self, state: Dict[str, Any]) -> Any:
        result = self.engine().set_storage_state(state)
        if self.session is not None:
            state = self.engine().storage_state()
            if isinstance(state, dict) and state:
                self.session.save_engine_state(state)
        return result

    def network_log(self) -> Any:
        return self.engine().network_log()

    def console_log(self) -> Any:
        return self.engine().console_log()

    # ------------------------------------------------------------------- tabs
    def tab_new(self, url: Optional[str] = None) -> Any:
        if url:
            url = normalize_public_http_url(url)
        return self.engine().tab_new(url)

    def tab_list(self) -> Any:
        return self.engine().tab_list()

    def tab_switch(self, tab_id: str) -> Any:
        return self.engine().tab_switch(tab_id)

    def tab_close(self, tab_id: str) -> Any:
        return self.engine().tab_close(tab_id)

    # ----------------------------------------------------------------- system
    def session_state(self) -> Dict[str, Any]:
        return self.session.snapshot()

    def reset_session(self) -> None:
        self.session.reset()

    def configure(self, key: str, value: str) -> None:
        self.config.set(key, value)

    def close(self) -> None:
        with self._handoff_lock:
            ids = list(self._handoff_operations)
        for handoff_id in ids:
            try:
                if self.challenge_store.get(handoff_id).get("status") == PENDING:
                    self.challenge_store.abort(handoff_id)
            except Exception:
                pass
        with self._handoff_lock:
            operations = list({id(op): op for op in self._handoff_operations.values()}.values())
        for operation in operations:
            operation.done.wait(0.5)
        if self._engine is not None:
            self._engine.close()
            self._engine = None

    def __enter__(self) -> "IraLens":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()
