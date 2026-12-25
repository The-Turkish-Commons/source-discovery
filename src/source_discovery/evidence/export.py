"""Export evidence as JSON Lines, a BagIt bag (RFC 8493) or a WARC 1.1 file."""

from __future__ import annotations

import base64
import datetime as dt
import gzip
import hashlib
import io
import json
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import BinaryIO

from source_discovery import __version__
from source_discovery.core.errors import IntegrityError, StorageError
from source_discovery.core.hashing import canonical_json
from source_discovery.core.models import Evidence, isoformat, utcnow
from source_discovery.evidence.store import LocalEvidenceStore

__all__ = ["export_bagit", "export_jsonl", "export_warc"]

_NAMESPACE = uuid.UUID("8f0d6a1e-3d0b-5b1c-9a51-5f8f1f3c0e11")


def _artifact_hashes(records: Iterable[Evidence]) -> list[str]:
    hashes: set[str] = set()
    for record in records:
        hashes.update(a.sha256 for a in record.artifacts)
    return sorted(hashes)


def _artifact(store: LocalEvidenceStore, sha: str) -> bytes | None:
    """An artifact's content, or None if it is missing or was pruned (perhaps during the export)."""
    try:
        return store.get_artifact(sha)
    except IntegrityError:  # a damaged blob is not left out without a word
        raise
    except StorageError:
        return None


def export_jsonl(store: LocalEvidenceStore, output: Path, run_id: str | None = None) -> int:
    """Write evidence records (one canonical JSON object per line)."""
    output.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with output.open("wb") as handle:
        for record in store.iter_evidence(run_id):
            handle.write(canonical_json(record.model_dump(mode="json")) + b"\n")
            count += 1
    return count


