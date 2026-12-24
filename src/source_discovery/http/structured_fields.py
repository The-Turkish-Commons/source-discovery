"""Parser for RFC 9651 Structured Field Values (dictionaries, lists and items).

Only parsing is implemented; it is used for the IETF AI preferences vocabulary
(``Content-Usage: train-ai=n``) and similar headers. On any syntax error the
parsers raise :class:`StructuredFieldError`; callers are expected to treat the
whole field as absent, as RFC 9651 requires.
"""

from __future__ import annotations

import base64
import string
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

__all__ = [
    "InnerList",
    "Item",
    "StructuredFieldError",
    "Token",
    "parse_dictionary",
    "parse_item",
    "parse_list",
]


class StructuredFieldError(ValueError):
    """Raised when a structured field cannot be parsed."""


class Token(str):
    """An sf-token (as opposed to an sf-string)."""

    def __repr__(self) -> str:
        return f"Token({str(self)!r})"


@dataclass
class Item:
    value: Any
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class InnerList:
    items: list[Item]
    params: dict[str, Any] = field(default_factory=dict)


_LCALPHA = set(string.ascii_lowercase)
_DIGIT = set(string.digits)
_KEY_START = _LCALPHA | {"*"}
_KEY_CHARS = _LCALPHA | _DIGIT | set("_-.*")
_TCHAR = set("!#$%&'*+-.^_`|~") | set(string.ascii_letters) | _DIGIT
_TOKEN_CHARS = _TCHAR | set(":/")
_BASE64 = set(string.ascii_letters + string.digits + "+/=")


