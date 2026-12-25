"""A reader for the Thrift compact protocol (the encoding of Parquet metadata).

:func:`read_struct` returns a struct as ``{field id: value}``; nested structs are dicts and
lists are lists. Field names are not part of the encoding: the caller knows them.
"""

from __future__ import annotations

import struct
from typing import Any

_STOP, _TRUE, _FALSE, _BYTE, _I16, _I32, _I64, _DOUBLE, _BINARY, _LIST, _SET, _MAP, _STRUCT = range(13)
_MAX_DEPTH = 64
_MAX_ITEMS = 10_000_000


class ThriftError(ValueError):
    """The bytes are not valid Thrift compact encoding."""


class Reader:
    def __init__(self, data: bytes, position: int = 0) -> None:
        self.data = data
        self.position = position

    def byte(self) -> int:
        if self.position >= len(self.data):
            raise ThriftError("unexpected end of data")
        value = self.data[self.position]
        self.position += 1
        return value

    def varint(self) -> int:
        result = shift = 0
        while True:
            byte = self.byte()
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7
            if shift > 70:
                raise ThriftError("varint too long")

    def zigzag(self) -> int:
        value = self.varint()
        return (value >> 1) ^ -(value & 1)

    def binary(self) -> bytes:
        length = self.varint()
        end = self.position + length
        if end > len(self.data):
            raise ThriftError("binary runs past the end of data")
        value = self.data[self.position : end]
        self.position = end
        return value

    def value(self, kind: int, depth: int) -> Any:
        if kind == _TRUE:
            return True
        if kind == _FALSE:
            return False
        if kind == _BYTE:
            return self.byte()
        if kind in (_I16, _I32, _I64):
            return self.zigzag()
        if kind == _DOUBLE:
            end = self.position + 8
            if end > len(self.data):
                raise ThriftError("double runs past the end of data")
            (number,) = struct.unpack("<d", self.data[self.position : end])
            self.position = end
            return number
        if kind == _BINARY:
            return self.binary()
        if kind in (_LIST, _SET):
            header = self.byte()
            size, element = header >> 4, header & 0x0F
            if size == 15:
                size = self.varint()
            if size > _MAX_ITEMS:
                raise ThriftError("list too long")
            if element in (_TRUE, _FALSE):  # booleans in a list are one byte each
                return [self.byte() == 1 for _ in range(size)]
            return [self.value(element, depth + 1) for _ in range(size)]
        if kind == _MAP:
            size = self.varint()
            if not size:
                return {}
            if size > _MAX_ITEMS:
                raise ThriftError("map too large")
            types = self.byte()
            key_kind, value_kind = types >> 4, types & 0x0F
            return {self.value(key_kind, depth + 1): self.value(value_kind, depth + 1) for _ in range(size)}
        if kind == _STRUCT:
            return self.struct(depth + 1)
        raise ThriftError(f"unknown type {kind}")

    def struct(self, depth: int = 0) -> dict[int, Any]:
        if depth > _MAX_DEPTH:
            raise ThriftError("structs nested too deep")
        fields: dict[int, Any] = {}
        last = 0
        while True:
            header = self.byte()
            if header == _STOP:
                return fields
            delta, kind = header >> 4, header & 0x0F
            field_id = last + delta if delta else self.zigzag()
            fields[field_id] = self.value(kind, depth)
            last = field_id


def read_struct(data: bytes, position: int = 0) -> tuple[dict[int, Any], int]:
    """The struct at *position* and the position after it."""
    reader = Reader(data, position)
    return reader.struct(), reader.position
