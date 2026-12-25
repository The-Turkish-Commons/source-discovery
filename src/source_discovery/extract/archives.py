"""Archives without downloading them: zip by its central directory, compressed streams by prefix.

* **zip** (also zip64): the central directory at the end of the file lists every member
  with its uncompressed size; members are read one by one (stored, deflate, bzip2).
* **gzip / bzip2 / xz** streams: the start of the stream is decompressed (the content of
  ``corpus.txt.gz``, or the first members of a ``.tar.gz``).
* **tar**: the members found in a (decompressed) prefix.

Every decompression stops at an output limit, so a decompression bomb costs at most that.
"""

from __future__ import annotations

import bz2
import lzma
import struct
import zlib
from dataclasses import dataclass
from typing import Any

from source_discovery.extract.remote import RemoteError, RemoteFile

_EOCD = b"PK\x05\x06"
_EOCD64_LOCATOR = b"PK\x06\x07"
_EOCD64 = b"PK\x06\x06"
_CENTRAL = b"PK\x01\x02"
_LOCAL = b"PK\x03\x04"

STREAM_SUFFIXES = {
    "gz": "gz", "tgz": "gz", "bz2": "bz2", "tbz2": "bz2", "xz": "xz", "txz": "xz", "zst": "zst", "tzst": "zst"
}  # fmt: skip


@dataclass
class ZipMember:
    name: str
    size: int  # uncompressed
    compressed: int
    method: int
    offset: int  # of the local header
    flags: int

    @property
    def encrypted(self) -> bool:
        return bool(self.flags & 1)

    @property
    def is_dir(self) -> bool:
        return self.name.endswith("/")


async def list_zip(remote: RemoteFile, *, max_directory_bytes: int = 16_000_000) -> tuple[list[ZipMember], bool]:
    """The members of a remote zip archive and whether the listing is complete."""
    size = await remote.ensure_size()
    tail_length = min(size, 65_557)  # EOCD (22 bytes) and a comment of up to 65,535 bytes
    tail = await remote.read(size - tail_length, tail_length)
    position = tail.rfind(_EOCD)
    if position < 0 or len(tail) - position < 22:
        raise RemoteError("not a zip archive (no end of central directory)")
    # signature, disk numbers (2 × 2), entries on this disk, total entries, size, offset
    entries, directory_size, directory_offset = struct.unpack("<10xHII", tail[position : position + 20])
    if entries == 0xFFFF or directory_size == 0xFFFFFFFF or directory_offset == 0xFFFFFFFF:
        locator = tail.rfind(_EOCD64_LOCATOR, 0, position)
        if locator < 0:
            raise RemoteError("zip64 archive without a locator")
        (record_offset,) = struct.unpack("<Q", tail[locator + 8 : locator + 16])
        record = await remote.read(record_offset, 56)
        if not record.startswith(_EOCD64):
            raise RemoteError("damaged zip64 end of central directory")
        entries, directory_size, directory_offset = struct.unpack("<QQQ", record[32:56])
    complete = directory_size <= max_directory_bytes
    directory = await remote.read(directory_offset, min(directory_size, max_directory_bytes))
    members: list[ZipMember] = []
    index = 0
    while index + 46 <= len(directory) and directory[index : index + 4] == _CENTRAL:
        (flags, method, _time, _date, _crc, compressed, size_, name_len, extra_len, comment_len) = struct.unpack(
            "<HHHHIIIHHH", directory[index + 8 : index + 34]
        )
        (offset,) = struct.unpack("<I", directory[index + 42 : index + 46])
        start = index + 46
        raw_name = directory[start : start + name_len]
        extra = directory[start + name_len : start + name_len + extra_len]
        if len(raw_name) < name_len:
            complete = False
            break
        if 0xFFFFFFFF in (compressed, size_, offset):
            size_, compressed, offset = _zip64_extra(extra, size_, compressed, offset)
        name = raw_name.decode("utf-8" if flags & 0x800 else "cp437", errors="replace")
        members.append(ZipMember(name, size_, compressed, method, offset, flags))
        index = start + name_len + extra_len + comment_len
    if len(members) < entries:
        complete = False
    return members, complete


def _zip64_extra(extra: bytes, size: int, compressed: int, offset: int) -> tuple[int, int, int]:
    position = 0
    while position + 4 <= len(extra):
        header, length = struct.unpack("<HH", extra[position : position + 4])
        if header == 0x0001:
            values = extra[position + 4 : position + 4 + length]
            cursor = 0
            if size == 0xFFFFFFFF and cursor + 8 <= len(values):
                (size,) = struct.unpack("<Q", values[cursor : cursor + 8])
                cursor += 8
            if compressed == 0xFFFFFFFF and cursor + 8 <= len(values):
                (compressed,) = struct.unpack("<Q", values[cursor : cursor + 8])
                cursor += 8
            if offset == 0xFFFFFFFF and cursor + 8 <= len(values):
                (offset,) = struct.unpack("<Q", values[cursor : cursor + 8])
            break
        position += 4 + length
    return size, compressed, offset


