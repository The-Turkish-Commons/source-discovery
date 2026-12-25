"""Local filesystem evidence store (SQLite index + gzip content-addressed blobs)."""

from __future__ import annotations

import contextlib
import datetime as dt
import gzip
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import zlib
from collections.abc import Collection, Iterable, Iterator
from pathlib import Path
from typing import Any, ClassVar

from pydantic import Field

from source_discovery.core.errors import IntegrityError, StorageError
from source_discovery.core.hashing import canonical_json, manifest_root, sha256_hex
from source_discovery.core.models import ArtifactRef, Evidence, isoformat, utcnow
from source_discovery.core.plugin import Params
from source_discovery.evidence.base import EvidenceStore, IntegrityReport, evidence_digest

__all__ = ["LocalEvidenceStore"]

#: What a damaged blob raises when it is decompressed: a cut stream (EOFError), a damaged one
#: (zlib.error), a bad header or checksum (OSError).
_DAMAGED = (OSError, EOFError, zlib.error)
_PAGE = 500  # evidence records read at a time

_SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    run_id TEXT,
    retrieved_at TEXT NOT NULL,
    digest TEXT NOT NULL,
    record TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS evidence_source_kind ON evidence(source_id, kind, retrieved_at);
CREATE INDEX IF NOT EXISTS evidence_run ON evidence(run_id);
CREATE TABLE IF NOT EXISTS artifacts (
    sha256 TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    media_type TEXT,
    url TEXT,
    created_at TEXT NOT NULL,
    seen_at TEXT,
    pruned_at TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    root TEXT NOT NULL,
    evidence_count INTEGER NOT NULL,
    sealed_at TEXT NOT NULL
);
"""
# Columns added since the first version: (column, type), added to the stores that lack them.
_ADDED_COLUMNS = {"artifacts": [("seen_at", "TEXT"), ("pruned_at", "TEXT")]}
# The latest records of each kind of every source (those of the run that holds the latest):
# what rescoring and reports read.
_LATEST_RECORDS = (
    "SELECT e.source_id, e.record FROM evidence e JOIN (SELECT x.source_id, x.kind, x.run_id FROM evidence x JOIN "
    "(SELECT source_id, kind, MAX(retrieved_at) AS latest FROM evidence GROUP BY source_id, kind) m "
    "ON x.source_id = m.source_id AND x.kind = m.kind AND x.retrieved_at = m.latest) k "
    "ON e.source_id = k.source_id AND e.kind = k.kind AND e.run_id IS k.run_id"
)


def _sync_directory(directory: Path) -> None:
    """Make a new name in *directory* durable (where a directory can be opened, as on POSIX)."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class LocalEvidenceStoreParams(Params):
    path: str = Field(default="evidence", description="Directory, relative to the workspace.")
    compress: bool = True
    verify_on_read: bool = True


