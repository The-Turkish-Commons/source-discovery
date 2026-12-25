"""SQLite catalog of sources, discoveries, judgements, labels and priorities.

The catalog holds the *current state* (latest result per source and criterion).
The evidence store keeps the append-only, digest-protected history.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from source_discovery.core.errors import StorageError
from source_discovery.core.hashing import to_jsonable
from source_discovery.core.models import (
    Contribution,
    CriterionResult,
    Label,
    PriorityResult,
    Provenance,
    RunInfo,
    Source,
    Status,
    isoformat,
    parse_datetime,
    utcnow,
)
from source_discovery.core.urls import equivalent_uris

__all__ = ["Catalog"]

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    stages TEXT NOT NULL DEFAULT '[]',
    profile TEXT NOT NULL DEFAULT '',
    profile_digest TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    stats TEXT NOT NULL DEFAULT '{}',
    evidence_root TEXT
);
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    uri TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    host TEXT NOT NULL,
    title TEXT,
    description TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'new',
    priority_hint REAL NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    last_verified TEXT,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS sources_host ON sources(host);
CREATE INDEX IF NOT EXISTS sources_status ON sources(status);
CREATE TABLE IF NOT EXISTS discoveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    run_id TEXT,
    discoverer TEXT NOT NULL,
    plugin TEXT NOT NULL,
    query TEXT,
    api_url TEXT,
    artifact TEXT,
    rank INTEGER,
    retrieved_at TEXT NOT NULL,
    UNIQUE(source_id, discoverer, run_id)
);
CREATE INDEX IF NOT EXISTS discoveries_source ON discoveries(source_id);
CREATE TABLE IF NOT EXISTS criterion_results (
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    criterion TEXT NOT NULL,
    run_id TEXT,
    plugin TEXT NOT NULL,
    status TEXT NOT NULL,
    score REAL,
    confidence REAL NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    details TEXT NOT NULL DEFAULT '{}',
    evidence TEXT NOT NULL DEFAULT '[]',
    evaluated_at TEXT NOT NULL,
    PRIMARY KEY (source_id, criterion)
);
CREATE TABLE IF NOT EXISTS labels (
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    confidence REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    classifier TEXT NOT NULL DEFAULT '',
    run_id TEXT,
    PRIMARY KEY (source_id, name)
);
CREATE TABLE IF NOT EXISTS priorities (
    source_id TEXT PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    run_id TEXT,
    score REAL NOT NULL,
    rank INTEGER,
    tier TEXT,
    excluded INTEGER NOT NULL DEFAULT 0,
    reasons TEXT NOT NULL DEFAULT '[]',
    contributions TEXT NOT NULL DEFAULT '[]',
    adjustments TEXT NOT NULL DEFAULT '[]',
    computed_at TEXT NOT NULL
);
"""


def _dumps(value: Any) -> str:
    return json.dumps(to_jsonable(value), ensure_ascii=False, sort_keys=True)


def _loads(value: str | None, default: Any) -> Any:
    if value is None:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default


#: Prefix of ``sources.last_error`` for failures that say nothing about the source.
TRANSIENT_PREFIX = "transient: "


