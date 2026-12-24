"""Hashing and canonical serialisation helpers used for evidence integrity."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Iterable
from enum import Enum
from typing import Any

from pydantic import BaseModel


def sha256_hex(data: bytes) -> str:
    """Return the hexadecimal SHA-256 digest of *data*."""
    return hashlib.sha256(data).hexdigest()


def _default(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=repr)
    if isinstance(value, bytes):
        return value.hex()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serialisable")


def canonical_json(value: Any) -> bytes:
    """Serialise *value* deterministically (sorted keys, compact, UTF-8)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_default).encode(
        "utf-8"
    )


def to_jsonable(value: Any) -> Any:
    """Round-trip *value* through canonical JSON to obtain plain Python data."""
    return json.loads(canonical_json(value))


def digest_json(value: Any) -> str:
    """SHA-256 of the canonical JSON representation of *value*."""
    return sha256_hex(canonical_json(value))


def manifest_root(digests: Iterable[str]) -> str:
    """Order-independent root hash over a collection of hex digests.

    The root is the SHA-256 of the sorted, newline-separated digests. It is cheap to
    recompute and lets a third party check that a published set of evidence records
    has not been altered, added to or truncated.
    """
    joined = "\n".join(sorted(digests)).encode("ascii")
    return sha256_hex(joined)