async def read_zip_member(remote: RemoteFile, member: ZipMember, *, max_output: int) -> tuple[bytes, bool]:
    """The start of a member, decompressed (at most *max_output* bytes), and whether it is whole."""
    if member.encrypted:
        raise RemoteError("encrypted member")
    header = await remote.read(member.offset, 30)
    if not header.startswith(_LOCAL):
        raise RemoteError("damaged local header")
    name_len, extra_len = struct.unpack("<HH", header[26:30])
    start = member.offset + 30 + name_len + extra_len
    if member.method == 0:  # stored
        data = await remote.read(start, min(member.compressed, max_output))
        return data, len(data) >= member.size
    if member.method not in (8, 12):
        raise RemoteError(f"compression method {member.method} is not supported")
    # Compressed input needed for max_output bytes: read in steps until enough comes out.
    decompressor: Any = zlib.decompressobj(-15) if member.method == 8 else bz2.BZ2Decompressor()
    output = bytearray()
    position, end = start, start + member.compressed
    # Text compresses about 3:1: start with what that needs, then read more in growing steps.
    step = max(1 << 16, max_output // 3)
    while position < end and len(output) < max_output:
        chunk = await remote.read(position, min(step, end - position))
        if not chunk:
            break
        position += len(chunk)
        step = min(step * 2, 1 << 23)
        output += _decompress(decompressor, chunk, max_output - len(output))
    whole = position >= end and len(output) >= member.size
    return bytes(output[:max_output]), whole


def _decompress(decompressor: Any, data: bytes, limit: int) -> bytes:
    # zlib reads max_length=0 as "no limit": never pass it.
    if limit <= 0 or getattr(decompressor, "eof", False):
        return b""
    if isinstance(decompressor, (bz2.BZ2Decompressor, lzma.LZMADecompressor)):
        return bytes(decompressor.decompress(data, max_length=limit))
    return bytes(decompressor.decompress(data, limit))


def stream_kind(name: str) -> tuple[str, str] | None:
    """``(compression, inner name)`` for ``corpus.txt.gz``, ``data.tgz`` …, else ``None``."""
    base = name.rsplit("/", 1)[-1]
    if "." not in base:
        return None
    stem, extension = base.rsplit(".", 1)
    kind = STREAM_SUFFIXES.get(extension.lower())
    if kind is None:
        return None
    inner = stem + ".tar" if extension.lower() in ("tgz", "tbz2", "txz", "tzst") else stem
    return kind, inner


def decompress_prefix(data: bytes, kind: str, max_output: int) -> tuple[bytes, int]:
    """Decompress the start of a stream: ``(output, compressed bytes consumed)``."""
    decompressor: Any
    if kind == "gz":
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif kind == "bz2":
        decompressor = bz2.BZ2Decompressor()
    elif kind == "xz":
        decompressor = lzma.LZMADecompressor()
    elif kind == "zst":
        from source_discovery.extract.codecs import zstd_decompressor

        decompressor = zstd_decompressor()
        if decompressor is None:
            raise RemoteError("zstd needs Python 3.14 or the zstandard package (pip install source-discovery[zstd])")
    else:
        raise RemoteError(f"unknown compression {kind}")
    output = bytearray()
    consumed = 0
    step = 1 << 16
    for start in range(0, len(data), step):
        chunk = data[start : start + step]
        try:
            output += _decompress(decompressor, chunk, max_output - len(output))
        except (OSError, EOFError, lzma.LZMAError, zlib.error) as exc:
            if not output:
                raise RemoteError(f"cannot decompress: {exc}") from exc
            break
        consumed = start + len(chunk)
        if len(output) >= max_output:
            break
        if getattr(decompressor, "eof", False):
            break
    return bytes(output[:max_output]), consumed


def _pax_path(records: bytes) -> str | None:
    """The ``path`` of pax extended header records (``"<length> <key>=<value>\\n"`` …)."""
    position = 0
    while position < len(records):
        space = records.find(b" ", position)
        if space < 0:
            break
        try:
            length = int(records[position:space])
        except ValueError:
            break
        if length <= 0:
            break
        record = records[space + 1 : position + length - 1]
        key, _, value = record.partition(b"=")
        if key == b"path":
            return value.decode("utf-8", errors="replace")
        position += length
    return None


def tar_members(data: bytes, *, max_members: int = 10_000) -> list[tuple[str, bytes, int]]:
    """``(name, content, declared size)`` of the tar members in *data*; the last may be partial."""
    members: list[tuple[str, bytes, int]] = []
    position = 0
    long_name: str | None = None
    while position + 512 <= len(data) and len(members) < max_members:
        header = data[position : position + 512]
        if header == b"\0" * 512:
            break
        name = header[0:100].split(b"\0", 1)[0].decode("utf-8", errors="replace")
        try:
            size = int(header[124:136].split(b"\0", 1)[0].strip() or b"0", 8)
        except ValueError:
            break  # not a tar header
        typeflag = header[156:157]
        if header[257:262] == b"ustar":
            prefix = header[345:500].split(b"\0", 1)[0].decode("utf-8", errors="replace")
            if prefix:
                name = f"{prefix}/{name}"
        content = data[position + 512 : position + 512 + size]
        if typeflag == b"L":  # GNU long name for the next member
            long_name = content.split(b"\0", 1)[0].decode("utf-8", errors="replace")
        elif typeflag == b"x":  # POSIX (pax) attributes of the next member: its path may be long
            long_name = _pax_path(content) or long_name
        elif typeflag in (b"0", b"\0", b"7"):
            members.append((long_name or name, content, size))
            long_name = None
        else:
            long_name = None
        position += 512 + (size + 511) // 512 * 512
    return members
