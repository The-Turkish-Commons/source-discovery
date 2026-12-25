"""Decompressors with an output limit: Snappy and LZ4 (pure Python), zstd and Brotli when installed.

Parquet pages and some archives use codecs the standard library lacks. Snappy and LZ4
blocks are simple enough to decode here; zstd needs Python 3.14 (``compression.zstd``) or
the ``zstandard`` package (``pip install source-discovery[zstd]``), Brotli the ``brotli``
package. Every function raises :class:`CodecError` for bad input and never returns more
than *max_output* bytes.
"""

from __future__ import annotations

import zlib
from typing import Any


class CodecError(ValueError):
    """The data cannot be decompressed (corrupt, too large or an unavailable codec)."""


def _copy(out: bytearray, offset: int, length: int) -> None:
    start = len(out) - offset
    if offset <= 0 or start < 0:
        raise CodecError("bad back-reference")
    if offset >= length:
        out += out[start : start + length]
    else:  # overlapping copy: the last `offset` bytes repeat
        pattern = out[start:]
        out += (pattern * (length // offset + 1))[:length]


def snappy(data: bytes, max_output: int, *, partial: bool = False) -> bytes:
    """Decompress a raw Snappy block; with *partial*, the output of a truncated block's start."""
    position = length = shift = 0
    while True:
        if position >= len(data):
            raise CodecError("truncated snappy header")
        byte = data[position]
        position += 1
        length |= (byte & 0x7F) << shift
        if not byte & 0x80:
            break
        shift += 7
        if shift > 35:
            raise CodecError("bad snappy header")
    if length > max_output and not partial:
        raise CodecError(f"snappy block of {length:,} bytes exceeds the limit")
    out = bytearray()
    end = len(data)
    while position < end and len(out) < max_output:
        tag = data[position]
        position += 1
        kind = tag & 3
        if kind == 0:
            size = tag >> 2
            if size >= 60:
                extra = size - 59
                size = int.from_bytes(data[position : position + extra], "little")
                position += extra
            size += 1
            if partial and position + size > end:
                out += data[position:end]
                break
            out += data[position : position + size]
            position += size
        else:
            if partial and position + 4 >= end:
                break
            if kind == 1:
                size = ((tag >> 2) & 7) + 4
                offset = ((tag >> 5) << 8) | data[position]
                position += 1
            elif kind == 2:
                size = (tag >> 2) + 1
                offset = int.from_bytes(data[position : position + 2], "little")
                position += 2
            else:
                size = (tag >> 2) + 1
                offset = int.from_bytes(data[position : position + 4], "little")
                position += 4
            _copy(out, offset, size)
        if len(out) > length:
            raise CodecError("snappy output longer than declared")
    return bytes(out[:max_output])


def lz4_block(data: bytes, max_output: int, *, partial: bool = False) -> bytes:
    """Decompress a raw LZ4 block (no frame); with *partial*, the start of a truncated block."""
    out = bytearray()
    position, end = 0, len(data)
    while position < end and (not partial or len(out) < max_output):
        token = data[position]
        position += 1
        literals = token >> 4
        if literals == 15:
            while True:
                byte = data[position]
                position += 1
                literals += byte
                if byte != 255:
                    break
        out += data[position : position + literals]
        position += literals
        if position >= end or (partial and position + 2 >= end):
            break
        offset = data[position] | (data[position + 1] << 8)
        position += 2
        size = token & 15
        if size == 15:
            while True:
                byte = data[position]
                position += 1
                size += byte
                if byte != 255:
                    break
        _copy(out, offset, size + 4)
        if len(out) > max_output and not partial:
            raise CodecError("lz4 output exceeds the limit")
    return bytes(out[:max_output])


def _zstd_module() -> Any:
    try:
        from compression import zstd  # Python 3.14+

        return zstd
    except ImportError:
        pass
    try:
        import zstandard

        return zstandard
    except ImportError:
        return None


def zstd_available() -> bool:
    return _zstd_module() is not None


def zstd_decompressor() -> Any:
    """An object with ``decompress(data, max_length)`` semantics like ``zlib``'s, or ``None``."""
    module = _zstd_module()
    if module is None:
        return None
    if hasattr(module, "ZstdDecompressor") and hasattr(module.ZstdDecompressor, "decompressobj"):
        return _ZstandardStream(module.ZstdDecompressor().decompressobj())
    return _StdlibZstd(module.ZstdDecompressor())


class _ZstandardStream:
    """``zstandard``'s streaming decompressor, limited like ``zlib.decompressobj``."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.pending = b""
        self.eof = False

    def decompress(self, data: bytes, max_length: int) -> bytes:
        self.pending += self.inner.decompress(data)
        out, self.pending = self.pending[:max_length], self.pending[max_length:]
        self.eof = bool(getattr(self.inner, "eof", False)) and not self.pending
        return out


class _StdlibZstd:
    def __init__(self, inner: Any) -> None:
        self.inner = inner

    @property
    def eof(self) -> bool:
        return bool(self.inner.eof)

    def decompress(self, data: bytes, max_length: int) -> bytes:
        return bytes(self.inner.decompress(data, max_length=max_length))


def zstd(data: bytes, max_output: int, *, partial: bool = False) -> bytes:
    decompressor = zstd_decompressor()
    if decompressor is None:
        raise CodecError("zstd needs Python 3.14 or the zstandard package (pip install source-discovery[zstd])")
    try:
        out = decompressor.decompress(data, max_output + 1)
    except Exception as exc:
        raise CodecError(f"zstd: {exc}") from exc
    if len(out) > max_output and not partial:
        raise CodecError("zstd output exceeds the limit")
    return bytes(out[:max_output])


def gzip(data: bytes, max_output: int, *, partial: bool = False) -> bytes:
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = decompressor.decompress(data, max_output + 1)
    except zlib.error as exc:
        raise CodecError(f"gzip: {exc}") from exc
    if len(out) > max_output and not partial:
        raise CodecError("gzip output exceeds the limit")
    return out[:max_output]


def brotli(data: bytes, max_output: int) -> bytes:
    try:
        import brotli as module
    except ImportError as exc:
        raise CodecError("brotli needs the brotli package") from exc
    try:
        out = module.decompress(data)
    except Exception as exc:
        raise CodecError(f"brotli: {exc}") from exc
    if len(out) > max_output:
        raise CodecError("brotli output exceeds the limit")
    return bytes(out)


def hadoop_lz4(data: bytes, max_output: int) -> bytes:
    """Parquet's deprecated LZ4 codec: Hadoop framing (big-endian sizes), else a raw block."""
    out = bytearray()
    position = 0
    try:
        while position + 8 <= len(data):
            expected = int.from_bytes(data[position : position + 4], "big")
            size = int.from_bytes(data[position + 4 : position + 8], "big")
            if size <= 0 or position + 8 + size > len(data) or expected > max_output:
                raise CodecError("not hadoop framing")
            block = lz4_block(data[position + 8 : position + 8 + size], expected)
            out += block
            position += 8 + size
        if position == len(data) and out:
            return bytes(out)
    except (CodecError, IndexError):
        pass
    try:
        return lz4_block(data, max_output)
    except IndexError as exc:
        raise CodecError("truncated lz4 block") from exc


PARQUET_CODECS = {0: "uncompressed", 1: "snappy", 2: "gzip", 3: "lzo", 4: "brotli", 5: "lz4", 6: "zstd", 7: "lz4_raw"}


def parquet_decompress(codec: int, data: bytes, max_output: int, *, partial: bool = False) -> bytes:
    """Decompress a Parquet page compressed with *codec* (the ``CompressionCodec`` number).

    With *partial*, *data* may be the start of the page only, and the output is cut at
    *max_output* bytes instead of being refused.
    """
    try:
        if codec == 0:
            return data[:max_output]
        if codec == 1:
            return snappy(data, max_output, partial=partial)
        if codec == 2:
            return gzip(data, max_output, partial=partial)
        if codec == 4:
            return brotli(data, max_output)
        if codec == 5:
            return hadoop_lz4(data, max_output) if not partial else lz4_block(data[8:], max_output, partial=True)
        if codec == 6:
            return zstd(data, max_output, partial=partial)
        if codec == 7:
            return lz4_block(data, max_output, partial=partial)
    except IndexError as exc:
        raise CodecError("truncated block") from exc
    raise CodecError(f"compression codec {PARQUET_CODECS.get(codec, codec)} is not supported")
