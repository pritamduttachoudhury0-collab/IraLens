# -*- coding: utf-8 -*-
"""Optional local cross-encoder reranking (T8).

A cross-encoder scores each (query, document) pair jointly, which is far
more precise than the lexical relevance factor the default ranker can
compute. The design here is deliberately conservative:

* **Opt-in.** `search_rerank_enabled` defaults to False; with it off, engine
  behaviour is byte-identical to the pre-reranker ranker (no `rerank` term
  in any score breakdown).
* **Optional dependency.** The model comes from the `rerank` extra
  (`sentence-transformers`). It is never a core dependency, and when the
  library or model is unavailable the engine skips reranking, records the
  reason in the degradation block, and ranks exactly as before.
* **An additional signal, not a replacement.** The engine blends the
  rerank score into the combined score (see `SearchEngine._apply_rerank`);
  `combine()` and `relevance_gate()` still run first and unchanged.
* **Bounded latency.** Only the top `search_rerank_top_n` candidates
  (default 50) are scored. Cross-encoder inference over 50 short
  title+snippet pairs on CPU is typically tens to a few hundred
  milliseconds after the one-time model load; the model itself
  (BAAI/bge-reranker-v2-m3, ~568M params) is downloaded once on first use
  and then served from the local cache.

`rerank()` and `score_hits()` are pure functions of their inputs (plus the
injectable scorer), so the whole stage is fixture-testable offline with a
stub scorer — no model download in tests.
"""

from __future__ import annotations

import math
import threading
from typing import Any, Callable, List, Optional, Sequence

DEFAULT_MODEL = "BAAI/bge-reranker-v2-m3"

#: A scorer maps (query, texts) to one float per text. The default scorer
#: squashes cross-encoder logits to 0..1 with a sigmoid.
Scorer = Callable[[str, List[str]], Sequence[float]]


class RerankerUnavailable(RuntimeError):
    """The reranker library or model cannot be used.

    Raised by the loading path only; the engine catches it (and any other
    scorer failure) and proceeds with the un-reranked ordering, recording
    the reason in degradation diagnostics. Never raised out of a search.
    """


_lock = threading.Lock()
_cache: dict = {}


def _load_scorer(model: str) -> Scorer:
    """Load (once per process and model) the default cross-encoder scorer."""
    with _lock:
        cached = _cache.get(model)
        if cached is not None:
            if isinstance(cached, RerankerUnavailable):
                raise cached
            return cached
        try:
            from sentence_transformers import CrossEncoder
        except Exception as exc:
            err = RerankerUnavailable(
                "sentence-transformers is not installed "
                f"({type(exc).__name__}); install with: pip install 'iralens[rerank]'")
            _cache[model] = err
            raise err from exc
        try:
            encoder = CrossEncoder(model)
        except Exception as exc:
            err = RerankerUnavailable(
                f"rerank model {model!r} could not be loaded ({type(exc).__name__})")
            _cache[model] = err
            raise err from exc

        def scorer(query: str, texts: List[str]) -> List[float]:
            if not texts:
                return []
            raw = encoder.predict([(query, text) for text in texts],
                                  show_progress_bar=False)
            out: List[float] = []
            for value in raw:
                score = float(value)
                if not math.isfinite(score):
                    out.append(0.0)
                else:
                    out.append(1.0 / (1.0 + math.exp(-score)))
            return out

        _cache[model] = scorer
        return scorer


def _texts(hits: Sequence[Any]) -> List[str]:
    texts = []
    for hit in hits:
        title = " ".join(str(getattr(hit, "title", "") or "").split())
        snippet = " ".join(str(getattr(hit, "snippet", "") or "").split())
        texts.append(f"{title} {snippet}".strip())
    return texts


def score_hits(
    query: str,
    hits: Sequence[Any],
    *,
    top_n: int = 50,
    model: str = DEFAULT_MODEL,
    scorer: Optional[Scorer] = None,
) -> List[float]:
    """Rerank scores for the first `top_n` hits, in input order.

    Raises RerankerUnavailable when no scorer can be produced or the scorer
    returns the wrong number of scores. Callers that must never fail (the
    engine) catch it and fall back to the un-reranked order.
    """
    head = list(hits)[:max(0, int(top_n))]
    if not head:
        return []
    fn = scorer if scorer is not None else _load_scorer(model)
    scores = list(fn(query, _texts(head)))
    if len(scores) != len(head):
        raise RerankerUnavailable(
            f"reranker returned {len(scores)} scores for {len(head)} candidates")
    out: List[float] = []
    for value in scores:
        try:
            score = float(value)
        except (TypeError, ValueError):
            score = 0.0
        out.append(score if math.isfinite(score) else 0.0)
    return out


def rerank(
    query: str,
    hits: Sequence[Any],
    *,
    top_n: int = 50,
    model: str = DEFAULT_MODEL,
    scorer: Optional[Scorer] = None,
) -> List[Any]:
    """Hits reordered by rerank score over the top `top_n`; the tail keeps
    its relative order and is never scored."""
    items = list(hits)
    if len(items) <= 1 or top_n <= 0:
        return items
    head, tail = items[:top_n], items[top_n:]
    scores = score_hits(query, head, top_n=top_n, model=model, scorer=scorer)
    order = sorted(range(len(head)), key=lambda i: (-scores[i], i))
    return [head[i] for i in order] + tail


__all__ = ["DEFAULT_MODEL", "RerankerUnavailable", "rerank", "score_hits"]
