# -*- coding: utf-8 -*-
"""Evidence evaluation: score sources, extract claims, normalize subjects.

Everything here is deterministic and inspectable. Source score is a weighted
sum of query relevance, domain authority, and recency, minus a penalty when
the content guard flags injection-like text. Claims are sentences from a
source that share at least one term with the question. A claim's subject is
its content terms, and its numbers and negation are recorded for contradiction
checks (contradictions.py).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ..search.reformulate import STOPWORDS
from ..search.urls import domain_of
from ..settings import Settings
from ..search.ranking import authority, freshness

_WORD = re.compile(r"[A-Za-z][A-Za-z'\-]*|\d+(?:\.\d+)?", re.UNICODE)
_NUMBER = re.compile(r"\b\d+(?:[.,]\d+)?%?")
_NEGATION = frozenset({"not", "no", "never", "without", "cannot", "none", "neither", "nor",
                       "isn't", "doesn't", "wasn't", "aren't", "didn't", "won't", "don't", "hasn't"})
_GENERIC = frozenset({"report", "reports", "said", "says", "news", "according", "also", "more", "most",
                      "about", "their", "there", "which", "would", "could", "other", "using"})


def content_terms(text: str) -> List[str]:
    """Ordered, unique content words (length >= 3, no stopwords)."""
    seen: List[str] = []
    for tok in _WORD.findall(text or ""):
        low = tok.lower().strip("'-")
        if len(low) < 3 or low in STOPWORDS or low in _GENERIC or low.isdigit():
            continue
        if low not in seen:
            seen.append(low)
    return seen


def question_terms(question: str) -> Set[str]:
    return set(content_terms(question))


def relevance(question: str, *texts: str) -> float:
    q = question_terms(question)
    if not q:
        return 0.0
    body = set(content_terms(" ".join(texts)))
    return round(len(q & body) / len(q), 4)


def score_source(
    question: str,
    *,
    url: str,
    title: str,
    snippet: str,
    content: str,
    published_at: Optional[str],
    flags: Sequence[str],
    settings: Settings,
    today: date,
) -> Tuple[float, Dict[str, float]]:
    rel = relevance(question, title, snippet, content[:4000])
    qual = authority(url, settings.authority_weights, settings.default_authority)
    rec = freshness(published_at, today, settings.freshness_half_life_days, settings.neutral_freshness)
    weights = {"relevance": settings.evidence_weight_relevance,
               "quality": settings.evidence_weight_quality,
               "recency": settings.evidence_weight_recency}
    total = sum(weights.values()) or 1.0
    score = (rel * weights["relevance"] + qual * weights["quality"] + rec * weights["recency"]) / total
    breakdown = {"relevance": rel, "quality": qual, "recency": rec}
    if any(f.startswith("prompt_injection") for f in flags):
        score -= settings.injection_penalty
        breakdown["injection_penalty"] = settings.injection_penalty
    score = round(max(0.0, min(1.0, score)), 4)
    return score, breakdown


_FENCE = re.compile(r"```.*?```", re.DOTALL)
_HTML_TAG = re.compile(r"<[^>]+>")
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_BARE_URL = re.compile(r"https?://\S+")
_MD_LINE_PREFIX = re.compile(r"^\s{0,3}(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s*)")
_MD_EMPHASIS = re.compile(r"\*\*|__|`")
_SHELLISH = re.compile(r"&&|\\\s*$|^\s*\$\s|^\s*(?:curl|wget|pip|npm|docker)\s", re.IGNORECASE)


def clean_markup(text: str) -> str:
    """Strip markdown and HTML so claims read as prose, not page markup.

    Fenced code blocks, table rows, and shell-like lines are dropped. Link text
    is kept; link targets and bare URLs are removed.
    """
    text = _FENCE.sub("\n", text or "")
    text = _HTML_TAG.sub(" ", text)
    text = _MD_IMAGE.sub(" ", text)
    text = _MD_LINK.sub(r"\1", text)
    lines = []
    for line in text.splitlines():
        if line.count("|") >= 2 or _SHELLISH.search(line):
            continue
        line = _MD_LINE_PREFIX.sub("", line)
        line = _MD_EMPHASIS.sub("", line)
        lines.append(_BARE_URL.sub(" ", line))
    return "\n".join(lines)


def split_sentences(text: str) -> List[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", clean_markup(text))
    out = []
    for part in parts:
        part = " ".join(part.split())
        words = part.split()
        if not (6 <= len(words) <= 40):
            continue
        letters = sum(ch.isalpha() for ch in part)
        if letters / max(1, len(part)) < 0.6:
            continue  # mostly symbols or numbers: a table, a code fragment, a badge
        out.append(part)
    return out


def _measurements(sentence: str) -> List[str]:
    """Numbers that are measurements. Four-digit years are context, not values:
    comparing them would flag every pair of sources that cite different years."""
    out = []
    for tok in _NUMBER.findall(sentence):
        if re.fullmatch(r"(19|20)\d{2}", tok):
            continue
        out.append(tok)
    return out


_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")


def _named_entity_count(sentence: str) -> int:
    """Capitalized mid-sentence tokens: a cheap named-entity signal."""
    tokens = re.findall(r"[A-Za-z][A-Za-z'\-]*", sentence)
    return sum(1 for tok in tokens[1:]
               if tok[:1].isupper() and tok.lower() not in STOPWORDS)


def extract_claims(question: str, text: str, limit: int = 10) -> List[Dict[str, Any]]:
    """Sentences relevant to *question*, best first — not document order.

    The previous implementation took the first `limit` sentences sharing
    *any* term with the question, so marketing copy at the top of a page
    outranked the sentence that actually answered it. Now every candidate is
    collected first and scored:

    * overlap is weighted by term specificity (smoothed document frequency
      within this text): a term repeated in every sentence carries little
      information, the question's distinguishing term carries most;
    * a lone weak match (weighted coverage below the floor, single term) is
      noise, not a claim, and is dropped rather than padded in;
    * measurements, a year the question itself names, and named entities add
      a small bonus — an answering sentence usually has one of them.

    The returned dict shape is unchanged (`text`, `subject_terms`, `numbers`,
    `negated`) so synthesis and contradiction checks are unaffected. The path
    stays deterministic and dependency-free.
    """
    q = question_terms(question)
    if not q or limit <= 0:
        return []
    sentences = split_sentences(text)
    sentence_terms = [content_terms(sentence) for sentence in sentences]
    df: Counter = Counter()
    for terms in sentence_terms:
        for term in q & set(terms):
            df[term] += 1
    n = max(1, len(sentences))

    def idf(term: str) -> float:
        return math.log(1.0 + n / (1.0 + df.get(term, 0)))

    total_weight = sum(idf(term) for term in q) or 1.0
    question_years = set(_YEAR.findall(question or ""))
    scored: List[Tuple[float, int, int, Dict[str, Any]]] = []
    for index, (sentence, terms) in enumerate(zip(sentences, sentence_terms)):
        matched = q & set(terms)
        if not matched:
            continue
        coverage = sum(idf(term) for term in matched) / total_weight
        if coverage < 0.15 and len(matched) < 2:
            continue
        numbers = _measurements(sentence)
        score = coverage
        if numbers:
            score += 0.10
        if question_years and question_years & set(_YEAR.findall(sentence)):
            score += 0.10
        score += 0.02 * min(3, _named_entity_count(sentence))
        low_tokens = {t.lower().strip("'") for t in re.findall(r"[A-Za-z']+", sentence)}
        scored.append((score, len(matched), index, {
            "text": sentence,
            "subject_terms": terms[:8],
            "numbers": numbers,
            "negated": bool(low_tokens & _NEGATION),
        }))
    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return [item[3] for item in scored[:limit]]


def jaccard(a: Sequence[str], b: Sequence[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def source_domain(url: str) -> str:
    return domain_of(url)