class _Parser:
    def __init__(self, text: str) -> None:
        try:
            text.encode("ascii")
        except UnicodeEncodeError as exc:
            raise StructuredFieldError("structured fields must be ASCII") from exc
        self.text = text
        self.pos = 0

    # -- helpers ------------------------------------------------------------
    def peek(self) -> str:
        return self.text[self.pos] if self.pos < len(self.text) else ""

    def eof(self) -> bool:
        return self.pos >= len(self.text)

    def skip_sp(self) -> None:
        while self.peek() == " ":
            self.pos += 1

    def skip_ows(self) -> None:
        while self.peek() in (" ", "\t") and self.peek():
            self.pos += 1

    def expect_end(self) -> None:
        self.skip_sp()
        if not self.eof():
            raise StructuredFieldError(f"unexpected character {self.peek()!r} at {self.pos}")

    # -- grammar ------------------------------------------------------------
    def parse_key(self) -> str:
        char = self.peek()
        if char not in _KEY_START or not char:
            raise StructuredFieldError(f"invalid key start {char!r} at {self.pos}")
        start = self.pos
        while self.peek() and self.peek() in _KEY_CHARS:
            self.pos += 1
        return self.text[start : self.pos]

    def parse_parameters(self) -> dict[str, Any]:
        params: dict[str, Any] = {}
        while self.peek() == ";":
            self.pos += 1
            self.skip_sp()
            key = self.parse_key()
            value: Any = True
            if self.peek() == "=":
                self.pos += 1
                value = self.parse_bare_item()
            params[key] = value
        return params

    def parse_item(self) -> Item:
        value = self.parse_bare_item()
        return Item(value, self.parse_parameters())

    def parse_item_or_inner_list(self) -> Item | InnerList:
        if self.peek() == "(":
            return self.parse_inner_list()
        return self.parse_item()

    def parse_inner_list(self) -> InnerList:
        self.pos += 1  # "("
        items: list[Item] = []
        while not self.eof():
            self.skip_sp()
            if self.peek() == ")":
                self.pos += 1
                return InnerList(items, self.parse_parameters())
            items.append(self.parse_item())
            if self.peek() not in (" ", ")"):
                raise StructuredFieldError(f"invalid inner list at {self.pos}")
        raise StructuredFieldError("unterminated inner list")

    def parse_bare_item(self) -> Any:
        char = self.peek()
        if not char:
            raise StructuredFieldError("unexpected end of input")
        if char == "-" or char in _DIGIT:
            return self.parse_number()
        if char == '"':
            return self.parse_string()
        if char == "*" or char in string.ascii_letters:
            return self.parse_token()
        if char == ":":
            return self.parse_binary()
        if char == "?":
            return self.parse_boolean()
        if char == "@":
            self.pos += 1
            number = self.parse_number()
            if not isinstance(number, int):
                raise StructuredFieldError("dates must be integers")
            return number
        if char == "%":
            return self.parse_display_string()
        raise StructuredFieldError(f"unrecognised item at {self.pos}")

    def parse_number(self) -> int | Decimal:
        start = self.pos
        sign = 1
        if self.peek() == "-":
            sign = -1
            self.pos += 1
        if not self.peek() or self.peek() not in _DIGIT:
            raise StructuredFieldError(f"invalid number at {start}")
        digits_start = self.pos
        is_decimal = False
        while self.peek() and (self.peek() in _DIGIT or (self.peek() == "." and not is_decimal)):
            if self.peek() == ".":
                if self.pos - digits_start > 12:
                    raise StructuredFieldError("decimal integer part too long")
                is_decimal = True
            self.pos += 1
            if not is_decimal and self.pos - digits_start > 15:
                raise StructuredFieldError("integer too long")
        number = self.text[digits_start : self.pos]
        if is_decimal:
            if number.endswith("."):
                raise StructuredFieldError("decimal ends with '.'")
            if len(number.split(".")[1]) > 3:
                raise StructuredFieldError("decimal fraction too long")
            return sign * Decimal(number)
        return sign * int(number)

    def parse_string(self) -> str:
        self.pos += 1
        chars: list[str] = []
        while not self.eof():
            char = self.peek()
            self.pos += 1
            if char == "\\":
                nxt = self.peek()
                if nxt not in ('"', "\\"):
                    raise StructuredFieldError("invalid escape in string")
                chars.append(nxt)
                self.pos += 1
            elif char == '"':
                return "".join(chars)
            elif not (0x20 <= ord(char) <= 0x7E):
                raise StructuredFieldError("invalid character in string")
            else:
                chars.append(char)
        raise StructuredFieldError("unterminated string")

    def parse_token(self) -> Token:
        start = self.pos
        self.pos += 1
        while self.peek() and self.peek() in _TOKEN_CHARS:
            self.pos += 1
        return Token(self.text[start : self.pos])

    def parse_binary(self) -> bytes:
        self.pos += 1
        start = self.pos
        while self.peek() and self.peek() != ":":
            if self.peek() not in _BASE64:
                raise StructuredFieldError("invalid base64 character")
            self.pos += 1
        if self.peek() != ":":
            raise StructuredFieldError("unterminated byte sequence")
        data = self.text[start : self.pos]
        self.pos += 1
        try:
            return base64.b64decode(data + "=" * (-len(data) % 4), validate=True)
        except ValueError as exc:
            raise StructuredFieldError("invalid base64") from exc

    def parse_boolean(self) -> bool:
        self.pos += 1
        char = self.peek()
        if char not in ("0", "1") or not char:
            raise StructuredFieldError("invalid boolean")
        self.pos += 1
        return char == "1"

    def parse_display_string(self) -> str:
        self.pos += 1
        if self.peek() != '"':
            raise StructuredFieldError("invalid display string")
        self.pos += 1
        raw = bytearray()
        while not self.eof():
            char = self.peek()
            self.pos += 1
            if char == "%":
                hex_digits = self.text[self.pos : self.pos + 2]
                if len(hex_digits) != 2 or any(c not in "0123456789abcdef" for c in hex_digits):
                    raise StructuredFieldError("invalid percent escape in display string")
                raw.append(int(hex_digits, 16))
                self.pos += 2
            elif char == '"':
                try:
                    return raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise StructuredFieldError("invalid UTF-8 in display string") from exc
            elif not (0x20 <= ord(char) <= 0x7E):
                raise StructuredFieldError("invalid character in display string")
            else:
                raw.append(ord(char))
        raise StructuredFieldError("unterminated display string")


def parse_dictionary(text: str) -> dict[str, Item | InnerList]:
    """Parse an sf-dictionary. Later duplicate keys overwrite earlier ones."""
    parser = _Parser(text)
    parser.skip_sp()
    result: dict[str, Item | InnerList] = {}
    while not parser.eof():
        key = parser.parse_key()
        member: Item | InnerList
        if parser.peek() == "=":
            parser.pos += 1
            member = parser.parse_item_or_inner_list()
        else:
            member = Item(True, parser.parse_parameters())
        result[key] = member
        parser.skip_ows()
        if parser.eof():
            return result
        if parser.peek() != ",":
            raise StructuredFieldError(f"expected ',' at {parser.pos}")
        parser.pos += 1
        parser.skip_ows()
        if parser.eof():
            raise StructuredFieldError("trailing comma")
    return result


def parse_list(text: str) -> list[Item | InnerList]:
    parser = _Parser(text)
    parser.skip_sp()
    result: list[Item | InnerList] = []
    while not parser.eof():
        result.append(parser.parse_item_or_inner_list())
        parser.skip_ows()
        if parser.eof():
            return result
        if parser.peek() != ",":
            raise StructuredFieldError(f"expected ',' at {parser.pos}")
        parser.pos += 1
        parser.skip_ows()
        if parser.eof():
            raise StructuredFieldError("trailing comma")
    return result


def parse_item(text: str) -> Item:
    parser = _Parser(text)
    parser.skip_sp()
    item = parser.parse_item()
    parser.expect_end()
    return item
