"""Parquet files without downloading them: text volume from the footer, samples from one page.

The footer (at the end of the file, read by a range request) lists the columns and, per
row group, their sizes. Text columns are the string columns whose values are long enough
to be prose (not identifiers or labels); their sizes give the text volume, exactly when the
writer recorded ``SizeStatistics``. A sample is read from the start of the largest text
column: its dictionary page or its first data pages (PLAIN encoding), decompressed with
the column's codec (Snappy, gzip, LZ4 or, when installed, zstd and Brotli).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any

from source_discovery.extract.codecs import CodecError, parquet_decompress
from source_discovery.extract.remote import RemoteError, RemoteFile
from source_discovery.extract.thrift import ThriftError, read_struct

_MAGIC = b"PAR1"
_BYTE_ARRAY = 6
_STRING_CONVERTED = {0, 16, 19}  # UTF8, ENUM, JSON
_STRING_LOGICAL = {1, 4, 7}  # STRING, ENUM, JSON


@dataclass
class ParquetColumn:
    path: str
    string: bool
    max_definition: int
    max_repetition: int
    codec: int = 0
    values: int = 0
    uncompressed: int = 0
    compressed: int = 0
    value_bytes: int = 0  # bytes of the values themselves (from SizeStatistics, or estimated)
    exact: bool = True
    first_chunk: tuple[int, int] | None = None  # (offset, compressed size) in the first row group

    @property
    def average(self) -> float:
        return self.value_bytes / self.values if self.values else 0.0


@dataclass
class ParquetInfo:
    rows: int
    row_groups: int
    columns: list[ParquetColumn] = field(default_factory=list)
    created_by: str | None = None

    def text_columns(self, min_average: float = 20.0) -> list[ParquetColumn]:
        """String columns whose values average at least *min_average* bytes: prose, not codes."""
        return sorted((c for c in self.columns if c.string and c.average >= min_average), key=lambda c: -c.value_bytes)


def _text(value: Any) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value or "")


def _leaves(schema: list[dict[int, Any]]) -> list[tuple[str, dict[int, Any], int, int]]:
    """``(dotted path, schema element, max definition level, max repetition level)`` of each leaf."""
    leaves: list[tuple[str, dict[int, Any], int, int]] = []
    index = 1

    def walk(count: int, path: list[str], definition: int, repetition: int, depth: int) -> None:
        nonlocal index
        if depth > 64:
            raise ThriftError("schema nested too deep")
        for _ in range(count):
            if index >= len(schema):
                raise ThriftError("schema shorter than declared")
            element = schema[index]
            index += 1
            kind = element.get(3, 0)
            level_def = definition + (1 if kind in (1, 2) else 0)
            level_rep = repetition + (1 if kind == 2 else 0)
            name = [*path, _text(element.get(4))]
            children = int(element.get(5) or 0)
            if children:
                walk(children, name, level_def, level_rep, depth + 1)
            else:
                leaves.append((".".join(name), element, level_def, level_rep))

    if schema:
        walk(int(schema[0].get(5) or 0), [], 0, 0, 0)
    return leaves


def _is_string(element: dict[int, Any]) -> bool:
    if element.get(1) != _BYTE_ARRAY:
        return False
    logical = element.get(10)
    if isinstance(logical, dict) and any(key in _STRING_LOGICAL for key in logical):
        return True
    return element.get(6) in _STRING_CONVERTED


async def parquet_info(remote: RemoteFile, *, max_footer: int = 16_000_000) -> ParquetInfo:
    """Read the footer of a remote Parquet file."""
    size = await remote.ensure_size()
    tail = await remote.read(max(0, size - 8), 8)
    if len(tail) < 8 or tail[4:] != _MAGIC:
        raise RemoteError("not a Parquet file")
    (length,) = struct.unpack("<I", tail[:4])
    if length > max_footer or length + 8 > size:
        raise RemoteError(f"Parquet footer of {length:,} bytes is too large")
    footer = await remote.read(size - 8 - length, length)
    try:
        meta, _ = read_struct(footer)
    except (ThriftError, IndexError) as exc:
        raise RemoteError(f"damaged Parquet footer: {exc}") from exc
    columns: dict[str, ParquetColumn] = {}
    for path, element, definition, repetition in _leaves(meta.get(2) or []):
        columns[path] = ParquetColumn(path, _is_string(element), definition, repetition)
    groups = meta.get(4) or []
    for group_index, group in enumerate(groups):
        for chunk in group.get(1) or []:
            data = chunk.get(3) or {}
            path = ".".join(_text(part) for part in data.get(3) or [])
            column = columns.get(path)
            if column is None:
                continue
            values = int(data.get(5) or 0)
            uncompressed = int(data.get(6) or 0)
            compressed = int(data.get(7) or 0)
            column.codec = int(data.get(4) or 0)
            column.values += values
            column.uncompressed += uncompressed
            column.compressed += compressed
            statistics = data.get(16) or {}
            if isinstance(statistics, dict) and statistics.get(1) is not None:
                column.value_bytes += int(statistics[1])
            else:
                # PLAIN byte arrays: 4 length bytes per value. (Dictionary-encoded columns
                # store each distinct value once: their size is a lower bound.)
                column.value_bytes += max(0, uncompressed - 4 * values)
                column.exact = False
            if group_index == 0:
                offsets = [int(data.get(key) or 0) for key in (11, 9)]
                start = min(o for o in offsets if o > 0) if any(o > 0 for o in offsets) else 0
                column.first_chunk = (start, compressed)
    created_by = _text(meta.get(6)) if meta.get(6) else None
    return ParquetInfo(int(meta.get(3) or 0), len(groups), list(columns.values()), created_by)


def _plain_byte_arrays(data: bytes, limit_chars: int) -> list[str]:
    values: list[str] = []
    position = total = 0
    while position + 4 <= len(data) and total < limit_chars:
        (length,) = struct.unpack("<I", data[position : position + 4])
        position += 4
        if position + length > len(data):
            break
        value = data[position : position + length].decode("utf-8", errors="replace")
        position += length
        values.append(value)
        total += len(value)
    return values


async def sample_column(
    remote: RemoteFile, column: ParquetColumn, *, max_input: int, max_output: int, max_chars: int
) -> list[str]:
    """String values from the first pages of *column* (its first row group)."""
    if column.first_chunk is None:
        return []
    offset, compressed = column.first_chunk
    # The start of a page holds plenty of sample text: read 1 MiB, more only for a whole dictionary.
    buffer = await remote.read(offset, min(compressed, max_input, 1 << 20))
    values: list[str] = []
    position = chars = 0
    while position < len(buffer) and chars < max_chars:
        try:
            header, start = read_struct(buffer, position)
        except (ThriftError, IndexError):
            break
        page_type = header.get(1)
        size = int(header.get(2) or 0)
        stored = int(header.get(3) or 0)
        body = buffer[start : start + stored]
        if len(body) < stored and page_type == 2 and start + stored <= min(compressed, max_input):
            buffer = await remote.read(offset, start + stored)
            body = buffer[start : start + stored]
        # A page larger than what was read or may be decompressed: its start is enough.
        partial = len(body) < stored or size > max_output
        position = start + stored
        try:
            found = _page_values(page_type, header, body, column, size, max_output, max_chars - chars, partial)
        except (CodecError, struct.error, IndexError):
            break
        values += found
        chars += sum(map(len, found))
        if partial:
            break
    return values


def _page_values(
    page_type: Any,
    header: dict[int, Any],
    body: bytes,
    column: ParquetColumn,
    size: int,
    max_output: int,
    limit: int,
    partial: bool,
) -> list[str]:
    if page_type == 2:  # dictionary page: the distinct values, PLAIN encoded
        return _plain_byte_arrays(parquet_decompress(column.codec, body, max_output, partial=partial), limit)
    if page_type == 0:  # data page v1: [repetition levels][definition levels][values]
        page = header.get(5) or {}
        if page.get(2) != 0:  # not PLAIN: dictionary indices or delta encodings
            return []
        raw = parquet_decompress(column.codec, body, max_output, partial=partial)
        position = 0
        for levels in (column.max_repetition, column.max_definition):
            if levels:
                (length,) = struct.unpack("<I", raw[position : position + 4])
                position += 4 + length
        return _plain_byte_arrays(raw[position:], limit)
    if page_type == 3:  # data page v2: uncompressed levels, then (compressed) values
        page = header.get(8) or {}
        if page.get(4) != 0:
            return []
        levels = int(page.get(5) or 0) + int(page.get(6) or 0)
        values = body[levels:]
        if page.get(7, True):
            values = parquet_decompress(column.codec, values, min(max_output, max(0, size - levels)), partial=partial)
        return _plain_byte_arrays(values, limit)
    return []