def export_bagit(store: LocalEvidenceStore, output: Path, run_id: str | None = None, description: str = "") -> Path:
    """Create a BagIt bag with evidence records and the artifacts they cite."""
    if output.exists() and any(output.iterdir()):
        raise FileExistsError(f"{output} exists and is not empty")
    data_dir = output / "data"
    (data_dir / "artifacts").mkdir(parents=True, exist_ok=True)
    manifest: list[tuple[str, str]] = []
    total_bytes = 0

    def write_payload(relative: str, content: bytes) -> None:
        nonlocal total_bytes
        path = output / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        manifest.append((hashlib.sha256(content).hexdigest(), relative))
        total_bytes += len(content)

    # Written as the records are read (they were all joined in memory first), and the
    # artifacts they cite are noted on the way.
    lines = hashlib.sha256()
    size = count = 0
    cited: set[str] = set()
    with (data_dir / "evidence.jsonl").open("wb") as handle:
        for record in store.iter_evidence(run_id):
            line = canonical_json(record.model_dump(mode="json")) + b"\n"
            handle.write(line)
            lines.update(line)
            size += len(line)
            count += 1
            cited.update(a.sha256 for a in record.artifacts)
    manifest.append((lines.hexdigest(), "data/evidence.jsonl"))
    total_bytes += size
    artifact_index = []
    for sha in sorted(cited):
        content = _artifact(store, sha)
        if content is None:
            continue
        write_payload(f"data/artifacts/{sha}", content)
        info = store.artifact_info(sha) or {}
        artifact_index.append(
            {"sha256": sha, "size": len(content), "media_type": info.get("media_type"), "url": info.get("url")}
        )
    runs = {}
    if run_id:
        runs[run_id] = store.run_root(run_id)
    write_payload(
        "data/index.json",
        json.dumps(
            {
                "run_id": run_id,
                "run_roots": runs,
                "artifacts": artifact_index,
                "evidence_count": count,
                "generator": f"source-discovery {__version__}",
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ).encode("utf-8"),
    )

    (output / "bagit.txt").write_text("BagIt-Version: 1.0\nTag-File-Character-Encoding: UTF-8\n", encoding="utf-8")
    manifest_text = "".join(f"{digest}  {path}\n" for digest, path in sorted(manifest, key=lambda m: m[1]))
    (output / "manifest-sha256.txt").write_text(manifest_text, encoding="utf-8")
    info_lines = [
        f"Bagging-Date: {dt.date.today().isoformat()}",
        f"Bag-Software-Agent: source-discovery {__version__}",
        f"Payload-Oxum: {total_bytes}.{len(manifest)}",
        "External-Description: " + (description or "Source Discovery evidence export"),
    ]
    if run_id:
        info_lines.append(f"Internal-Sender-Identifier: {run_id}")
    (output / "bag-info.txt").write_text("\n".join(info_lines) + "\n", encoding="utf-8")
    tag_lines = []
    for name in ("bagit.txt", "bag-info.txt", "manifest-sha256.txt"):
        digest = hashlib.sha256((output / name).read_bytes()).hexdigest()
        tag_lines.append(f"{digest}  {name}\n")
    (output / "tagmanifest-sha256.txt").write_text("".join(tag_lines), encoding="utf-8")
    return output


def _b32_digest(content: bytes) -> str:
    return "sha256:" + base64.b32encode(hashlib.sha256(content).digest()).decode("ascii")


def _warc_record(headers: list[tuple[str, str]], block: bytes) -> bytes:
    head = "WARC/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers)
    head += f"Content-Length: {len(block)}\r\n\r\n"
    return head.encode("utf-8") + block + b"\r\n\r\n"


def _write_record(handle: BinaryIO, record: bytes, compress: bool) -> None:
    if compress:
        buffer = io.BytesIO()
        with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as gz:
            gz.write(record)
        handle.write(buffer.getvalue())
    else:
        handle.write(record)


def export_warc(store: LocalEvidenceStore, output: Path, run_id: str | None = None) -> Path:
    """Write artifacts as ``resource`` records and evidence as ``metadata`` records."""
    output.parent.mkdir(parents=True, exist_ok=True)
    compress = output.name.endswith(".gz")
    now = isoformat(utcnow()) or ""
    with output.open("wb") as handle:
        info = (
            f"software: source-discovery/{__version__}\r\n"
            f"format: WARC File Format 1.1\r\n"
            f"description: Source Discovery evidence export{' for run ' + run_id if run_id else ''}\r\n"
        ).encode()
        _write_record(
            handle,
            _warc_record(
                [
                    ("WARC-Type", "warcinfo"),
                    ("WARC-Record-ID", f"<urn:uuid:{uuid.uuid4()}>"),
                    ("WARC-Date", now),
                    ("WARC-Filename", output.name),
                    ("Content-Type", "application/warc-fields"),
                    ("WARC-Block-Digest", _b32_digest(info)),
                ],
                info,
            ),
            compress,
        )
        artifact_ids: dict[str, str] = {}
        # Two passes over the records, which are not all held in memory: the artifacts they
        # cite, then the records, which refer to them.
        for sha in _artifact_hashes(store.iter_evidence(run_id)):
            content = _artifact(store, sha)
            if content is None:
                continue
            meta = store.artifact_info(sha) or {}
            record_id = f"<urn:uuid:{uuid.uuid5(_NAMESPACE, 'artifact:' + sha)}>"
            artifact_ids[sha] = record_id
            _write_record(
                handle,
                _warc_record(
                    [
                        ("WARC-Type", "resource"),
                        ("WARC-Record-ID", record_id),
                        ("WARC-Date", str(meta.get("created_at") or now)),
                        ("WARC-Target-URI", str(meta.get("url") or f"urn:sha256:{sha}")),
                        ("Content-Type", str(meta.get("media_type") or "application/octet-stream")),
                        ("WARC-Block-Digest", _b32_digest(content)),
                    ],
                    content,
                ),
                compress,
            )
        for record in store.iter_evidence(run_id):
            block = canonical_json(record.model_dump(mode="json"))
            headers = [
                ("WARC-Type", "metadata"),
                ("WARC-Record-ID", f"<urn:uuid:{uuid.uuid5(_NAMESPACE, 'evidence:' + record.digest)}>"),
                ("WARC-Date", isoformat(record.retrieved_at) or now),
                ("WARC-Target-URI", record.subject if "://" in record.subject else f"urn:source:{record.source_id}"),
                ("Content-Type", "application/json"),
                ("WARC-Block-Digest", _b32_digest(block)),
            ]
            if record.artifacts and record.artifacts[0].sha256 in artifact_ids:
                headers.append(("WARC-Refers-To", artifact_ids[record.artifacts[0].sha256]))
            _write_record(handle, _warc_record(headers, block), compress)
    return output
