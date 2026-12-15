# -*- coding: utf-8 -*-
"""Provider registry: every mesh lane in one catalog.

The registry is descriptive — specs, kinds, capabilities, quotas. Whether a
lane *runs* is the router's decision (capability match, health, quota, shape
history). Backends stay in ``iralens.search.engines`` and keep the
``SearchBackend`` contract; the registry wraps them with mesh metadata.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .base import ProviderSpec, is_general_index


@dataclass
class ProviderRecord:
    spec: ProviderSpec
    backend: Any = None            # SearchBackend instance when the lane searches
    configured: bool = True        # False when a required key/instance is absent


class ProviderRegistry:
    """id -> ProviderRecord, plus capability queries for the router."""

    def __init__(self) -> None:
        self._records: Dict[str, ProviderRecord] = {}

    def register(self, spec: ProviderSpec, backend: Any = None,
                 *, configured: bool = True) -> ProviderRecord:
        record = ProviderRecord(spec=spec, backend=backend, configured=configured)
        self._records[spec.id] = record
        return record

    def get(self, provider_id: str) -> Optional[ProviderRecord]:
        return self._records.get(provider_id)

    def spec(self, provider_id: str) -> Optional[ProviderSpec]:
        record = self._records.get(provider_id)
        return record.spec if record else None

    def ids(self) -> List[str]:
        return list(self._records)

    def specs(self) -> List[ProviderSpec]:
        return [record.spec for record in self._records.values()]

    def records(self) -> List[ProviderRecord]:
        return list(self._records.values())

    def general_ids(self) -> List[str]:
        return [record.spec.id for record in self._records.values()
                if record.spec.general and is_general_index(record.spec.id)]

    def reserved_ids(self) -> List[str]:
        return [record.spec.id for record in self._records.values()
                if record.spec.reserved_for_hard_queries]

    def describe(self) -> List[Dict[str, object]]:
        out: List[Dict[str, object]] = []
        for record in self._records.values():
            item = record.spec.to_dict()
            item["configured"] = record.configured
            out.append(item)
        return out


def build_default_registry(backends: Optional[Dict[str, Any]] = None,
                           *, configured: Optional[Dict[str, bool]] = None
                           ) -> ProviderRegistry:
    """Register every known mesh lane.

    `backends` maps provider id -> SearchBackend (usually build_backends()).
    `configured` overrides the configured flag per id (key present, instance
    set). Lanes without a backend still register — Wayback CDX is a read-path
    provider, not a search backend, and `doctor` should still show it.
    """
    from .adapters import SPECS as ADAPTER_SPECS

    registry = ProviderRegistry()
    backends = backends or {}
    configured = configured or {}
    for spec in ADAPTER_SPECS:
        registry.register(spec, backends.get(spec.id),
                          configured=configured.get(spec.id, not spec.requires_key))
    return registry
