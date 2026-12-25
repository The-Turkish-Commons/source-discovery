"""Local filesystem evidence store (SQLite index + gzip content-addressed blobs)."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import zlib
from collections.abc import Iterable, Iterator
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
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    root TEXT NOT NULL,
    evidence_count INTEGER NOT NULL,
    sealed_at TEXT NOT NULL
);
"""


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
        with self._lock:
            if self._find_blob(digest) is None:
                path.parent.mkdir(parents=True, exist_ok=True)
                payload = gzip.compress(content, mtime=0) if self.params.compress else content
                fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(payload)
                    os.replace(tmp, path)
                except BaseException:
                    Path(tmp).unlink(missing_ok=True)
                    raise
            self.db.execute(
                "INSERT OR IGNORE INTO artifacts(sha256, size, media_type, url, created_at) VALUES (?, ?, ?, ?, ?)",
                (digest, len(content), media_type, url, isoformat(utcnow())),
            )
        return ArtifactRef(sha256=digest, size=len(content), media_type=media_type, url=url)

    def get_artifact(self, sha256: str) -> bytes:
        path = self._find_blob(sha256)
        if path is None:
            raise StorageError(f"artifact {sha256} not found")
        try:
            data = path.read_bytes()
            if path.suffix == ".gz":
                data = gzip.decompress(data)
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
        with self._lock:
            rows = self.db.execute("SELECT * FROM artifacts ORDER BY sha256").fetchall()
        for row in rows:
            yield dict(row)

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
            report.artifacts_checked += 1
            path = self._find_blob(sha)
            if path is None:
                report.problems.append(f"artifact {sha}: missing")
                continue
            try:
                digest = self._blob_digest(path)
            except _DAMAGED:  # a cut or damaged gzip stream raised EOFError or zlib.error, and stopped the check
                report.problems.append(f"artifact {sha}: unreadable")
                continue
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
