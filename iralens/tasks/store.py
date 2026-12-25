# -*- coding: utf-8 -*-
"""Private local task snapshots, reusable routes, and in-process single-flight."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..config import state_dir
from ..errors import InvalidInputError
from ..model import utc_now_iso
from ..search.urls import canonical_url, domain_of
from ..session import _atomic_write_json, _exclusive
from .schema import TaskReport

_TASK_ID = re.compile(r"^task-[a-f0-9]{32}$")
_TTL = {"commercial": 86400, "research": 604800, "monitoring": 900, "general": 86400}


class TaskStore:
    def __init__(self, directory: Optional[Path] = None, *, clock: Callable[[], float] = time.time) -> None:
        self.directory = Path(directory) if directory else state_dir() / "tasks"
        self.clock = clock

    def _path(self, task_id: str) -> Path:
        if not _TASK_ID.fullmatch(task_id):
            raise InvalidInputError("invalid task id", hint="use the task_id returned by IraLens")
        return self.directory / f"{task_id}.json"

    def save(self, report: TaskReport) -> None:
        path = self._path(report.task_id)
        if path.is_symlink() or self.directory.is_symlink():
            raise InvalidInputError("task state must not be a symlink")
        with _exclusive(path):
            _atomic_write_json(path, report.to_dict())

    def load(self, task_id: str) -> TaskReport:
        path = self._path(task_id)
        if path.is_symlink() or self.directory.is_symlink():
            raise InvalidInputError("task state must not be a symlink")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise InvalidInputError("task not found", detail=task_id) from exc
        return TaskReport.from_dict(data)

    @staticmethod
    def scope(kind: str, entity: Dict[str, str]) -> str:
        values = [kind, *(str(entity.get(k, "")).casefold() for k in ("company", "product", "location", "airport", "identifier", "canonical_url"))]
        return hashlib.sha256("\x00".join(values).encode("utf-8")).hexdigest()[:24]

    def _routes(self) -> List[Dict[str, Any]]:
        path = self.directory / "routes.json"
        if path.is_symlink() or self.directory.is_symlink():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return data if isinstance(data, list) else []

    def routes(self, kind: str, entity: Dict[str, str], *, limit: int = 8) -> List[Dict[str, Any]]:
        scope = self.scope(kind, entity)
        values = [r for r in self._routes() if r.get("scope") == scope]
        return sorted(values, key=lambda r: (-int(r.get("uses", 0)), -float(r.get("last_success_at", 0))))[:limit]

    def remember(self, kind: str, entity: Dict[str, str], url: str, role: str) -> Optional[Dict[str, Any]]:
        if not url or not url.startswith(("http://", "https://")):
            return None
        canonical = canonical_url(url) or url
        if not domain_of(canonical):
            return None
        path = self.directory / "routes.json"
        if path.is_symlink() or self.directory.is_symlink():
            return None
        with _exclusive(path):
            rows = self._routes()
            scope = self.scope(kind, entity)
            row = next((r for r in rows if r.get("scope") == scope and r.get("url") == canonical and r.get("role") == role), None)
            now = self.clock()
            if row is None:
                row = {"scope": scope, "kind": kind, "url": canonical, "domain": domain_of(canonical),
                       "role": role, "ttl_seconds": _TTL.get(kind, 86400), "uses": 0,
                       "last_success_at": now, "last_used_at": now, "last_success_iso": utc_now_iso()}
                rows.append(row)
            row["uses"] = int(row.get("uses", 0)) + 1
            row["last_success_at"] = now
            row["last_used_at"] = now
            row["last_success_iso"] = utc_now_iso()
            rows = rows[-500:]
            _atomic_write_json(path, rows)
            return dict(row)

    def due(self, kind: str, entity: Dict[str, str], *, limit: int = 2) -> List[Dict[str, Any]]:
        now = self.clock()
        return [r for r in self.routes(kind, entity, limit=100)
                if now - float(r.get("last_success_at", 0)) > float(r.get("ttl_seconds", _TTL.get(kind, 86400)))][:limit]

    @staticmethod
    def _evidence_scope(kind: str, entity: Dict[str, str], request: str) -> str:
        base = TaskStore.scope(kind, entity)
        if not request:
            return base
        text = "\x00".join((" ".join(request.split()).casefold(), str(entity.get("expected", "")).casefold(), str(entity.get("date", ""))))
        return hashlib.sha256((base + "\x00" + text).encode("utf-8")).hexdigest()[:24]

    def evidence(self, kind: str, entity: Dict[str, str], url: str, *, request: str = "") -> List[Dict[str, Any]]:
        """Reusable supporting passages only; freshness is checked on every use."""
        path = self.directory / "evidence.json"
        if path.is_symlink() or self.directory.is_symlink():
            return []
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(rows, list):
            return []
        scope = self._evidence_scope(kind, entity, request)
        key = canonical_url(url) or url
        now = self.clock()
        return [row for row in rows if row.get("scope") == scope and row.get("canonical_url") == key
                and 0 <= now - float(row.get("stored_at", 0)) <= float(row.get("ttl_seconds", _TTL.get(kind, 86400)))]

    def remember_evidence(self, kind: str, entity: Dict[str, str], item: Dict[str, Any], *, request: str = "") -> None:
        if not item.get("url") or not item.get("passage") or item.get("support") not in ("positive", "negative"):
            return
        path = self.directory / "evidence.json"
        if path.is_symlink() or self.directory.is_symlink():
            return
        with _exclusive(path):
            try:
                rows = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                rows = []
            if not isinstance(rows, list):
                rows = []
            scope = self._evidence_scope(kind, entity, request)
            key = canonical_url(item["url"]) or item["url"]
            entry = {**item, "scope": scope, "canonical_url": key, "stored_at": self.clock(),
                     "ttl_seconds": _TTL.get(kind, 86400)}
            rows = [row for row in rows if not (row.get("scope") == scope and row.get("canonical_url") == key and row.get("id") == item.get("id"))]
            rows.append(entry)
            _atomic_write_json(path, rows[-1000:])

    def touch(self, row: Dict[str, Any]) -> None:
        """Record use, but never mark stale/failed refresh as successful."""
        path = self.directory / "routes.json"
        if path.is_symlink() or self.directory.is_symlink():
            return
        with _exclusive(path):
            rows = self._routes()
            for value in rows:
                if value.get("scope") == row.get("scope") and value.get("url") == row.get("url"):
                    value["last_used_at"] = self.clock()
                    break
            _atomic_write_json(path, rows)


class SingleFlight:
    """Merge identical in-flight lookups across tasks in this process."""

    def __init__(self) -> None:
        self._pending: Dict[str, Future] = {}
        self._lock = threading.Lock()

    def run(self, key: str, fn: Callable[[], Any]) -> tuple:
        with self._lock:
            future = self._pending.get(key)
            if future is not None:
                owner = False
            else:
                future = Future()
                self._pending[key] = future
                owner = True
        if not owner:
            return future.result(), True
        try:
            value = fn()
            future.set_result(value)
            return value, False
        except BaseException as exc:
            future.set_result(exc)
            raise
        finally:
            with self._lock:
                if self._pending.get(key) is future:
                    self._pending.pop(key, None)


LOOKUPS = SingleFlight()