class Catalog:
    """Thread-safe wrapper around a SQLite database."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        try:
            self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        except sqlite3.Error as exc:
            raise StorageError(f"cannot open catalog {path}: {exc}") from exc
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        if str(path) != ":memory:":
            self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA busy_timeout = 10000")
        self._db.executescript(_SCHEMA)
        self._init_meta()

    def _init_meta(self) -> None:
        row = self._db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if row is None:
            self._db.execute("INSERT INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        elif int(row["value"]) > SCHEMA_VERSION:
            raise StorageError(f"catalog schema {row['value']} is newer than supported ({SCHEMA_VERSION})")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __enter__(self) -> Catalog:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            else:
                self._db.execute("COMMIT")

    def _query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    # -- runs -------------------------------------------------------------------
    def save_run(self, run: RunInfo) -> None:
        with self.transaction() as db:
            db.execute(
                """INSERT INTO runs(id, started_at, finished_at, stages, profile, profile_digest,
                       version, status, stats, evidence_root)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET finished_at=excluded.finished_at,
                       stages=excluded.stages, status=excluded.status, stats=excluded.stats,
                       evidence_root=excluded.evidence_root""",
                (
                    run.id,
                    isoformat(run.started_at),
                    isoformat(run.finished_at),
                    _dumps(run.stages),
                    run.profile,
                    run.profile_digest,
                    run.version,
                    run.status,
                    _dumps(run.stats),
                    run.evidence_root,
                ),
            )

    def get_run(self, run_id: str) -> RunInfo | None:
        rows = self._query("SELECT * FROM runs WHERE id = ?", (run_id,))
        return self._run(rows[0]) if rows else None

    def runs(self, limit: int = 20) -> list[RunInfo]:
        rows = self._query("SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,))
        return [self._run(r) for r in rows]

    def unfinished_runs(self) -> list[RunInfo]:
        """The runs left "running", and the failed or interrupted runs without an evidence root,
        oldest first."""
        rows = self._query(
            "SELECT * FROM runs WHERE status = 'running'"
            " OR (status IN ('failed', 'interrupted') AND evidence_root IS NULL) ORDER BY started_at"
        )
        return [self._run(r) for r in rows]

    @staticmethod
    def _run(row: sqlite3.Row) -> RunInfo:
        return RunInfo(
            id=row["id"],
            started_at=parse_datetime(row["started_at"]) or utcnow(),
            finished_at=parse_datetime(row["finished_at"]),
            stages=_loads(row["stages"], []),
            profile=row["profile"],
            profile_digest=row["profile_digest"],
            version=row["version"],
            status=row["status"],
            stats=_loads(row["stats"], {}),
            evidence_root=row["evidence_root"],
        )

    # -- sources ----------------------------------------------------------------
    def upsert_source(self, source: Source, provenance: Provenance | None = None) -> tuple[Source, bool]:
        """Insert or update a source; returns the stored source and whether it is new.

        A source stored under another spelling of its URI (see :func:`equivalent_uris`) is
        that source: it is updated, and keeps its id and URI.
        """
        with self.transaction() as db:
            row = db.execute("SELECT * FROM sources WHERE id = ?", (source.id,)).fetchone()
            twins = equivalent_uris(source.uri) if row is None else []
            if twins:
                row = db.execute(
                    f"SELECT * FROM sources WHERE uri IN ({', '.join('?' * len(twins))}) ORDER BY first_seen LIMIT 1",
                    twins,
                ).fetchone()
                if row is not None:
                    source = source.model_copy(update={"id": row["id"], "uri": row["uri"], "host": row["host"]})
            created = row is None
            if created:
                db.execute(
                    """INSERT INTO sources(id, uri, kind, host, title, description, metadata, status,
                           priority_hint, first_seen, last_seen, last_verified, last_error)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        source.id,
                        source.uri,
                        source.kind,
                        source.host,
                        source.title,
                        source.description,
                        _dumps(source.metadata),
                        source.status,
                        source.priority_hint,
                        isoformat(source.first_seen),
                        isoformat(source.last_seen),
                        isoformat(source.last_verified),
                        source.last_error,
                    ),
                )
                stored = source
            else:
                existing = self._source(row)
                metadata = dict(existing.metadata)
                incoming = dict(source.metadata)
                claims = dict(metadata.get("claims") or {})
                claims.update(incoming.pop("claims", {}) or {})
                metadata.update({k: v for k, v in incoming.items() if v not in (None, "", [], {})})
                if claims:
                    metadata["claims"] = claims
                stored = existing.model_copy(
                    update={
                        "title": existing.title or source.title,
                        "description": existing.description or source.description,
                        "metadata": metadata,
                        "priority_hint": max(existing.priority_hint, source.priority_hint),
                        "last_seen": source.last_seen,
                        "kind": existing.kind if existing.kind != "website" else source.kind,
                    }
                )
                db.execute(
                    """UPDATE sources SET title=?, description=?, metadata=?, priority_hint=?,
                           last_seen=?, kind=? WHERE id=?""",
                    (
                        stored.title,
                        stored.description,
                        _dumps(stored.metadata),
                        stored.priority_hint,
                        isoformat(stored.last_seen),
                        stored.kind,
                        stored.id,
                    ),
                )
            if provenance is not None:
                db.execute(
                    """INSERT OR IGNORE INTO discoveries(source_id, run_id, discoverer, plugin, query,
                           api_url, artifact, rank, retrieved_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        source.id,
                        provenance.run_id,
                        provenance.discoverer,
                        provenance.plugin,
                        provenance.query,
                        provenance.api_url,
                        provenance.artifact,
                        provenance.rank,
                        isoformat(provenance.retrieved_at),
                    ),
                )
                # Found again by the same discoverer: its first discovery and its latest are kept.
                # A daily run finds most sources again, and every report lists their discoveries.
                db.execute(
                    """DELETE FROM discoveries WHERE source_id = ? AND discoverer = ? AND id NOT IN (
                           SELECT MIN(id) FROM discoveries WHERE source_id = ? AND discoverer = ?
                           UNION SELECT MAX(id) FROM discoveries WHERE source_id = ? AND discoverer = ?)""",
                    (source.id, provenance.discoverer) * 3,
                )
        return stored, created

    def update_source_status(
        self,
        source_id: str,
        *,
        status: str | None = None,
        last_verified: datetime | None = None,
        last_error: str | None = None,
        clear_error: bool = False,
        title: str | None = None,
    ) -> None:
        assignments: list[str] = []
        params: list[Any] = []
        if title:
            assignments.append("title = COALESCE(NULLIF(title, ''), ?)")
            params.append(title[:500])
        if status is not None:
            assignments.append("status = ?")
            params.append(status)
        if last_verified is not None:
            assignments.append("last_verified = ?")
            params.append(isoformat(last_verified))
        if last_error is not None or clear_error:
            assignments.append("last_error = ?")
            params.append(last_error)
        if not assignments:
            return
        params.append(source_id)
        with self.transaction() as db:
            db.execute(f"UPDATE sources SET {', '.join(assignments)} WHERE id = ?", params)

    def get_source(self, ref: str) -> Source | None:
        """Look a source up by id, id prefix (≥6 chars) or URI."""
        rows = self._query("SELECT * FROM sources WHERE id = ? OR uri = ?", (ref, ref))
        if not rows and len(ref) >= 6:
            rows = self._query("SELECT * FROM sources WHERE id LIKE ? LIMIT 2", (ref + "%",))
            if len(rows) > 1:
                raise StorageError(f"ambiguous source id prefix {ref!r}")
        return self._source(rows[0]) if rows else None

    def sources(
        self,
        *,
        status: str | Iterable[str] | None = None,
        ids: Iterable[str] | None = None,
        limit: int | None = None,
        order: str = "priority",
        verified_before: datetime | None = None,
        retry_before: datetime | None = None,
        unverified_only: bool = False,
        excluded: bool | None = None,
    ) -> list[Source]:
        """Sources by status, verification time and priority, in ``order``.

        ``excluded`` keeps only the sources whose priority excludes them (True) or the others
        (False). Every source is held at once: for the whole of a large catalog, iterate
        ``iter_sources(source_ids(...))`` instead.
        """
        query = self._select(
            "s.*",
            status=status,
            ids=ids,
            limit=limit,
            order=order,
            verified_before=verified_before,
            retry_before=retry_before,
            unverified_only=unverified_only,
            excluded=excluded,
        )
        return [self._source(r) for r in self._query(*query)] if query else []

    def source_ids(
        self,
        *,
        status: str | Iterable[str] | None = None,
        limit: int | None = None,
        order: str = "priority",
        excluded: bool | None = None,
    ) -> list[str]:
        """The ids of the sources ``sources()`` returns, in the same order."""
        query = self._select("s.id", status=status, limit=limit, order=order, excluded=excluded)
        return [r["id"] for r in self._query(*query)] if query else []

    def iter_sources(self, ids: Sequence[str], *, batch: int = 500) -> Iterator[Source]:
        """The sources of ``ids`` in that order, read ``batch`` at a time.

        An id that is no longer in the catalog is skipped.
        """
        for start in range(0, len(ids), batch):
            chunk = list(ids[start : start + batch])
            rows = self._query(f"SELECT * FROM sources WHERE id IN ({', '.join('?' * len(chunk))})", chunk)
            found = {r["id"]: r for r in rows}
            for source_id in chunk:
                if source_id in found:
                    yield self._source(found[source_id])

    def _select(
        self,
        columns: str,
        *,
        status: str | Iterable[str] | None = None,
        ids: Iterable[str] | None = None,
        limit: int | None = None,
        order: str = "priority",
        verified_before: datetime | None = None,
        retry_before: datetime | None = None,
        unverified_only: bool = False,
        excluded: bool | None = None,
    ) -> tuple[str, list[Any]] | None:
        """The query of ``sources()`` for ``columns``, or None when it can return nothing."""
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            statuses = [status] if isinstance(status, str) else list(status)
            clauses.append(f"s.status IN ({', '.join('?' * len(statuses))})")
            params.extend(statuses)
        if ids is not None:
            id_list = list(ids)
            if not id_list:
                return None
            clauses.append(f"s.id IN ({', '.join('?' * len(id_list))})")
            params.extend(id_list)
        if unverified_only:
            clauses.append("s.last_verified IS NULL")
        elif verified_before is not None and retry_before is not None:
            clauses.append(
                "(s.last_verified IS NULL OR s.last_verified < ? "
                f"OR (s.last_error LIKE '{TRANSIENT_PREFIX}%' AND s.last_verified < ?))"
            )
            params.extend([isoformat(verified_before), isoformat(retry_before)])
        elif verified_before is not None:
            clauses.append("(s.last_verified IS NULL OR s.last_verified < ?)")
            params.append(isoformat(verified_before))
        if excluded is not None:
            clauses.append("COALESCE(p.excluded, 0) = ?")
            params.append(int(excluded))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        orders = {
            "priority": "COALESCE(p.excluded, 0) ASC, COALESCE(p.score, -1) DESC, "
            "s.priority_hint DESC, s.first_seen ASC",
            "oldest": "COALESCE(s.last_verified, '') ASC, s.first_seen ASC",
            "newest": "s.first_seen DESC",
            "random": "RANDOM()",
            "uri": "s.uri ASC",
        }
        sql = (
            f"SELECT {columns} FROM sources s LEFT JOIN priorities p ON p.source_id = s.id "
            f"{where} ORDER BY {orders.get(order, orders['priority'])}"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return sql, params

    def count_sources(self, status: str | None = None) -> int:
        if status is None:
            row = self._query("SELECT COUNT(*) AS n FROM sources")[0]
        else:
            row = self._query("SELECT COUNT(*) AS n FROM sources WHERE status = ?", (status,))[0]
        return int(row["n"])

    def discovery_artifacts(self) -> set[str]:
        """The archived API responses (artifact digests) that the discoveries cite."""
        rows = self._query("SELECT DISTINCT artifact FROM discoveries WHERE artifact IS NOT NULL")
        return {r["artifact"] for r in rows}

    def status_counts(self) -> dict[str, int]:
        rows = self._query("SELECT status, COUNT(*) AS n FROM sources GROUP BY status")
        return {r["status"]: int(r["n"]) for r in rows}

    def delete_source(self, source_id: str) -> bool:
        with self.transaction() as db:
            cursor = db.execute("DELETE FROM sources WHERE id = ?", (source_id,))
            return cursor.rowcount > 0

    def has_source(self, source_id: str) -> bool:
        return bool(self._query("SELECT 1 FROM sources WHERE id = ?", (source_id,)))

    def known_hosts(self) -> set[str]:
        return {r["host"] for r in self._query("SELECT DISTINCT host FROM sources")}

    def discoveries(self, source_id: str) -> list[Provenance]:
        rows = self._query("SELECT * FROM discoveries WHERE source_id = ? ORDER BY retrieved_at", (source_id,))
        return [
            Provenance(
                discoverer=r["discoverer"],
                plugin=r["plugin"],
                query=r["query"],
                api_url=r["api_url"],
                artifact=r["artifact"],
                rank=r["rank"],
                retrieved_at=parse_datetime(r["retrieved_at"]) or utcnow(),
                run_id=r["run_id"],
            )
            for r in rows
        ]

    @staticmethod
    def _source(row: sqlite3.Row) -> Source:
        return Source(
            id=row["id"],
            uri=row["uri"],
            kind=row["kind"],
            host=row["host"],
            title=row["title"],
            description=row["description"],
            metadata=_loads(row["metadata"], {}),
            status=row["status"],
            priority_hint=row["priority_hint"],
            first_seen=parse_datetime(row["first_seen"]) or utcnow(),
            last_seen=parse_datetime(row["last_seen"]) or utcnow(),
            last_verified=parse_datetime(row["last_verified"]),
            last_error=row["last_error"],
        )

    # -- criterion results ----------------------------------------------------------
    def save_results(
        self, source_id: str, results: Iterable[CriterionResult], run_id: str | None, *, replace: bool = True
    ) -> None:
        with self.transaction() as db:
            if replace:
                db.execute("DELETE FROM criterion_results WHERE source_id = ?", (source_id,))
            for result in results:
                db.execute(
                    """INSERT OR REPLACE INTO criterion_results(source_id, criterion, run_id, plugin,
                           status, score, confidence, message, details, evidence, evaluated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        source_id,
                        result.criterion,
                        run_id,
                        result.plugin,
                        result.status.value,
                        result.score,
                        result.confidence,
                        result.message,
                        _dumps(result.details),
                        _dumps(result.evidence),
                        isoformat(result.evaluated_at),
                    ),
                )

    def results(self, source_id: str) -> dict[str, CriterionResult]:
        rows = self._query("SELECT * FROM criterion_results WHERE source_id = ? ORDER BY criterion", (source_id,))
        return {
            r["criterion"]: CriterionResult(
                criterion=r["criterion"],
                plugin=r["plugin"],
                status=Status(r["status"]),
                score=r["score"],
                confidence=r["confidence"],
                message=r["message"],
                details=_loads(r["details"], {}),
                evidence=_loads(r["evidence"], []),
                evaluated_at=parse_datetime(r["evaluated_at"]) or utcnow(),
            )
            for r in rows
        }

    # -- labels -------------------------------------------------------------------
    def save_labels(self, source_id: str, labels: Iterable[Label], run_id: str | None) -> None:
        with self.transaction() as db:
            db.execute("DELETE FROM labels WHERE source_id = ?", (source_id,))
            for label in labels:
                db.execute(
                    """INSERT OR REPLACE INTO labels(source_id, name, value, confidence, reason,
                           classifier, run_id) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        source_id,
                        label.name,
                        _dumps(label.value),
                        label.confidence,
                        label.reason,
                        label.classifier,
                        run_id,
                    ),
                )

    def labels(self, source_id: str) -> dict[str, Label]:
        rows = self._query("SELECT * FROM labels WHERE source_id = ? ORDER BY name", (source_id,))
        return {
            r["name"]: Label(
                name=r["name"],
                value=_loads(r["value"], None),
                confidence=r["confidence"],
                reason=r["reason"],
                classifier=r["classifier"],
            )
            for r in rows
        }

    def label_names(self, ids: Sequence[str]) -> list[str]:
        """The names of the labels of the sources of ``ids``, sorted."""
        names: set[str] = set()
        for start in range(0, len(ids), 500):
            chunk = list(ids[start : start + 500])
            sql = f"SELECT DISTINCT name FROM labels WHERE source_id IN ({', '.join('?' * len(chunk))})"
            names.update(r["name"] for r in self._query(sql, chunk))
        return sorted(names)

    # -- priorities -----------------------------------------------------------------
    def save_priorities(self, priorities: Iterable[PriorityResult], run_id: str | None) -> None:
        with self.transaction() as db:
            for item in priorities:
                db.execute(
                    """INSERT OR REPLACE INTO priorities(source_id, run_id, score, rank, tier,
                           excluded, reasons, contributions, adjustments, computed_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        item.source_id,
                        run_id,
                        item.score,
                        item.rank,
                        item.tier,
                        int(item.excluded),
                        _dumps(item.reasons),
                        _dumps([c.model_dump(mode="json") for c in item.contributions]),
                        _dumps(item.adjustments),
                        isoformat(item.computed_at),
                    ),
                )

    def set_ranks(self, ranks: Iterable[tuple[str, int | None]]) -> None:
        """Set the rank of each source of ``(source_id, rank)`` that has a priority."""
        with self.transaction() as db:
            db.executemany("UPDATE priorities SET rank = ? WHERE source_id = ?", ((r, i) for i, r in ranks))

    def priority_states(self, ids: Sequence[str]) -> dict[str, tuple[bool, str | None]]:
        """Whether each source of ``ids`` that has a priority is excluded, and its tier."""
        states: dict[str, tuple[bool, str | None]] = {}
        for start in range(0, len(ids), 500):
            chunk = list(ids[start : start + 500])
            sql = f"SELECT source_id, excluded, tier FROM priorities WHERE source_id IN ({', '.join('?' * len(chunk))})"
            states.update((r["source_id"], (bool(r["excluded"]), r["tier"])) for r in self._query(sql, chunk))
        return states

    def priority(self, source_id: str) -> PriorityResult | None:
        rows = self._query("SELECT * FROM priorities WHERE source_id = ?", (source_id,))
        return self._priority(rows[0]) if rows else None

    def priorities(self) -> dict[str, PriorityResult]:
        """Every priority. Each holds a contribution per criterion: for the best ones of a large
        catalog, use ``best_priorities()``."""
        return {r["source_id"]: self._priority(r) for r in self._query("SELECT * FROM priorities")}

    def best_priorities(self, *, min_score: float = 0.0, limit: int | None = None) -> list[PriorityResult]:
        """The priorities of the sources that are not excluded, from ``min_score``, best first."""
        sql = "SELECT * FROM priorities WHERE excluded = 0 AND score >= ? ORDER BY score DESC, source_id"
        params: list[Any] = [min_score]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [self._priority(r) for r in self._query(sql, params)]

    @staticmethod
    def _priority(row: sqlite3.Row) -> PriorityResult:
        return PriorityResult(
            source_id=row["source_id"],
            score=row["score"],
            rank=row["rank"],
            tier=row["tier"],
            excluded=bool(row["excluded"]),
            reasons=_loads(row["reasons"], []),
            contributions=[Contribution(**c) for c in _loads(row["contributions"], [])],
            adjustments=_loads(row["adjustments"], []),
            computed_at=parse_datetime(row["computed_at"]) or utcnow(),
        )
