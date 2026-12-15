# -*- coding: utf-8 -*-
"""Quota and per-shape success tracking for the provider mesh.

Local-first: spend counters live in ``~/.iralens/state/provider-quota.json``
(atomic writes, owner-only, no telemetry — nothing phones home). The router
reads ``remaining()`` before spending, and ``doctor`` plus response
diagnostics show ``{provider: {used, remaining}}`` so a free tier is never
silently exhausted.

Historical success per query-shape is recorded in the same file: the router
orders providers by what has actually worked for this *kind* of query before.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from ...config import state_dir
from .base import ProviderSpec, QueryShape

_WINDOWS = {"day": 86400, "month": 30 * 86400}


class QuotaTracker:
    """Spend counters and shape-success stats for registered providers."""

    def __init__(self, path: Optional[Path] = None, *, now: Optional[Any] = None) -> None:
        self.path = Path(path) if path else state_dir() / "provider-quota.json"
        self._now = now or (lambda: time.time())
        self._lock = threading.Lock()
        self._state = self._load()

    # ------------------------------------------------------------- state
    def _load(self) -> Dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("windows", {})
                data.setdefault("stats", {})
                return data
        except (OSError, ValueError):
            pass
        return {"windows": {}, "stats": {}}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent),
                                   prefix=f".{self.path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._state, handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:  # pragma: no cover - platform dependent
                pass
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:  # pragma: no cover
                    pass

    def _window(self, provider_id: str, spec: Optional[ProviderSpec],
                *, create: bool = False) -> Dict[str, Any]:
        windows = self._state["windows"]
        started_at = float(self._now())
        entry = windows.get(provider_id)
        window_seconds = spec.quota.window_seconds() if (spec and spec.quota) \
            else _WINDOWS["month"]
        if entry is None:
            entry = {"started_at": started_at, "used": 0, "window_seconds": window_seconds}
            if create:
                windows[provider_id] = entry
            return entry
        # roll the window forward when it has expired
        if started_at - float(entry.get("started_at", 0)) >= float(
                entry.get("window_seconds", window_seconds)):
            entry = {"started_at": started_at, "used": 0,
                     "window_seconds": window_seconds}
            windows[provider_id] = entry
        return entry

    # ----------------------------------------------------------- public
    def remaining(self, spec: ProviderSpec) -> Optional[int]:
        """Queries left in the current window. None = no quota."""
        if spec.quota is None:
            return None
        with self._lock:
            entry = self._window(spec.id, spec)
        return max(0, spec.quota.n - int(entry.get("used", 0)))

    def spend(self, provider_id: str, spec: Optional[ProviderSpec] = None,
              n: int = 1) -> None:
        with self._lock:
            entry = self._window(provider_id, spec, create=True)
            entry["used"] = int(entry.get("used", 0)) + int(n)
            self._save()

    def snapshot(self, specs: Any) -> Dict[str, Dict[str, Any]]:
        """doctor/diagnostics view: {id: {used, remaining, window}}."""
        out: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            for spec in specs:
                entry = self._window(spec.id, spec)
                used = int(entry.get("used", 0))
                if spec.quota is None:
                    out[spec.id] = {"used": used, "remaining": None,
                                    "window": "unlimited"}
                else:
                    out[spec.id] = {
                        "used": used,
                        "remaining": max(0, spec.quota.n - used),
                        "window": spec.quota.window,
                    }
        return out

    # -------------------------------------------------- shape statistics
    def record_outcome(self, provider_id: str, shape: QueryShape, ok: bool) -> None:
        key = shape.key
        with self._lock:
            stats = self._state["stats"].setdefault(provider_id, {})
            entry = stats.setdefault(key, {"ok": 0, "fail": 0})
            entry["ok" if ok else "fail"] = int(entry["ok" if ok else "fail"]) + 1
            self._save()

    def success_rate(self, provider_id: str, shape: QueryShape) -> Optional[float]:
        """Historical success rate for this shape; None = no history."""
        with self._lock:
            entry = self._state["stats"].get(provider_id, {}).get(shape.key)
        if not entry:
            return None
        total = int(entry.get("ok", 0)) + int(entry.get("fail", 0))
        if not total:
            return None
        return round(int(entry.get("ok", 0)) / total, 4)

    def stats_view(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return json.loads(json.dumps(self._state.get("stats", {})))
