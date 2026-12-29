# -*- coding: utf-8 -*-
"""Small, persistent local candidate index backed by SQLite FTS5.

Persistence is explicit: the index lives in one SQLite file under the state
directory (`search-index.sqlite3`) and survives across processes and runs —
two `SQLiteSearchIndex` instances opened on the same path see the same
corpus. Growth is deliberate: the search engine ingests the public result
metadata of every search it runs, so the corpus accumulates what the web
actually returned. Growth is bounded by `max_documents` (settings:
`local_index_max_documents`, default 10000): when an ingest would exceed the
cap, the least-recently-seen documents are evicted first, and re-indexing a
document refreshes its last-seen time, so actively useful entries survive.

Only public search-result metadata is stored (URL, title, snippet, source
names and reported dates). Queries and fetched page contents are never stored.
The local corpus is bounded and may be stale; it is a supplementary candidate
source, not a claim of current coverage. If FTS5 is unavailable, the backend
is marked unavailable and ordinary search continues without this lane.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional
from urllib.parse import parse_qsl, urlsplit

from ..config import state_dir
from ..errors import SourceUnavailableError
from .querytext import parse_site_scopes, term_set
from .schema import SearchFilters, SearchHit
from .engines.base import POST, SearchBackend
from .urls import canonical_url, domain_of, scope_matches

_DEFAULT_MAX_DOCUMENTS = 10000
_MAX_URL_CHARS = 4096
_MAX_TITLE_CHARS = 500
_MAX_SNIPPET_CHARS = 1500
_MAX_DATE_CHARS = 100
_MAX_EVIDENCE_CHARS = 500
_NEGATIVE = re.compile(r'(?:^|\s)-(?:"[^"]+"|\S+)')
# Do not let interrogative/function words turn the persistent candidate index
# into a false-positive source for otherwise unrelated questions. The index is
# supplemental: with fewer than two subject terms it is safer to abstain.
_INDEX_STOPWORDS = frozenset("""
a an and are as at be been but by can could did do does for from had has have
how i in into is it its of on or should so than that the their them there these
they this to was we were what when where which who why will with would you your
""".split())
_SENSITIVE_PARAM = re.compile(
    r"(?:^|[_-])(token|key|secret|password|passwd|auth|signature|sig|session|credential|ticket|assertion)(?:$|[_-])",
    re.IGNORECASE,
)


def _public_web_url(value: str) -> bool:
    """Accept ordinary public web URLs, excluding local/private targets."""
    try:
        if not isinstance(value, str) or len(value) > _MAX_URL_CHARS:
            return False
        parts = urlsplit(value)
        _ = parts.port  # Reject malformed or out-of-range ports early.
        host = parts.hostname or ""
        if (parts.scheme.lower() not in ("http", "https") or not host
                or parts.username or parts.password):
            return False
        low = host.lower().rstrip(".")
        if ("." not in low or low == "localhost"
                or low.endswith((".localhost", ".local", ".internal", ".test", ".example", ".invalid"))):
            return False
        if any(_SENSITIVE_PARAM.search(name) for name, _value in parse_qsl(parts.query)):
            return False
        try:
            address = ipaddress.ip_address(low)
        except ValueError:
            return True
        return address.is_global
    except (ValueError, UnicodeError):
        return False


def _safe_match_query(query: str) -> str:
    """Build a quoted OR expression; never pass user syntax to FTS5."""
    text = _NEGATIVE.sub(" ", query or "")
    terms = sorted(term for term in term_set(text)
                   if term not in _INDEX_STOPWORDS and len(term) > 2)
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)


def _check_path(path: Path) -> None:
    """Reject symlinked database paths and parent components."""
    for candidate in (path, *path.parents):
        if candidate.is_symlink():
            raise OSError("local search index path must not contain symlinks")


class SQLiteSearchIndex:
    def __init__(self, path: Optional[Path] = None,
                 *, max_documents: int = _DEFAULT_MAX_DOCUMENTS) -> None:
        self.path = Path(path) if path else state_dir() / "search-index.sqlite3"
        self.max_documents = max(1, int(max_documents))

    @staticmethod
    def fts5_available() -> bool:
        try:
            with sqlite3.connect(":memory:") as db:
                db.execute("CREATE VIRTUAL TABLE fts_probe USING fts5(text)")
            return True
        except sqlite3.OperationalError:
            return False

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        if not self.fts5_available():
            raise SourceUnavailableError(
                "SQLite FTS5 is not available in this Python runtime",
                detail="fts5_unavailable",
            )
        _check_path(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _check_path(self.path)
        db = sqlite3.connect(str(self.path), timeout=1.0)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=1000")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY,
                    canonical_url TEXT NOT NULL UNIQUE,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    snippet TEXT NOT NULL,
                    hostname TEXT NOT NULL,
                    published_at TEXT,
                    modified_at TEXT,
                    date_kind TEXT NOT NULL DEFAULT '',
                    date_evidence TEXT NOT NULL DEFAULT '',
                    source_engines TEXT NOT NULL DEFAULT '[]',
                    content_hash TEXT NOT NULL,
                    first_seen_at REAL NOT NULL,
                    indexed_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS index_meta (
                    key TEXT PRIMARY KEY,
                    value INTEGER NOT NULL
                );
                INSERT OR IGNORE INTO index_meta(key, value) VALUES('revision', 0);
                CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
                    title, snippet, url UNINDEXED,
                    content='documents', content_rowid='id',
                    tokenize='unicode61'
                );
                CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
                    INSERT INTO documents_fts(rowid, title, snippet, url)
                    VALUES (new.id, new.title, new.snippet, new.url);
                END;
                CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
                    INSERT INTO documents_fts(documents_fts, rowid, title, snippet, url)
                    VALUES ('delete', old.id, old.title, old.snippet, old.url);
                END;
                CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE OF title, snippet, url ON documents BEGIN
                    INSERT INTO documents_fts(documents_fts, rowid, title, snippet, url)
                    VALUES ('delete', old.id, old.title, old.snippet, old.url);
                    INSERT INTO documents_fts(rowid, title, snippet, url)
                    VALUES (new.id, new.title, new.snippet, new.url);
                END;
            """)
            # Migrate indexes created by the earlier local-index prototype.
            columns = {row["name"] for row in db.execute("PRAGMA table_info(documents)")}
            if "last_seen_at" not in columns:
                db.execute("ALTER TABLE documents ADD COLUMN last_seen_at REAL NOT NULL DEFAULT 0")
            if os.name != "nt":
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def document_count(self) -> int:
        """Indexed document count (0 when no index file exists yet)."""
        if not self.path.exists():
            return 0
        try:
            with self._connection() as db:
                return int(db.execute("SELECT count(*) FROM documents").fetchone()[0])
        except (OSError, sqlite3.Error, SourceUnavailableError):
            return 0

    def revision(self) -> int:
        if not self.path.exists():
            return 0
        try:
            with self._connection() as db:
                row = db.execute("SELECT value FROM index_meta WHERE key='revision'").fetchone()
                return int(row[0]) if row else 0
        except (OSError, sqlite3.Error, SourceUnavailableError):
            return 0

    def add_hits(self, hits: Iterable[SearchHit]) -> int:
        """Upsert bounded public result metadata; return changed row count."""
        now = time.time()
        changed = 0
        with self._connection() as db:
            for hit in hits:
                if hit.engine == "local-index" or not _public_web_url(hit.url):
                    continue
                parts = urlsplit(hit.url)
                url = parts._replace(fragment="").geturl()[:_MAX_URL_CHARS]
                key = canonical_url(url)
                if not key:
                    continue
                title = " ".join((hit.title or "").split())[:_MAX_TITLE_CHARS]
                snippet = " ".join((hit.snippet or "").split())[:_MAX_SNIPPET_CHARS]
                if not title and not snippet:
                    continue
                published_at = str(hit.published_at or "")[:_MAX_DATE_CHARS] or None
                modified_at = str(hit.modified_at or "")[:_MAX_DATE_CHARS] or None
                date_kind = str(hit.date_kind or "")[:32]
                date_evidence = str(hit.raw.get("date_evidence") or "")[:_MAX_EVIDENCE_CHARS]
                content_hash = hashlib.sha256(
                    f"{title}\n{snippet}\n{published_at or ''}\n{modified_at or ''}\n{date_kind}\n{date_evidence}".encode("utf-8")
                ).hexdigest()
                existing = db.execute(
                    "SELECT first_seen_at, source_engines, content_hash FROM documents WHERE canonical_url=?",
                    (key,),
                ).fetchone()
                try:
                    sources = set(json.loads(existing["source_engines"])) if existing else set()
                except (TypeError, json.JSONDecodeError):
                    sources = set()
                if hit.engine:
                    sources.add(str(hit.engine)[:80])
                sources_json = json.dumps(sorted(sources))
                values = (
                    key, url, title, snippet, domain_of(url), published_at,
                    modified_at, date_kind, date_evidence, sources_json, content_hash,
                    float(existing["first_seen_at"]) if existing else now, now, now,
                )
                before = db.total_changes
                db.execute("""
                    INSERT INTO documents(
                        canonical_url, url, title, snippet, hostname, published_at,
                        modified_at, date_kind, date_evidence, source_engines,
                        content_hash, first_seen_at, indexed_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(canonical_url) DO UPDATE SET
                        url=excluded.url,
                        title=excluded.title,
                        snippet=excluded.snippet,
                        hostname=excluded.hostname,
                        published_at=excluded.published_at,
                        modified_at=excluded.modified_at,
                        date_kind=excluded.date_kind,
                        date_evidence=excluded.date_evidence,
                        source_engines=excluded.source_engines,
                        content_hash=excluded.content_hash,
                        indexed_at=CASE WHEN documents.content_hash != excluded.content_hash
                                        THEN excluded.indexed_at ELSE documents.indexed_at END,
                        last_seen_at=excluded.last_seen_at
                    WHERE documents.content_hash != excluded.content_hash
                       OR documents.source_engines != excluded.source_engines
                       OR documents.url != excluded.url
                       OR documents.last_seen_at != excluded.last_seen_at
                """, values)
                if db.total_changes > before:
                    changed += 1
            count = int(db.execute("SELECT count(*) FROM documents").fetchone()[0])
            excess = count - self.max_documents
            if excess > 0:
                db.execute("""
                    DELETE FROM documents WHERE id IN (
                        SELECT id FROM documents ORDER BY last_seen_at ASC, id ASC LIMIT ?
                    )
                """, (excess,))
                changed += excess
            if changed:
                db.execute("UPDATE index_meta SET value=value+1 WHERE key='revision'")
        return changed

    def search(self, query: str, limit: int, *, offset: int = 0) -> List[SearchHit]:
        site_scopes, cleaned_query = parse_site_scopes(query or "")
        match = _safe_match_query(cleaned_query)
        query_terms = {term for term in term_set(_NEGATIVE.sub(" ", cleaned_query))
                       if term not in _INDEX_STOPWORDS and len(term) > 2}
        if not match or limit <= 0 or not self.path.exists():
            return []
        with self._connection() as db:
            rows = db.execute("""
                SELECT d.*, bm25(documents_fts, 6.0, 1.0, 0.0) AS rank
                FROM documents_fts
                JOIN documents AS d ON d.id=documents_fts.rowid
                WHERE documents_fts MATCH ?
                ORDER BY rank ASC, d.last_seen_at DESC
                LIMIT ?
            """, (match, min(500, max(50, limit + offset)))).fetchall()
        hits: List[SearchHit] = []
        for row in rows:
            if site_scopes and not any(scope_matches(row["url"], scope) for scope in site_scopes):
                continue
            row_terms = term_set(f"{row['title']} {row['snippet']} {row['url']}")
            minimum_overlap = min(2, len(query_terms))
            if len(query_terms & row_terms) < minimum_overlap:
                continue
            try:
                sources = json.loads(row["source_engines"] or "[]")
            except (TypeError, json.JSONDecodeError):
                sources = []
            raw: Dict[str, Any] = {
                "retrieval_mode": "local_index",
                "indexed_at": datetime_from_epoch(row["indexed_at"]),
                "first_seen_at": datetime_from_epoch(row["first_seen_at"]),
                "source_engines": sources,
                "source_family": "local-cache",
                "bm25": float(row["rank"]),
            }
            if row["date_evidence"]:
                raw["date_evidence"] = row["date_evidence"]
            hits.append(SearchHit(
                title=row["title"], url=row["url"], snippet=row["snippet"],
                engine="local-index", position=len(hits) + 1, query=query,
                published_at=row["published_at"], modified_at=row["modified_at"],
                date_kind=row["date_kind"], raw=raw,
            ))
        page = hits[max(0, offset):max(0, offset) + min(max(1, limit), 50)]
        for position, hit in enumerate(page, start=1):
            hit.position = position
        return page


def datetime_from_epoch(value: Any) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(float(value), timezone.utc).isoformat(timespec="seconds")


class LocalIndexBackend(SearchBackend):
    name = "local-index"
    paginated = True
    handled = {
        "date_from": POST, "date_to": POST, "include_domains": POST,
        "exclude_domains": POST, "file_type": POST,
    }

    def __init__(self, *, index: Optional[SQLiteSearchIndex] = None,
                 max_documents: int = _DEFAULT_MAX_DOCUMENTS) -> None:
        self.index = index or SQLiteSearchIndex(max_documents=max_documents)

    def availability(self):
        if not self.index.fts5_available():
            return False, "SQLite FTS5 is unavailable"
        return True, ""

    def search(self, query: str, filters: SearchFilters, limit: int, context: Any,
               *, offset: int = 0) -> List[SearchHit]:
        return self.index.search(query, limit, offset=offset)


__all__ = ["LocalIndexBackend", "SQLiteSearchIndex"]
