# -*- coding: utf-8 -*-
"""Opt-in cross-encoder reranking (P8) — lazy, optional, never core.

The reranker is *measurement-gated*: enabling it without the
`sentence-transformers` extra (or without reachable model weights) cannot
improve anything, so this module reports a typed unavailable status and the
search proceeds on the base ranking. It never silently pretends to have
reranked. Precision/latency of the real model are [LIVE-ONLY] — see
BENCHMARKS.md (2027-01-01 note) before tuning the weight from a guess.
"""
from __future__ import annotations

import math
import threading
import time
from contextvars import ContextVar
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_MODEL = "cross-encoder/ms-marco-MiniLM-L-6-v2"

_MODEL_CACHE: Dict[str, Any] = {}
_MODEL_LOCK = threading.Lock()
_LAST_STATUS: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "iralens_rerank_status", default=None)


def set_rerank_status(status: Optional[Dict[str, Any]]) -> None:
    _LAST_STATUS.set(status)


def get_rerank_status() -> Optional[Dict[str, Any]]:
    return _LAST_STATUS.get()


def _load_model(name: str):
    """Load (once, process-wide) the cross-encoder. Raises on any failure."""
    with _MODEL_LOCK:
        cached = _MODEL_CACHE.get(name)
        if cached is not None:
            return cached
    from sentence_transformers import CrossEncoder

    model = CrossEncoder(name)
    with _MODEL_LOCK:
        _MODEL_CACHE[name] = model
    return model


def _normalise(score: float) -> float:
    try:
        value = float(score)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    # CrossEncoder logits -> probability-shaped 0..1.
    if value >= 0:
        return 1.0 / (1.0 + math.exp(-value))
    exp = math.exp(value)
    return exp / (1.0 + exp)


def rerank_scores(query: str, texts: List[str], *,
                  model_name: str = DEFAULT_MODEL) -> Tuple[Optional[List[float]], str]:
    """Normalised relevance scores for (query, text) pairs, or (None, reason).

    (None, "...unavailable...") is the typed outcome for a missing extra or
    unloadable model; callers keep the base ranking and report the reason.
    """
    try:
        model = _load_model(model_name)
    except ImportError:
        return None, "sentence_transformers_unavailable"
    except Exception as exc:  # weights unreachable, bad model name, OOM, ...
        return None, f"rerank_model_unavailable:{type(exc).__name__}"
    try:
        raw = model.predict([[query, text] for text in texts])
    except Exception as exc:
        return None, f"rerank_model_unavailable:{type(exc).__name__}"
    return [_normalise(score) for score in raw], ""


def apply_rerank(question: str, ranked: List[Any], settings: Any) -> List[Any]:
    """Blend rerank scores into the top candidates and re-sort.

    Disabled unless settings.search_rerank_enabled. On any unavailability the
    input order is returned unchanged and the status (read by the engine into
    filters.report) says why. CPU inference cost is real and unbounded by a
    wall-clock we can enforce around a blocking predict() — that trade-off is
    documented in BENCHMARKS.md; the candidate cap bounds the batch size.
    """
    if not getattr(settings, "search_rerank_enabled", False) or not ranked:
        set_rerank_status(None)
        return ranked
    count = max(1, int(getattr(settings, "search_rerank_candidates", 20)))
    weight = float(getattr(settings, "search_rerank_weight", 0.25))
    candidates = list(ranked[:count])
    started = time.monotonic()
    scores, reason = rerank_scores(
        question,
        [f"{r.title} {r.snippet}".strip() for r in candidates],
        model_name=str(getattr(settings, "search_rerank_model", DEFAULT_MODEL)
                       or DEFAULT_MODEL),
    )
    elapsed = time.monotonic() - started
    if scores is None or len(scores) != len(candidates):
        set_rerank_status({
            "enabled": True, "applied": False,
            "reason": reason or "rerank_unavailable",
            "candidates": len(candidates),
            "latency_seconds": round(elapsed, 4),
        })
        return ranked
    for result, score in zip(candidates, scores):
        result.score_breakdown["rerank"] = round(score, 4)
        result.score = round((1.0 - weight) * result.score + weight * score, 4)
    candidates.sort(key=lambda r: (-r.score, r.url))
    set_rerank_status({
        "enabled": True, "applied": True, "candidates": len(candidates),
        "weight": weight, "latency_seconds": round(elapsed, 4),
    })
    return candidates + list(ranked[count:])