class LocalEvidenceStore(EvidenceStore):
    """Evidence kept under ``<workspace>/evidence`` (portable, rsync-friendly)."""

    name: ClassVar[str] = "local"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = "SQLite index with gzip-compressed, SHA-256 addressed blobs."
    Params = LocalEvidenceStoreParams
    params: LocalEvidenceStoreParams

    def setup(self) -> None:
        base = Path(self.params.path).expanduser()
        if not base.is_absolute() and self.env.workspace is not None:
            base = self.env.workspace / base
        self.root = base
        self._db: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._json = False

    # -- lifecycle --------------------------------------------------------------
    def open(self) -> None:
        if self._db is not None:
            return
        try:
            (self.root / "blobs").mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(
                str(self.root / "evidence.sqlite"), check_same_thread=False, isolation_level=None
            )
        except (OSError, sqlite3.Error) as exc:
            raise StorageError(f"cannot open evidence store at {self.root}: {exc}") from exc
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA busy_timeout = 10000")
        self._db.executescript(_SCHEMA)
        for table, columns in _ADDED_COLUMNS.items():
            present = {row[1] for row in self._db.execute(f"PRAGMA table_info({table})")}
            for column, kind in columns:
                if column not in present:
                    # Added meanwhile by another process, or a read-only store: read as it is.
                    with contextlib.suppress(sqlite3.OperationalError):
                        self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        try:  # SQLite's JSON functions are built in since 3.38, and usually were before
            self._db.execute("SELECT json_remove('{}', '$.data')")
            self._json = True
        except sqlite3.OperationalError:
            self._json = False

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            self.open()
        assert self._db is not None
        return self._db

    # -- artifacts --------------------------------------------------------------
    def _blob_path(self, sha256: str) -> Path:
        suffix = ".gz" if self.params.compress else ""
        return self.root / "blobs" / "sha256" / sha256[:2] / sha256[2:4] / f"{sha256}{suffix}"

    def _find_blob(self, sha256: str) -> Path | None:
        for compress in (self.params.compress, not self.params.compress):
            suffix = ".gz" if compress else ""
            path = self.root / "blobs" / "sha256" / sha256[:2] / sha256[2:4] / f"{sha256}{suffix}"
            if path.is_file():
                return path
        return None

    def put_artifact(self, content: bytes, *, media_type: str | None = None, url: str | None = None) -> ArtifactRef:
        digest = sha256_hex(content)
        path = self._blob_path(digest)
        now = isoformat(utcnow())
        with self._lock:
            if self._find_blob(digest) is None:
                path.parent.mkdir(parents=True, exist_ok=True)
                payload = gzip.compress(content, mtime=0) if self.params.compress else content
                fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(payload)
                        # On disk before the row that names it is committed: after a power
                        # loss, a recorded artifact is never found empty.
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(tmp, path)
                except BaseException:
                    Path(tmp).unlink(missing_ok=True)
                    raise
                _sync_directory(path.parent)
            # Content stored again (a page that has not changed) is kept for another while, and
            # comes back if it had been pruned.
            cursor = self.db.execute(
                "UPDATE artifacts SET seen_at = ?, pruned_at = NULL WHERE sha256 = ?", (now, digest)
            )
            if cursor.rowcount == 0:
                self.db.execute(
                    "INSERT OR IGNORE INTO artifacts(sha256, size, media_type, url, created_at, seen_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (digest, len(content), media_type, url, now, now),
                )
        return ArtifactRef(sha256=digest, size=len(content), media_type=media_type, url=url)

    def _pruned_at(self, sha256: str) -> str | None:
        """When the artifact was pruned (a prune marks it before its blob is deleted), or None."""
        return (self.artifact_info(sha256) or {}).get("pruned_at")

    def get_artifact(self, sha256: str) -> bytes:
        path = self._find_blob(sha256)
        try:
            if path is None:
                raise FileNotFoundError(sha256)
            data = path.read_bytes()
            if path.suffix == ".gz":
                data = gzip.decompress(data)
        except FileNotFoundError:  # never stored, or pruned: perhaps while it was being read
            pruned = self._pruned_at(sha256)
            if pruned:
                raise StorageError(
                    f"artifact {sha256} was pruned on {pruned[:10]}: its content had not been stored for "
                    "a while and no current evidence cited it (evidence.keep_artifacts_for)"
                ) from None
            raise StorageError(f"artifact {sha256} not found") from None
        except _DAMAGED as exc:
            raise IntegrityError(f"artifact {sha256} is unreadable: {exc}") from exc
        if self.params.verify_on_read and sha256_hex(data) != sha256:
            raise IntegrityError(f"artifact {sha256} is corrupted")
        return data

    @staticmethod
    def _blob_digest(path: Path) -> str:
        """SHA-256 of a blob's content, read a megabyte at a time; raises what a damaged blob raises."""
        digest = hashlib.sha256()
        with gzip.open(path, "rb") if path.suffix == ".gz" else path.open("rb") as handle:
            while chunk := handle.read(1 << 20):
                digest.update(chunk)
        return digest.hexdigest()

    def has_artifact(self, sha256: str) -> bool:
        return self._find_blob(sha256) is not None

    def artifact_info(self, sha256: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM artifacts WHERE sha256 = ?", (sha256,)).fetchone()
        return dict(row) if row else None

    def iter_artifacts(self) -> Iterator[dict[str, Any]]:
        """The artifacts' rows, pruned ones included, read a page at a time."""
        last = ""
        while True:
            with self._lock:
                rows = self.db.execute(
                    "SELECT * FROM artifacts WHERE sha256 > ? ORDER BY sha256 LIMIT ?", (last, _PAGE)
                ).fetchall()
            for row in rows:
                yield dict(row)
            if len(rows) < _PAGE:
                return
            last = rows[-1]["sha256"]

    def prune_artifacts(
        self,
        older_than: dt.datetime,
        *,
        also_keep: Collection[str] = (),
        sources: Collection[str] | None = None,
    ) -> dict[str, int]:
        """Delete the artifacts whose content was not stored since *older_than*, unless still cited.

        Kept: an artifact stored again since then (an unchanged page is stored at each
        verification), one that the latest record of each kind of a source cites (what
        rescoring and reports read) when the source is one of *sources* (by default, any), and
        those in *also_keep* (the discovery responses the catalog cites). A pruned artifact's
        row stays, marked, and so does every evidence record: records and run manifests still
        verify. Storing the content again restores it. Returns the number of artifacts pruned
        and the bytes their blobs took.
        """
        cutoff = isoformat(older_than)
        with self._lock:
            rows = self.db.execute(
                "SELECT sha256 FROM artifacts WHERE pruned_at IS NULL AND COALESCE(seen_at, created_at) < ?",
                (cutoff,),
            ).fetchall()
        candidates = {row[0] for row in rows}.difference(also_keep)
        if candidates:
            with self._lock:
                for row in self.db.execute(_LATEST_RECORDS):  # a record at a time: they are most of the store
                    if sources is not None and row[0] not in sources:
                        continue  # a source removed from the catalog: nothing reads its evidence
                    record = json.loads(row[1])
                    for ref in record.get("artifacts") or ():
                        candidates.discard(ref.get("sha256"))
                    candidates.difference_update(_iter_excerpt_refs(record.get("data")))
        pruned = freed = 0
        doomed = sorted(candidates)
        for start in range(0, len(doomed), _PAGE):
            marked = []
            now = isoformat(utcnow())
            # Marked before their blobs are deleted: a prune cut short leaves blobs behind, never
            # evidence whose artifacts look lost.
            with self._lock:
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    for sha in doomed[start : start + _PAGE]:
                        cursor = self.db.execute(
                            "UPDATE artifacts SET pruned_at = ? WHERE sha256 = ? AND pruned_at IS NULL"
                            " AND COALESCE(seen_at, created_at) < ?",
                            (now, sha, cutoff),
                        )
                        if cursor.rowcount:
                            marked.append(sha)
                    self.db.execute("COMMIT")
                except BaseException:
                    self.db.execute("ROLLBACK")
                    raise
            pruned += len(marked)
            for sha in marked:
                path = self._find_blob(sha)
                if path is None:
                    continue
                try:
                    size = path.stat().st_size
                    path.unlink()
                except FileNotFoundError:
                    continue
                freed += size
        return {"artifacts": pruned, "bytes": freed}

    # -- evidence ---------------------------------------------------------------
    def add(self, evidence: Evidence) -> None:
        record = canonical_json(evidence.model_dump(mode="json")).decode("utf-8")
        with self._lock:
            self.db.execute(
                "INSERT OR IGNORE INTO evidence(id, source_id, kind, run_id, retrieved_at, digest, record)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    evidence.id,
                    evidence.source_id,
                    evidence.kind,
                    evidence.run_id,
                    isoformat(evidence.retrieved_at),
                    evidence.digest,
                    record,
                ),
            )

    @staticmethod
    def _decode(row: sqlite3.Row) -> Evidence:
        return Evidence.model_validate(json.loads(row["record"]))

    def get(self, evidence_id: str) -> Evidence | None:
        with self._lock:
            row = self.db.execute("SELECT record FROM evidence WHERE id = ?", (evidence_id,)).fetchone()
            if row is None and len(evidence_id) >= 8:
                rows = self.db.execute(
                    "SELECT record FROM evidence WHERE id LIKE ? LIMIT 2", (evidence_id + "%",)
                ).fetchall()
                row = rows[0] if len(rows) == 1 else None
        return self._decode(row) if row else None

    def latest(self, source_id: str, kinds: Iterable[str] | None = None) -> dict[str, Evidence]:
        return self._latest(source_id, kinds, record="e.record")

    def latest_without_data(self, source_id: str) -> dict[str, Evidence]:
        self.open()  # which finds out whether SQLite has its JSON functions
        if not self._json:
            return super().latest_without_data(source_id)
        # SQLite takes the data out before the record is decoded: the data is most of it.
        return self._latest(source_id, None, record="json_remove(e.record, '$.data')")

    def _latest(self, source_id: str, kinds: Iterable[str] | None, *, record: str) -> dict[str, Evidence]:
        wanted = list(kinds) if kinds is not None else None
        sql = (
            f"SELECT {record} AS record FROM evidence e JOIN (SELECT kind, MAX(retrieved_at) AS latest "
            "FROM evidence WHERE source_id = ? GROUP BY kind) m "
            "ON e.kind = m.kind AND e.retrieved_at = m.latest WHERE e.source_id = ?"
        )
        with self._lock:
            rows = self.db.execute(sql, (source_id, source_id)).fetchall()
        result: dict[str, Evidence] = {}
        for row in rows:
            evidence = self._decode(row)
            if wanted is None or evidence.kind in wanted:
                result[evidence.kind] = evidence
        return result

    def history(self, source_id: str, kind: str | None = None, limit: int = 50) -> list[Evidence]:
        sql = "SELECT record FROM evidence WHERE source_id = ?"
        params: list[Any] = [source_id]
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY retrieved_at DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self.db.execute(sql, params).fetchall()
        return [self._decode(r) for r in rows]

    def iter_evidence(self, run_id: str | None = None) -> Iterator[Evidence]:
        """Evidence records in the order they were stored, read a page at a time.

        All records used to be read at once: a year of 200 sources a day is about 2 GB of
        JSON, which the weekly integrity check and the exports held in memory.
        """
        sql = "SELECT rowid AS n, record FROM evidence WHERE rowid > ?"
        if run_id:
            sql += " AND run_id = ?"
        sql += " ORDER BY rowid LIMIT ?"
        last = 0  # rowids start at 1
        while True:
            with self._lock:
                rows = self.db.execute(sql, [last, *([run_id] if run_id else []), _PAGE]).fetchall()
            for row in rows:
                yield self._decode(row)
            if len(rows) < _PAGE:
                return
            last = rows[-1]["n"]

    def count(self, run_id: str | None = None) -> int:
        with self._lock:
            if run_id:
                row = self.db.execute("SELECT COUNT(*) FROM evidence WHERE run_id = ?", (run_id,)).fetchone()
            else:
                row = self.db.execute("SELECT COUNT(*) FROM evidence").fetchone()
        return int(row[0])

    # -- runs & integrity -------------------------------------------------------
    def _run_digests(self, run_id: str) -> list[str]:
        with self._lock:
            rows = self.db.execute("SELECT digest FROM evidence WHERE run_id = ?", (run_id,)).fetchall()
        return [r["digest"] for r in rows]

    def seal_run(self, run_id: str) -> str:
        digests = self._run_digests(run_id)
        root = manifest_root(digests)
        with self._lock:
            self.db.execute(
                "INSERT OR REPLACE INTO runs(run_id, root, evidence_count, sealed_at) VALUES (?, ?, ?, ?)",
                (run_id, root, len(digests), isoformat(utcnow())),
            )
        return root

    def run_root(self, run_id: str) -> str | None:
        with self._lock:
            row = self.db.execute("SELECT root FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return row["root"] if row else None

    def verify(self, run_id: str | None = None) -> IntegrityReport:
        report = IntegrityReport()
        artifact_refs: set[str] = set()
        for evidence in self.iter_evidence(run_id):
            report.evidence_checked += 1
            expected = evidence_digest(evidence)
            if expected != evidence.digest:
                report.problems.append(f"evidence {evidence.id}: digest mismatch")
            if evidence.id != evidence.digest[:32]:
                report.problems.append(f"evidence {evidence.id}: id does not match digest")
            artifact_refs.update(a.sha256 for a in evidence.artifacts)
            for excerpt in _iter_excerpt_refs(evidence.data):
                artifact_refs.add(excerpt)
        for sha in sorted(artifact_refs):
            path = self._find_blob(sha)
            try:
                if path is None:
                    raise FileNotFoundError(sha)
                digest = self._blob_digest(path)
            except FileNotFoundError:  # never stored, or pruned: perhaps while the check ran
                if self._pruned_at(sha):
                    report.artifacts_pruned += 1  # deleted on purpose (evidence.keep_artifacts_for)
                else:
                    report.artifacts_checked += 1
                    report.problems.append(f"artifact {sha}: missing")
                continue
            except _DAMAGED:  # a cut or damaged gzip stream raised EOFError or zlib.error, and stopped the check
                report.artifacts_checked += 1
                report.problems.append(f"artifact {sha}: unreadable")
                continue
            report.artifacts_checked += 1
            if digest != sha:
                report.problems.append(f"artifact {sha}: content hash mismatch")
        with self._lock:
            if run_id:
                rows = self.db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM runs").fetchall()
        for row in rows:
            report.runs_checked += 1
            digests = self._run_digests(row["run_id"])
            if manifest_root(digests) != row["root"]:
                report.problems.append(f"run {row['run_id']}: manifest root mismatch")
        return report


def _iter_excerpt_refs(value: Any) -> Iterator[str]:
    """Artifact hashes cited inside evidence data (``{"artifact": sha, ...}``)."""
    if isinstance(value, dict):
        sha = value.get("artifact")
        if isinstance(sha, str) and len(sha) == 64:
            yield sha
        for item in value.values():
            yield from _iter_excerpt_refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_excerpt_refs(item)
