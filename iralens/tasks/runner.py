# -*- coding: utf-8 -*-
"""Bounded task execution: discover widely, verify narrowly, retain evidence."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, wait
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

from ..errors import IraLensError
from ..model import utc_now_iso
from ..search.urls import canonical_url, domain_of
from .evidence import dates, directory_domain, evaluate, identity, links, resolve
from .schema import TaskOptions, TaskPlan, TaskReport, TaskRequirement
from .store import LOOKUPS, SingleFlight, TaskStore


class _Deadline(Exception):
    pass


def _parallel(items: List[Any], fn: Callable[[Any], Any], *, limit: int, deadline: Optional[float]) -> Iterator[Tuple[Any, Any]]:
    """Yield independent results as they finish; do not wait for irrelevant slow work."""
    if not items:
        return
    queued = list(enumerate(items))
    active: Dict[Future, Tuple[int, Any]] = {}

    def worker(item: Any, future: Future) -> None:
        try:
            value = fn(item)
            if not future.cancelled():
                future.set_result(value)
        except BaseException as exc:
            if not future.cancelled():
                try:
                    future.set_exception(exc)
                except Exception:
                    pass

    def start_more() -> None:
        while queued and len(active) < max(1, limit):
            if deadline is not None and time.monotonic() >= deadline:
                break
            index, item = queued.pop(0)
            future: Future = Future()
            active[future] = (index, item)
            threading.Thread(target=worker, args=(item, future), daemon=True, name="iralens-task-lookup").start()

    try:
        start_more()
        while active or queued:
            if not active:
                if queued:
                    _, item = queued.pop(0)
                    yield item, _Deadline()
                break
            remaining = max(0.001, deadline - time.monotonic()) if deadline is not None else None
            done, _ = wait(active, timeout=remaining, return_when=FIRST_COMPLETED)
            if not done:
                for future, (_, item) in list(active.items()):
                    future.cancel()
                    yield item, _Deadline()
                active.clear()
                break
            for future in sorted(done, key=lambda value: active[value][0]):
                _, item = active.pop(future)
                try:
                    value = future.result()
                except Exception as exc:
                    value = exc
                yield item, value
            start_more()
    finally:
        for future in active:
            future.cancel()


def _get(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _result_url(value: Any) -> str:
    return str(_get(value, "canonical_url", "") or _get(value, "url", "") or "")


def _root(url: str) -> str:
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return ""
        return urlunsplit((parts.scheme, parts.netloc, "/", "", ""))
    except ValueError:
        return ""


def _facts_complete(report: TaskReport) -> bool:
    return bool(report.plan.requirements) and all(r.status == "verified" for r in report.plan.requirements)


def _yes_no_shipping(request: str) -> bool:
    return bool(re.search(r"\b(does|do|can|did|will|is)\b", request, re.IGNORECASE) and
                not re.search(r"\b(find|list|show|give|identify|recommend)\b", request, re.IGNORECASE))


def _vendor_domain(url: str) -> str:
    host = domain_of(url)
    if directory_domain(url):
        return host
    labels = host.split(".")
    if len(labels) > 2 and labels[0] in ("www", "www2", "shop", "store", "m", "catalog", "en"):
        return ".".join(labels[1:])
    return host


def _name(value: Any) -> str:
    title = str(_get(value, "title", "") or "")
    if title:
        title = re.split(r"\s+[|–—-]\s+", title, maxsplit=1)[0]
        title = re.split(r"\s+(?:shipping|delivery|supplier|manufacturer|distributor|vendor|catalog|products?)\b", title, maxsplit=1, flags=re.IGNORECASE)[0]
        if title.strip():
            return title.strip()[:120]
    host = domain_of(_result_url(value)).split(".")[0]
    return host.replace("-", " ").title() if host else ""


def _policy_urls(url: str) -> List[str]:
    root = _root(url)
    if not root:
        return []
    path = urlsplit(url).path.lower()
    guesses = [root + "shipping-policy", root + "delivery-policy", root + "pages/shipping-policy"]
    if re.search(r"shipping|delivery|serviceab|faq|polic|coverage", path):
        return list(dict.fromkeys([url, *guesses]))
    return guesses


def _official_urls(url: str) -> List[str]:
    root = _root(url)
    if not root:
        return []
    host = domain_of(url)
    if host == "github.com":
        parts = [p for p in urlsplit(url).path.split("/") if p]
        if len(parts) >= 2:
            base = f"https://github.com/{parts[0]}/{parts[1]}"
            return [base + "/releases", base + "/releases.atom"]
    return [root + "releases", root + "news", root + "feed"]


def _failure(exc: Exception) -> str:
    if isinstance(exc, _Deadline) or isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, IraLensError):
        code = getattr(exc, "error_type", "")
        detail = str(getattr(exc, "detail", "") or "")
        if code in ("verification_required", "human_verification_required", "authentication_required", "rate_limited"):
            return "blocked"
        if code == "timeout":
            return "timeout"
        if code == "page_unavailable" and ("404" in detail or "not found" in detail.casefold() or "soft_404" in detail):
            return "not_found"
        if code == "blocked_by_security_policy":
            return "blocked"
        text = f"{detail} {str(exc)}".casefold()
        if any(word in text for word in ("403", "429", "captcha", "blocked", "verification", "forbidden", "unauthorized", "bot check", "access denied")):
            return "blocked"
        return "failed"
    text = str(exc).casefold()
    if "404" in text or "not found" in text:
        return "not_found"
    if any(word in text for word in ("403", "429", "captcha", "blocked", "verification", "forbidden", "unauthorized")):
        return "blocked"
    return "failed"


def _is_result(value: Any) -> bool:
    return bool(_result_url(value))


def _search_status(value: Any, items: List[Any]) -> str:
    if items:
        return "results"
    outcomes = _get(value, "outcomes", []) or []
    kinds = [str(_get(outcome, "kind", "")) for outcome in outcomes]
    if any(kind in ("ok", "empty") for kind in kinds):
        return "empty"
    if any(kind in ("captcha", "rate_limited", "verification_required", "authentication_required", "http_403", "blocked") for kind in kinds):
        return "blocked"
    if "budget_exhausted" in kinds or _get(value, "no_results_reason", "") == "budget_exhausted":
        return "timeout"
    if _get(value, "no_results_reason", "") == "engines_failed" or (kinds and all(kind not in ("ok", "empty") for kind in kinds)):
        return "failed"
    return "empty"


def _route_key(route: Dict[str, Any]) -> str:
    if route.get("query"):
        data = {"query": " ".join(str(route.get("query", "")).split()).casefold(),
                "engines": sorted(route.get("engines", [])), "filters": route.get("filters") or {}}
    else:
        data = {k: route.get(k) for k in ("role", "url")}
    return json.dumps(data, sort_keys=True, default=str)


def _evidence_id(item: Dict[str, Any]) -> str:
    value = f"{item.get('url', '')}\x00{item.get('passage', '')}\x00{item.get('requirement_id', '')}"
    return "e" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


class TaskRunner:
    """A deterministic downstream agent; optional AI may summarize, never certify."""

    def __init__(self, search: Callable[..., Any], reader: Callable[..., Any], *, store: Optional[TaskStore] = None,
                 archive: Optional[Callable[..., Any]] = None, summarizer: Optional[Callable[[TaskReport], str]] = None,
                 singleflight: Optional[SingleFlight] = None, on_progress: Optional[Callable[[TaskReport], None]] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.search = search
        self.reader = reader
        self.store = store
        self.archive = archive
        self.summarizer = summarizer
        self.singleflight = singleflight or LOOKUPS
        self.on_progress = on_progress
        self.clock = clock
        self._report_lock = threading.RLock()
        self._run_started: Optional[float] = None
        self._base_elapsed = 0.0

    def run(self, report: TaskReport, options: TaskOptions) -> TaskReport:
        if report.plan.question:
            report.status = "clarification_needed"
            report.verification_status = "clarification_needed"
            report.next_actions = ["answer_clarification"]
            report.progress = {"verified": 0, "target": self._target(report.plan)}
            report.updated_at = utc_now_iso()
            self._save(report)
            return report
        report.status = "running"
        report.next_actions = ["status", "continue", "accept_partial"]
        report.budget = {**report.budget, "max_seconds": options.max_seconds,
                         "max_queries": options.max_queries, "max_reads": options.max_reads,
                         "browser": options.browser, "elapsed_seconds": report.budget.get("elapsed_seconds", 0.0)}
        started = self.clock()
        self._run_started = started
        self._base_elapsed = float(report.budget.get("elapsed_seconds", 0.0))
        deadline = started + options.max_seconds
        state: Dict[str, Any] = {"queries": 0, "reads": 0, "merged": 0, "seen_routes": set(), "seen_urls": set(), "started": started,
                                  "deadline": deadline, "options": options, "report": report, "lock": threading.RLock(), "closed": False}
        if not options.refresh:
            for attempt in report.attempts:
                if attempt.get("key") and attempt.get("status") not in ("timeout", "started"):
                    state["seen_routes"].add(attempt["key"])
                if attempt.get("url") and attempt.get("status") not in ("timeout", "started"):
                    state["seen_urls"].add(canonical_url(attempt["url"]) or attempt["url"])
        self._notify(report)
        try:
            self._execute(report, options, state)
        except _Deadline:
            report.error = ""
        except Exception as exc:
            report.error = type(exc).__name__
        finally:
            self._finish(report, options, state)
        self._save(report)
        return report

    def _save(self, report: TaskReport) -> None:
        if self.store:
            self.store.save(report)

    def _notify(self, report: TaskReport) -> None:
        if self._run_started is not None:
            report.budget["elapsed_seconds"] = round(self._base_elapsed + self.clock() - self._run_started, 4)
        report.updated_at = utc_now_iso()
        self._save(report)
        if self.on_progress:
            try:
                self.on_progress(report)
            except Exception:
                pass

    def _target(self, plan: TaskPlan) -> int:
        if plan.kind == "commercial":
            for requirement in plan.requirements:
                if requirement.kind == "shipping":
                    return requirement.target
        return len(plan.requirements) or 1

    def _progress(self, report: TaskReport) -> None:
        if report.plan.kind == "commercial":
            verified = len([c for c in report.candidates if c.get("status") == "verified"])
            if _yes_no_shipping(report.request):
                negative = len([c for c in report.candidates if c.get("shipping_status") == "contradicted"])
                if verified and negative:
                    verified = 0
                elif not verified:
                    verified = negative
        else:
            verified = len([r for r in report.plan.requirements if r.status == "verified"])
        report.progress = {"verified": verified, "target": self._target(report.plan),
                           "candidates": len(report.candidates), "evidence": len(report.evidence)}

    def _attempt(self, report: TaskReport, role: str, *, url: str = "", query: str = "", engines: Optional[List[str]] = None,
                 status: str = "", key: str = "", detail: str = "", merged: bool = False) -> None:
        row = {"role": role, "url": url, "query": query, "engines": list(engines or []), "status": status,
               "key": key, "detail": detail, "merged": merged, "at": utc_now_iso()}
        with self._report_lock:
            if key:
                for old in report.attempts:
                    if old.get("key") == key and old.get("url") == url:
                        if old.get("status") == status:
                            return
                        if old.get("status") == "started" and status != "started":
                            old.update(row)
                            return
            report.attempts.append(row)

    def _read(self, report: TaskReport, state: Dict[str, Any], url: str, role: str, *, force: bool = False) -> Any:
        options: TaskOptions = state["options"]
        if not url or not url.startswith(("http://", "https://")):
            return None
        key = canonical_url(url) or url
        with state["lock"]:
            if key in state["seen_urls"] and not force:
                return None
            if state["reads"] >= options.max_reads:
                return _Deadline()
            if self.clock() >= state["deadline"]:
                return _Deadline()
            state["reads"] += 1
            state["seen_urls"].add(key)
        if self.store and options.cache and not options.refresh:
            cached = self.store.evidence(report.plan.kind, report.plan.entity, url, request=report.request)
            if cached:
                self._attempt(report, role, url=url, status="cache_hit", key=f"read:{key}:{role}", detail="local evidence within freshness limit")
                first = cached[0]
                return {"url": url, "title": first.get("title", ""), "content": "\n".join(i.get("passage", "") for i in cached),
                        "retrieved_at": first.get("retrieved_at", ""), "metadata": {"published_at": first.get("published_at", ""),
                        "modified_at": first.get("modified_at", ""), "date_kind": first.get("date_kind", ""), "cache": "evidence"}}
        mode = "auto" if options.browser else "static"
        self._attempt(report, role, url=url, status="started", key=f"read:{key}:{role}")
        try:
            value, merged = self.singleflight.run(f"read:{mode}:{key}", lambda: self.reader(url, mode=mode, max_chars=12000))
            if state.get("closed"):
                return value
            if merged:
                with state["lock"]:
                    state["merged"] += 1
            if isinstance(value, Exception):
                raise value
            if isinstance(value, dict) and value.get("error"):
                raise RuntimeError(str(value["error"]))
            if not (isinstance(value, str) and value.strip() or _get(value, "content", "") or _get(value, "text", "")):
                self._attempt(report, role, url=url, status="empty", key=f"read:{key}:{role}", merged=merged)
                return None
            metadata = _get(value, "metadata", {}) or {}
            if isinstance(metadata, dict) and (metadata.get("archive") or str(_get(value, "retrieval_method", "")).startswith("archive:")):
                self._attempt(report, role, url=url, status="archive", key=f"read:{key}:{role}", merged=merged)
                self._attempt(report, "archive", url=url, status="read", key=f"archive:{key}", merged=merged)
            else:
                self._attempt(report, role, url=url, status="read", key=f"read:{key}:{role}", merged=merged)
            return value
        except Exception as exc:
            if not state.get("closed"):
                status = _failure(exc)
                self._attempt(report, role, url=url, status=status, key=f"read:{key}:{role}", detail=type(exc).__name__)
            return exc

    def _search(self, report: TaskReport, state: Dict[str, Any], route: Dict[str, Any]) -> Any:
        options: TaskOptions = state["options"]
        key = _route_key(route)
        with state["lock"]:
            if key in state["seen_routes"]:
                return None
            if state["queries"] >= options.max_queries:
                return _Deadline()
            if self.clock() >= state["deadline"]:
                return _Deadline()
            state["queries"] += 1
            state["seen_routes"].add(key)
        query = route.get("query", "")
        engines = list(route.get("engines", []))
        filters = dict(route.get("filters") or {})
        timeout = min(options.per_lookup_seconds, max(0.001, state["deadline"] - self.clock()))
        self._attempt(report, route.get("role", "search"), query=query, engines=engines, status="started", key=key)
        try:
            flight_key = "search:" + key + f":{options.max_candidates}:{options.cache and not options.refresh}"
            value, merged = self.singleflight.run(flight_key, lambda: self.search(query, engines=engines, filters=filters,
                                                   limit=options.max_candidates, timeout_seconds=timeout, cache=options.cache and not options.refresh))
            if state.get("closed"):
                return value
            if merged:
                with state["lock"]:
                    state["merged"] += 1
            if isinstance(value, Exception):
                raise value
            items = _get(value, "results", []) or []
            if isinstance(items, list):
                self._attempt(report, route.get("role", "search"), query=query, engines=engines,
                              status=_search_status(value, items), key=key, merged=merged)
            else:
                self._attempt(report, route.get("role", "search"), query=query, engines=engines,
                              status=_search_status(value, []), key=key, merged=merged)
            return value
        except Exception as exc:
            if not state.get("closed"):
                status = _failure(exc)
                self._attempt(report, route.get("role", "search"), query=query, engines=engines,
                              status=status, key=key, detail=type(exc).__name__)
            return exc

    def _route(self, report: TaskReport, state: Dict[str, Any], route: Dict[str, Any]) -> Any:
        if route.get("url"):
            return self._read(report, state, route["url"], route.get("role", "primary"))
        return self._search(report, state, route)

    def _add_evidence(self, report: TaskReport, requirement: TaskRequirement, value: Any, role: str,
                      *, candidate_url: str = "") -> List[Dict[str, Any]]:
        if isinstance(value, Exception) or not value:
            return []
        if isinstance(value, str):
            value = {"content": value, "url": candidate_url, "title": "", "retrieved_at": utc_now_iso()}
        if isinstance(value, dict) and not value.get("url") and candidate_url:
            value = {**value, "url": candidate_url}
        items = evaluate(requirement, value, role=role, entity=report.plan.entity, request=report.request, candidate_url=candidate_url)
        if not items:
            return []
        existing = {item["id"]: item for item in report.evidence}
        added = []
        for item in items:
            item["id"] = _evidence_id(item)
            if item["id"] not in existing:
                report.evidence.append(item)
                existing[item["id"]] = item
            added.append(existing[item["id"]])
        return added

    def _remember(self, report: TaskReport, item: Dict[str, Any]) -> None:
        if not self.store or item.get("source_type") not in ("primary", "archive"):
            return
        role = item.get("role", "primary")
        if role not in ("primary", "policy", "official_route", "official_feed", "catalog", "archive", "independent", "discovery", "registry", "official_discovery", "papers"):
            return
        self.store.remember_evidence(report.plan.kind, report.plan.entity, item, request=report.request)
        if item.get("source_type") == "primary" and role in ("independent", "discovery", "registry", "official_discovery", "papers"):
            role = "primary"
        row = self.store.remember(report.plan.kind, report.plan.entity, item.get("url", ""), role)
        if row and not any(r.get("url") == row.get("url") and r.get("role") == row.get("role") for r in report.routes):
            report.routes.append({k: row.get(k) for k in ("url", "domain", "role", "ttl_seconds", "last_success_iso", "uses")})

    def _analyze(self, report: TaskReport, requirement: TaskRequirement) -> None:
        items = [i for i in report.evidence if i.get("requirement_id") == requirement.id]
        status, chosen, conflicts = resolve(items)
        if status == "not_found":
            return
        if requirement.kind == "release" and not requirement.date and status == "verified":
            dated = [item for item in chosen if item.get("published_at")]
            if dated:
                chosen = [max(dated, key=lambda item: item["published_at"])]
        if status == "contradicted" and requirement.kind == "shipping" and requirement.target == 1 and _yes_no_shipping(report.request):
            requirement.status = "verified"
            requirement.reason = "The primary source explicitly says shipping is not available; the negative answer is verified."
        elif status == "contradicted" and requirement.expected is False and requirement.kind in ("fact", "custom"):
            requirement.status = "verified"
            requirement.reason = "A read source explicitly negates the requested claim."
        elif status == "contradicted":
            requirement.status = "not_found"
            requirement.reason = "Primary evidence explicitly contradicts eligibility; this is not an eligible candidate."
        else:
            requirement.status = status
            requirement.reason = "A read source passage supports the claim." if status == "verified" else "Sources disagree; no original dated document settles the conflict."
        requirement.evidence_ids = list(dict.fromkeys(i["id"] for i in chosen))
        for conflict in conflicts:
            conflict["requirement_id"] = requirement.id
            if conflict not in report.conflicts:
                report.conflicts.append(conflict)
        for item in chosen:
            self._remember(report, item)

    def _execute(self, report: TaskReport, options: TaskOptions, state: Dict[str, Any]) -> None:
        if self.store and (options.cache or options.refresh):
            remembered = self.store.routes(report.plan.kind, report.plan.entity)
            due = self.store.due(report.plan.kind, report.plan.entity, limit=options.max_refresh)
            for row in remembered:
                if row not in report.routes:
                    report.routes.append({k: row.get(k) for k in ("url", "domain", "role", "ttl_seconds", "last_success_iso", "uses")})
            selected = (remembered if options.refresh else [row for row in remembered if row not in due])[:options.max_refresh if options.refresh else len(remembered)]
            if not options.refresh:
                selected.extend(due)
            for row in selected:
                if any(r.get("url") == row.get("url") for r in report.plan.routes):
                    continue
                self.store.touch(row)
                report.plan.routes.insert(0, {"role": row.get("role", "primary"), "url": row.get("url", "")})
        if report.plan.kind == "commercial":
            self._commercial(report, options, state)
        else:
            self._facts(report, options, state)

    def _facts(self, report: TaskReport, options: TaskOptions, state: Dict[str, Any]) -> None:
        routes = list(report.plan.routes)
        primary = [r for r in routes if r.get("url")]
        discovery = [r for r in routes if not r.get("url") and r.get("role") != "sitemap"]
        recovery = [r for r in routes if r.get("role") == "sitemap"]
        if primary:
            for route, value in _parallel(primary, lambda r: self._route(report, state, r), limit=options.concurrency, deadline=state["deadline"]):
                if isinstance(value, _Deadline):
                    break
                self._fact_value(report, route, value, route.get("url", ""))
                if _facts_complete(report):
                    break
            self._progress(report)
            self._notify(report)
        if _facts_complete(report):
            return
        for route, value in _parallel(discovery, lambda r: self._route(report, state, r), limit=options.concurrency, deadline=state["deadline"]):
            if isinstance(value, _Deadline):
                break
            if isinstance(value, Exception):
                continue
            for hit in (_get(value, "results", []) or [])[:options.max_candidates]:
                if not _is_result(hit):
                    continue
                if not self._matches_entity(report, hit):
                    url = _result_url(hit)
                    self._attempt(report, "entity_recovery", url=url, status="wrong_entity", key=f"entity:{url}", detail="discarded wrong identifier or airport")
                    continue
                url = _result_url(hit)
                if not any(c.get("url") == url for c in report.candidates):
                    report.candidates.append({"name": _name(hit), "url": url, "status": "lead", "evidence_ids": [], "source": route.get("role", "discovery")})
            self._progress(report)
            self._notify(report)
            leads = [c for c in report.candidates if c.get("status") == "lead"]
            for candidate, page in _parallel(leads, lambda c: self._read(report, state, c["url"], c.get("source", "discovery")), limit=options.concurrency, deadline=state["deadline"]):
                if isinstance(page, _Deadline):
                    break
                self._fact_value(report, {"role": candidate.get("source", "discovery")}, page, candidate["url"])
                candidate["status"] = "read" if not isinstance(page, Exception) and page else "read_failed"
                self._notify(report)
                if _facts_complete(report):
                    break
            if _facts_complete(report):
                break
        if _facts_complete(report):
            return
        candidates = [c for c in report.candidates if c.get("status") == "lead"]
        for candidate, value in _parallel(candidates, lambda c: self._read(report, state, c["url"], c.get("source", "discovery")), limit=options.concurrency, deadline=state["deadline"]):
            if isinstance(value, _Deadline):
                break
            self._fact_value(report, {"role": candidate.get("source", "discovery")}, value, candidate["url"])
            if not isinstance(value, Exception) and value:
                candidate["status"] = "read"
            self._notify(report)
            if _facts_complete(report):
                break
        if not _facts_complete(report) and report.plan.kind == "monitoring":
            canonical = report.plan.entity.get("canonical_url", "")
            if canonical:
                for url in _official_urls(canonical):
                    if self.clock() >= state["deadline"]:
                        break
                    value = self._read(report, state, url, "official_route")
                    self._fact_value(report, {"role": "official_route"}, value, url)
                    self._notify(report)
                    if _facts_complete(report):
                        break
        if not _facts_complete(report) and recovery:
            for _route, value in _parallel(recovery, lambda r: self._route(report, state, r), limit=options.concurrency, deadline=state["deadline"]):
                if isinstance(value, _Deadline):
                    break
                if isinstance(value, Exception):
                    continue
                for hit in (_get(value, "results", []) or [])[:options.max_candidates]:
                    if not _is_result(hit):
                        continue
                    if not self._matches_entity(report, hit):
                        url = _result_url(hit)
                        self._attempt(report, "entity_recovery", url=url, status="wrong_entity", key=f"entity:{url}", detail="discarded wrong sitemap entity")
                        continue
                    url = _result_url(hit)
                    page = self._read(report, state, url, "sitemap")
                    self._fact_value(report, {"role": "sitemap"}, page, url)
                    self._notify(report)
                    if _facts_complete(report):
                        break
        if not _facts_complete(report):
            archive_urls = [r.get("url", "") for r in primary]
            archive_urls.extend(a.get("url", "") for a in report.attempts if a.get("url") and a.get("status") in ("not_found", "failed") and a.get("role") in ("independent", "registry", "official_route", "official_feed", "discovery", "sitemap"))
            self._archives(report, options, state, archive_urls)

    def _matches_entity(self, report: TaskReport, value: Any) -> bool:
        entity = report.plan.entity
        identifier = entity.get("identifier", "")
        kind = entity.get("identifier_type", "")
        url = _result_url(value)
        title = str(_get(value, "title", "") or "")
        snippet = str(_get(value, "snippet", "") or "")
        if kind == "arxiv":
            if domain_of(url) == "arxiv.org":
                match = re.search(r"/(?:abs|pdf|html)/(\d{4}\.\d{4,5}|[a-z.-]+/\d{7})(v\d+)?", url, re.IGNORECASE)
                if match and match.group(1).casefold() != re.sub(r"v\d+$", "", identifier, flags=re.IGNORECASE).casefold():
                    return False
                requested_version = re.search(r"v\d+$", identifier, re.IGNORECASE)
                if match and requested_version and match.group(2) and match.group(2).casefold() != requested_version.group(0).casefold():
                    return False
            return identifier.casefold() in f"{url} {title} {snippet}".casefold() or domain_of(url) == "arxiv.org"
        if kind == "doi":
            if domain_of(url) == "doi.org":
                return urlsplit(url).path.strip("/").casefold() == identifier.casefold()
            return bool(re.search(rf"(?<![\w/]){re.escape(identifier)}(?![\w/])", f"{url} {title} {snippet}", re.IGNORECASE))
        if kind == "github":
            if domain_of(url) == "github.com":
                return bool(re.search(rf"(?:^|/){re.escape(identifier)}(?:/|$)", urlsplit(url).path, re.IGNORECASE))
            return bool(re.search(rf"(?<![\w/]){re.escape(identifier)}(?![\w/])", f"{url} {title}", re.IGNORECASE))
        if kind == "iata":
            haystack = f"{title} {snippet}"
            other_code = re.search(r"\b(?:IATA(?:\s+code)?|airport\s+code|code)\s*[:=\-]?\s*([A-Z]{3})\b", haystack, re.IGNORECASE)
            if identifier and other_code and other_code.group(1).upper() != identifier.upper():
                return False
            if identifier and re.search(rf"\b{re.escape(identifier)}\b", haystack, re.IGNORECASE):
                return True
            airport = entity.get("airport", "")
            if airport and airport.casefold() in haystack.casefold():
                return True
            if airport and re.search(r"\b(?:Heathrow|Gatwick)\b", airport, re.IGNORECASE):
                alias = "Heathrow" if "heathrow" in airport.casefold() else "Gatwick"
                return alias.casefold() in haystack.casefold()
            return bool(entity.get("location") and entity["location"] not in ("London", "New York", "Paris") and entity["location"].casefold() in haystack.casefold())
        company = entity.get("company", "")
        if company:
            haystack = f"{title} {snippet} {url}".casefold()
            canonical = entity.get("canonical_url", "")
            if canonical and domain_of(canonical) == domain_of(url):
                return True
            if report.plan.kind == "commercial" and canonical and not directory_domain(url):
                return False
            if company.casefold() in haystack:
                return True
            words = [w for w in re.findall(r"[a-z0-9]+", company.casefold()) if len(w) > 2 and w not in ("inc", "ltd", "llc", "company", "corporation")]
            return any(re.search(rf"(?<!\w){re.escape(word)}(?!\w)", haystack) for word in words)
        return True

    def _fact_value(self, report: TaskReport, route: Dict[str, Any], value: Any, url: str) -> None:
        if isinstance(value, Exception) or not value:
            return
        if isinstance(value, str):
            value = {"content": value, "url": url, "title": "", "retrieved_at": utc_now_iso()}
        if isinstance(value, dict) and not value.get("url"):
            value = {**value, "url": url}
        for requirement in report.plan.requirements:
            if requirement.kind in ("shipping", "candidate_count"):
                continue
            if requirement.status == "verified":
                continue
            items = self._add_evidence(report, requirement, value, route.get("role", "primary"), candidate_url=url)
            if items:
                self._analyze(report, requirement)
        self._progress(report)

    def _commercial(self, report: TaskReport, options: TaskOptions, state: Dict[str, Any]) -> None:
        known = [r for r in report.plan.routes if r.get("url")]
        for route in known:
            self._candidate(report, {"url": route["url"], "title": report.plan.entity.get("company", "") or report.plan.entity.get("product", "")}, route.get("role", "primary"))
        for route, value in _parallel(known, lambda r: self._route(report, state, r), limit=options.concurrency, deadline=state["deadline"]):
            if isinstance(value, _Deadline):
                break
            if not isinstance(value, Exception) and value:
                self._candidate(report, {"url": route["url"], "title": _get(value, "title", "")}, route.get("role", "primary"))
                self._candidate_value(report, state, route["url"], value, route.get("role", "primary"))
        searches = [r for r in report.plan.routes if r.get("query") and r.get("role") != "sitemap"]
        if not self._commercial_complete(report):
            for route, value in _parallel(searches, lambda r: self._route(report, state, r), limit=options.concurrency, deadline=state["deadline"]):
                if isinstance(value, _Deadline):
                    break
                if isinstance(value, Exception):
                    continue
                for hit in (_get(value, "results", []) or [])[:options.max_candidates]:
                    if not _is_result(hit):
                        continue
                    if not self._matches_entity(report, hit):
                        url = _result_url(hit)
                        self._attempt(report, "entity_recovery", url=url, status="wrong_entity", key=f"entity:{url}", detail="discarded wrong supplier entity")
                        continue
                    self._candidate(report, hit, route.get("role", "discovery"))
                self._progress(report)
                self._notify(report)
                leads = [c for c in report.candidates if c.get("status") == "lead" and not c.get("directory")]
                for candidate, page in _parallel(leads, lambda c: self._read(report, state, c["url"], "candidate"), limit=options.concurrency, deadline=state["deadline"]):
                    if isinstance(page, _Deadline):
                        break
                    self._candidate_value(report, state, candidate["url"], page, "candidate")
                    if isinstance(page, Exception) or not page:
                        candidate["status"] = "read_failed"
                    if self._commercial_complete(report):
                        break
                if self._commercial_complete(report):
                    break
        leads = [c for c in report.candidates if c.get("status") == "lead" and not c.get("directory")]
        for candidate, value in _parallel(leads, lambda c: self._read(report, state, c["url"], "candidate"), limit=options.concurrency, deadline=state["deadline"]):
            if isinstance(value, _Deadline):
                break
            self._candidate_value(report, state, candidate["url"], value, "candidate")
            if self._commercial_complete(report):
                break
        directories = [c for c in report.candidates if c.get("directory") and c.get("status") == "lead"]
        if not self._commercial_complete(report):
            for candidate, value in _parallel(directories[:4], lambda c: self._read(report, state, c["url"], "directory"), limit=options.concurrency, deadline=state["deadline"]):
                if isinstance(value, _Deadline):
                    break
                if isinstance(value, Exception) or not value:
                    continue
                candidate["status"] = "discovery_only"
                text = value if isinstance(value, str) else str(_get(value, "content", "") or "")
                for link in links(text, candidate["url"]):
                    host = domain_of(link["url"])
                    if not host or host == domain_of(candidate["url"]) or directory_domain(link["url"]):
                        continue
                    if re.search(r"(?:shipping|delivery|catalog|product|supplier|manufacturer|official|website)", f"{link['label']} {link['url']}", re.IGNORECASE):
                        self._candidate(report, {"url": link["url"], "title": link["label"]}, "directory_link")
            leads = [c for c in report.candidates if c.get("status") == "lead" and not c.get("directory")]
            for candidate, value in _parallel(leads, lambda c: self._read(report, state, c["url"], "candidate"), limit=options.concurrency, deadline=state["deadline"]):
                if isinstance(value, _Deadline):
                    break
                self._candidate_value(report, state, candidate["url"], value, "candidate")
                if self._commercial_complete(report):
                    break
        if not self._commercial_complete(report):
            for candidate in list(report.candidates):
                if candidate.get("directory") or candidate.get("status") == "verified":
                    continue
                if self.clock() >= state["deadline"]:
                    break
                root = _root(candidate["url"])
                if root and root != candidate["url"]:
                    value = self._read(report, state, root, "catalog")
                    self._candidate_value(report, state, root, value, "catalog", candidate=candidate)
                if candidate.get("status") == "verified":
                    continue
                for url in _policy_urls(candidate["url"]):
                    if self.clock() >= state["deadline"] or state["reads"] >= options.max_reads:
                        break
                    value = self._read(report, state, url, "policy")
                    self._candidate_value(report, state, url, value, "policy", candidate=candidate)
                    if candidate.get("status") == "verified":
                        break
                if candidate.get("status") == "verified" and self._commercial_complete(report):
                    break
        if not self._commercial_complete(report):
            recovery: List[Dict[str, Any]] = []
            for candidate in [c for c in report.candidates if not c.get("directory") and c.get("status") not in ("verified", "not_eligible")][:3]:
                domain = candidate.get("domain", "")
                if not domain:
                    continue
                location = report.plan.entity.get("location", "")
                recovery.append({"role": "independent_policy", "query": f"site:{domain} shipping delivery policy {location}".strip(), "engines": ["bing"], "filters": {}})
                recovery.append({"role": "sitemap", "query": f"shipping delivery {location}".strip(), "engines": ["sitemaps"], "filters": {"include_domains": [domain]}})
            for _route, value in _parallel(recovery, lambda r: self._route(report, state, r), limit=options.concurrency, deadline=state["deadline"]):
                if isinstance(value, _Deadline):
                    break
                if isinstance(value, Exception):
                    continue
                for hit in (_get(value, "results", []) or [])[:3]:
                    if not _is_result(hit):
                        continue
                    url = _result_url(hit)
                    if not re.search(r"shipping|delivery|serviceab|policy|coverage|faq", url, re.IGNORECASE):
                        continue
                    page = self._read(report, state, url, "policy")
                    self._candidate_value(report, state, url, page, "policy")
            archive_urls = [c.get("url", "") for c in report.candidates if not c.get("directory")]
            archive_urls.extend(a.get("url", "") for a in report.attempts if a.get("role") == "policy" and a.get("status") in ("not_found", "blocked", "failed"))
            self._archives(report, options, state, archive_urls)
        for candidate in report.candidates:
            if candidate.get("directory"):
                if candidate.get("status") == "lead":
                    candidate["status"] = "discovery_only"
                continue
            if candidate.get("status") in ("verified", "not_eligible", "conflicting"):
                continue
            host = candidate.get("domain", "")
            own = [a for a in report.attempts if a.get("url") and _vendor_domain(a["url"]) == host]
            if own and all(a.get("status") == "blocked" for a in own):
                candidate["status"] = "blocked"
            elif own and all(a.get("status") in ("started", "cancelled", "timeout") for a in own):
                candidate["status"] = "not_checked" if self._commercial_complete(report) else "timeout"
            elif candidate.get("shipping_status") == "pending":
                candidate["status"] = "not_found" if own else "not_checked"
        self._commercial_requirements(report)

    def _candidate(self, report: TaskReport, hit: Any, role: str) -> Optional[Dict[str, Any]]:
        url = _result_url(hit)
        if not url:
            return None
        root = _root(url)
        if not root:
            return None
        directory = directory_domain(url)
        if not directory and not _get(hit, "title", "") and not _get(hit, "snippet", "") and role != "primary":
            return None
        key = _vendor_domain(url)
        existing = next((c for c in report.candidates if c.get("domain") == key), None)
        if existing:
            if existing.get("status") == "lead" and re.search(r"shipping|delivery|serviceab|policy", url, re.IGNORECASE):
                existing["url"] = url
            return existing
        if len(report.candidates) >= 50:
            return None
        candidate = {"name": _name(hit) or key, "url": url, "domain": key, "status": "lead", "directory": directory,
                     "identity_verified": False, "shipping_status": "pending", "evidence_ids": [], "source": role}
        report.candidates.append(candidate)
        return candidate

    def _candidate_value(self, report: TaskReport, state: Dict[str, Any], url: str, value: Any, role: str,
                         *, candidate: Optional[Dict[str, Any]] = None) -> None:
        if isinstance(value, Exception) or not value:
            return
        if isinstance(value, str):
            value = {"content": value, "url": url, "title": "", "retrieved_at": utc_now_iso()}
        if isinstance(value, dict) and not value.get("url"):
            value = {**value, "url": url}
        candidate = candidate or next((c for c in report.candidates if c.get("domain") == _vendor_domain(url)), None)
        if not candidate or candidate.get("directory"):
            return
        if candidate.get("status") == "lead":
            candidate["status"] = "read"
        product = report.plan.entity.get("product", "")
        if not candidate.get("identity_verified"):
            found = identity(value, product, candidate_url=url)
            if found:
                candidate["identity_verified"] = True
                if not candidate.get("identity_evidence"):
                    identity_item = {**found, "id": _evidence_id({**found, "requirement_id": "identity"}),
                                     "requirement_id": "identity", "role": role, "support": "positive", **dates(value)}
                    candidate["identity_evidence"] = identity_item
                    if not any(e.get("id") == identity_item["id"] for e in report.evidence):
                        report.evidence.append(identity_item)
                    if self.store:
                        self.store.remember_evidence(report.plan.kind, report.plan.entity, identity_item, request=report.request)
                if not candidate.get("name") or candidate["name"] == candidate.get("domain", "").split(".")[0]:
                    candidate["name"] = _name(value) or candidate["name"]
        shipping = next((r for r in report.plan.requirements if r.kind == "shipping"), None)
        if shipping:
            items = self._add_evidence(report, shipping, value, role if role in ("policy", "catalog", "primary", "archive") else "policy", candidate_url=url)
            if items:
                candidate["evidence_ids"] = list(dict.fromkeys([*candidate.get("evidence_ids", []), *(i["id"] for i in items)]))
                own = [i for i in report.evidence if i.get("id") in candidate["evidence_ids"]]
                status, chosen, conflicts = resolve(own)
                candidate["shipping_status"] = status
                if status == "verified":
                    candidate["status"] = "verified" if candidate.get("identity_verified") else "shipping_verified"
                    candidate["evidence_ids"] = list(dict.fromkeys(i["id"] for i in chosen))
                    for item in chosen:
                        self._remember(report, item)
                elif status == "contradicted":
                    candidate["status"] = "not_eligible"
                    candidate["evidence_ids"] = list(dict.fromkeys(i["id"] for i in chosen))
                elif status == "conflicting":
                    candidate["status"] = "conflicting"
                for conflict in conflicts:
                    conflict["requirement_id"] = shipping.id
                    conflict["candidate"] = candidate["name"]
                    if conflict not in report.conflicts:
                        report.conflicts.append(conflict)
        if candidate.get("identity_verified") and candidate.get("shipping_status") == "verified":
            candidate["status"] = "verified"
        self._progress(report)
        self._notify(report)

    def _commercial_complete(self, report: TaskReport) -> bool:
        target = self._target(report.plan)
        if target == 1 and _yes_no_shipping(report.request):
            positive = any(c.get("shipping_status") == "verified" for c in report.candidates)
            negative = any(c.get("shipping_status") == "contradicted" for c in report.candidates)
            if positive and negative:
                return False
            if negative:
                return True
        return len([c for c in report.candidates if c.get("status") == "verified"]) >= target

    def _commercial_requirements(self, report: TaskReport) -> None:
        verified = [c for c in report.candidates if c.get("status") == "verified"]
        for requirement in report.plan.requirements:
            if requirement.kind == "candidate_count":
                requirement.status = "verified" if len(verified) >= requirement.target else "not_found"
                requirement.evidence_ids = [c["identity_evidence"]["id"] for c in verified if c.get("identity_evidence")]
                requirement.reason = f"{len(verified)}/{requirement.target} distinct eligible suppliers verified."
            elif requirement.kind == "shipping":
                blocked = [c for c in report.candidates if c.get("status") == "blocked"]
                conflicting = [c for c in report.candidates if c.get("status") == "conflicting"]
                requirement.status = "verified" if len(verified) >= requirement.target else "conflicting" if conflicting else "blocked" if blocked and len(blocked) == len([c for c in report.candidates if not c.get("directory")]) else "not_found"
                requirement.evidence_ids = list(dict.fromkeys(e for c in verified for e in c.get("evidence_ids", [])))
                if requirement.target == 1 and _yes_no_shipping(report.request):
                    negative = [c for c in report.candidates if c.get("shipping_status") == "contradicted"]
                    positive = [c for c in report.candidates if c.get("shipping_status") == "verified"]
                    if positive and negative:
                        requirement.status = "conflicting"
                        requirement.evidence_ids = list(dict.fromkeys(e for c in positive + negative for e in c.get("evidence_ids", [])))
                        requirement.reason = "Primary sources disagree about shipping eligibility."
                        conflict = {"requirement_id": requirement.id, "explanation": "Primary sources disagree and no dated original settles it.", "evidence_ids": requirement.evidence_ids}
                        if conflict not in report.conflicts:
                            report.conflicts.append(conflict)
                    elif negative:
                        requirement.status = "verified"
                        requirement.evidence_ids = list(dict.fromkeys(e for c in negative for e in c.get("evidence_ids", [])))
                        requirement.reason = "The supplier's primary policy explicitly says shipping is unavailable."
                if not requirement.reason:
                    requirement.reason = f"{len(verified)}/{requirement.target} suppliers have primary shipping evidence."

    def _archives(self, report: TaskReport, options: TaskOptions, state: Dict[str, Any], urls: List[str]) -> None:
        if not self.archive:
            return
        for url in dict.fromkeys(urls):
            if not url or domain_of(url) in ("web.archive.org", "archive.org"):
                continue
            if self.clock() >= state["deadline"] or state["reads"] >= options.max_reads:
                break
            if not any(a.get("url") == url and a.get("status") in ("not_found", "failed") for a in report.attempts):
                continue
            try:
                snapshot = self.archive(url, timeout=min(options.per_lookup_seconds, max(0.001, state["deadline"] - self.clock())))
                if not snapshot:
                    self._attempt(report, "archive", url=url, status="not_found", key=f"archive:{url}")
                    continue
                snapshot_url = snapshot.get("url", "") if isinstance(snapshot, dict) else str(snapshot)
                if not snapshot_url:
                    continue
                value = self._read(report, state, snapshot_url, "archive")
                if isinstance(value, Exception) or not value:
                    continue
                archive_metadata = snapshot if isinstance(snapshot, dict) else {"url": snapshot_url}
                if isinstance(value, dict):
                    value = {**value, "url": value.get("url") or snapshot_url, "metadata": {**(value.get("metadata") or {}), "archive": archive_metadata}}
                elif not isinstance(value, str):
                    value = {"url": _get(value, "url", snapshot_url), "title": _get(value, "title", ""),
                             "content": _get(value, "content", ""), "retrieved_at": _get(value, "retrieved_at", ""),
                             "metadata": {**(_get(value, "metadata", {}) or {}), "archive": archive_metadata}}
                if report.plan.kind == "commercial":
                    self._candidate_value(report, state, url, value, "archive")
                else:
                    self._fact_value(report, {"role": "archive"}, value, url)
            except Exception as exc:
                self._attempt(report, "archive", url=url, status=_failure(exc), key=f"archive:{url}", detail=type(exc).__name__)

    def _finish(self, report: TaskReport, options: TaskOptions, state: Dict[str, Any]) -> None:
        state["closed"] = True
        already_complete = self._commercial_complete(report) if report.plan.kind == "commercial" else _facts_complete(report)
        for attempt in report.attempts:
            if attempt.get("status") == "started":
                attempt["status"] = "cancelled" if already_complete else "timeout"
        self._progress(report)
        if report.plan.kind == "commercial":
            self._commercial_requirements(report)
        for requirement in report.plan.requirements:
            if requirement.status != "pending":
                continue
            related = [a for a in report.attempts if a.get("role") in ("primary", "discovery", "independent", "registry", "official_feed", "official_route", "official_discovery", "sitemap", "archive", "policy", "candidate", "primary_discovery", "independent_policy", "catalog", "directory")]
            blocked = [a for a in related if a.get("status") == "blocked"]
            independent = [a for a in related if a.get("role") in ("independent", "registry", "sitemap", "archive", "independent_policy", "official_discovery") and a.get("status") in ("read", "results", "empty", "not_found")]
            if blocked and not independent:
                requirement.status = "blocked"
                requirement.reason = "The primary source was blocked and no independent route returned usable access; archives were checked where applicable."
            elif related and all(a.get("status") in ("failed", "cancelled") for a in related):
                requirement.status = "failed"
                requirement.reason = "The checked upstream routes failed; this is not proof the requested fact is absent."
            elif any(a.get("status") == "timeout" for a in related) or self.clock() >= state["deadline"]:
                requirement.status = "not_found"
                requirement.reason = "The time budget ended before sufficient source evidence was available."
            else:
                requirement.status = "not_found"
                requirement.reason = "No supporting passage was located in the checked sources; this is not proof it never existed."
        if bool(report.plan.requirements) and all(r.status == "verified" for r in report.plan.requirements):
            report.status = "complete"
            report.complete = True
            report.verification_status = "verified"
            report.next_actions = []
        elif report.progress.get("verified", 0):
            report.status = "partial"
            report.verification_status = "conflicting" if any(r.status == "conflicting" for r in report.plan.requirements) or any("no primary" in c.get("explanation", "").casefold() or "no dated" in c.get("explanation", "").casefold() for c in report.conflicts) else "partial"
            report.next_actions = ["continue", "accept_partial"]
        else:
            report.status = "could_not_verify"
            if any(r.status == "conflicting" for r in report.plan.requirements) or any("no primary" in c.get("explanation", "").casefold() or "no dated" in c.get("explanation", "").casefold() for c in report.conflicts):
                report.verification_status = "conflicting"
            elif any(r.status == "blocked" for r in report.plan.requirements):
                report.verification_status = "blocked"
            elif report.error or any(r.status == "failed" for r in report.plan.requirements):
                report.verification_status = "failed"
            else:
                report.verification_status = "not_found"
            report.next_actions = ["continue", "accept_partial"]
        report.budget.update({"elapsed_seconds": round(self._base_elapsed + self.clock() - state["started"], 4),
                              "queries": state["queries"], "reads": state["reads"], "merged_requests": state["merged"]})
        if self.summarizer:
            try:
                import copy
                summary = self.summarizer(copy.deepcopy(report))
                if isinstance(summary, str):
                    report.summary = summary[:2000]
            except Exception:
                pass
        report.updated_at = utc_now_iso()
        self._notify(report)
