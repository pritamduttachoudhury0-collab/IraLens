# -*- coding: utf-8 -*-
"""Provider mesh (M1): registry, quota-aware router, $0 lane adapters.

Public surface::

    from iralens.search.providers import (
        ProviderSpec, QueryShape, ProviderRegistry, QuotaTracker, Router,
        build_default_registry,
    )

See base.py for the provider shape and the honesty rules: free-tier keys are
optional accelerators, zero keys must still pass the Tier-A offline gates,
and a provider wall is reported as a wall — never routed around.
"""
from __future__ import annotations

from .base import (
    GENERAL_INDEXES,
    ProviderCapabilities,
    ProviderSpec,
    QuotaSpec,
    QueryShape,
    index_family,
    is_general_index,
)
from .quota import QuotaTracker
from .registry import ProviderRecord, ProviderRegistry, build_default_registry
from .router import Router

__all__ = [
    "GENERAL_INDEXES",
    "ProviderCapabilities",
    "ProviderSpec",
    "QuotaSpec",
    "QueryShape",
    "index_family",
    "is_general_index",
    "QuotaTracker",
    "ProviderRecord",
    "ProviderRegistry",
    "build_default_registry",
    "Router",
]
