"""A small TOML subset reader for Python versions without ``tomllib``.

Supported: comments, ``[table]`` / ``[a."b"]`` headers, ``[[array.of.tables]]``
headers (enough to read ``herdr-plugin.toml``), ``key = value`` with
bare or quoted keys, basic and literal strings, integers, floats, booleans, and
(possibly multi-line) arrays of those scalars. That covers this plugin's
config file. Anything else raises ``TomlError`` with a line number instead of
being guessed at.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

__all__ = ["TomlError", "loads"]


class TomlError(ValueError):
    pass


_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_INT = re.compile(r"[+-]?(0|[1-9](_?[0-9])*)")
_FLOAT = re.compile(r"[+-]?(0|[1-9](_?[0-9])*)(\.[0-9](_?[0-9])*)?([eE][+-]?[0-9]+)?")
_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}


class _Cursor:
    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.line = 1

    def error(self, msg: str) -> TomlError:
        return TomlError(f"line {self.line}: {msg}")

    def peek(self) -> str:
        return self.text[self.pos] if self.pos < len(self.text) else ""

    def advance(self, n: int = 1) -> None:
        for _ in range(n):
            if self.pos < len(self.text) and self.text[self.pos] == "\n":
                self.line += 1
            self.pos += 1

    def skip_inline_ws(self) -> None:
        while self.peek() in (" ", "\t"):
            self.advance()

    def skip_comment(self) -> None:
        if self.peek() == "#":
            while self.peek() not in ("", "\n"):
                self.advance()

    def skip_ws_comments_newlines(self) -> None:
        while True:
            c = self.peek()
            if c in (" ", "\t", "\r", "\n"):
                self.advance()
            elif c == "#":
                self.skip_comment()
            else:
                return

    def expect_line_end(self) -> None:
        self.skip_inline_ws()
        self.skip_comment()
        if self.peek() == "\r":
            self.advance()
        if self.peek() not in ("", "\n"):
            raise self.error(f"unexpected text {self.text[self.pos:self.pos + 20]!r}")
        if self.peek() == "\n":
            self.advance()


def _parse_basic_string(cur: _Cursor) -> str:
    cur.advance()  # opening quote
    out: List[str] = []
    while True:
        c = cur.peek()
        if c == "":
            raise cur.error("unterminated string")
        if c == "\n":
            raise cur.error("newline in string")
        if c == '"':
            cur.advance()
            return "".join(out)
        if c == "\\":
            cur.advance()
            e = cur.peek()
            if e in _ESCAPES:
                out.append(_ESCAPES[e])
                cur.advance()
            elif e in ("u", "U"):
                width = 4 if e == "u" else 8
                digits = cur.text[cur.pos + 1:cur.pos + 1 + width]
                if len(digits) != width or not all(ch in "0123456789abcdefABCDEF" for ch in digits):
                    raise cur.error("bad unicode escape")
                out.append(chr(int(digits, 16)))
                cur.advance(width + 1)
            else:
                raise cur.error(f"unsupported escape \\{e}")
            continue
        out.append(c)
        cur.advance()


def _parse_literal_string(cur: _Cursor) -> str:
    cur.advance()
    start = cur.pos
    while cur.peek() not in ("'", "", "\n"):
        cur.advance()
    if cur.peek() != "'":
        raise cur.error("unterminated literal string")
    value = cur.text[start:cur.pos]
    cur.advance()
    return value


def _parse_key_part(cur: _Cursor) -> str:
    c = cur.peek()
    if c == '"':
        return _parse_basic_string(cur)
    if c == "'":
        return _parse_literal_string(cur)
    m = _BARE_KEY.match(cur.text, cur.pos)
    if not m:
        raise cur.error("expected a key")
    cur.advance(m.end() - m.start())
    return m.group(0)


def _parse_dotted_key(cur: _Cursor) -> List[str]:
    parts = [_parse_key_part(cur)]
    cur.skip_inline_ws()
    while cur.peek() == ".":
        cur.advance()
        cur.skip_inline_ws()
        parts.append(_parse_key_part(cur))
        cur.skip_inline_ws()
    return parts


def _parse_value(cur: _Cursor) -> Any:
    c = cur.peek()
    if c == '"':
        if cur.text.startswith('"""', cur.pos):
            raise cur.error("multi-line strings are not supported")
        return _parse_basic_string(cur)
    if c == "'":
        if cur.text.startswith("'''", cur.pos):
            raise cur.error("multi-line strings are not supported")
        return _parse_literal_string(cur)
    if c == "[":
        return _parse_array(cur)
    if c == "{":
        raise cur.error("inline tables are not supported; use a [table]")
    for word, val in (("true", True), ("false", False)):
        if cur.text.startswith(word, cur.pos):
            cur.advance(len(word))
            return val
    m = _FLOAT.match(cur.text, cur.pos)
    if m and m.group(0):
        token = m.group(0)
        cur.advance(len(token))
        clean = token.replace("_", "")
        if _INT.fullmatch(token):
            return int(clean)
        return float(clean)
    raise cur.error(f"unsupported value {cur.text[cur.pos:cur.pos + 20]!r}")


def _parse_array(cur: _Cursor) -> List[Any]:
    cur.advance()  # [
    items: List[Any] = []
    while True:
        cur.skip_ws_comments_newlines()
        if cur.peek() == "]":
            cur.advance()
            return items
        if cur.peek() == "":
            raise cur.error("unterminated array")
        value = _parse_value(cur)
        if isinstance(value, list):
            raise cur.error("nested arrays are not supported")
        items.append(value)
        cur.skip_ws_comments_newlines()
        if cur.peek() == ",":
            cur.advance()
        elif cur.peek() != "]":
            raise cur.error("expected ',' or ']' in array")


def _table_at(root: Dict[str, Any], path: List[str], cur: _Cursor) -> Dict[str, Any]:
    node = root
    for part in path:
        child = node.setdefault(part, {})
        if not isinstance(child, dict):
            raise cur.error(f"key {part!r} is not a table")
        node = child
    return node


def loads(text: str) -> Dict[str, Any]:
    root: Dict[str, Any] = {}
    current = root
    seen_tables: List[Tuple[str, ...]] = []
    cur = _Cursor(text)
    while True:
        cur.skip_ws_comments_newlines()
        c = cur.peek()
        if c == "":
            return root
        if c == "[" and cur.text.startswith("[[", cur.pos):
            cur.advance(2)
            cur.skip_inline_ws()
            path = _parse_dotted_key(cur)
            if not cur.text.startswith("]]", cur.pos):
                raise cur.error("expected ']]'")
            cur.advance(2)
            parent = _table_at(root, path[:-1], cur)
            items = parent.setdefault(path[-1], [])
            if not isinstance(items, list):
                raise cur.error(f"key {path[-1]!r} is not an array of tables")
            current = {}
            items.append(current)
            cur.expect_line_end()
            continue
        if c == "[":
            cur.advance()
            cur.skip_inline_ws()
            path = _parse_dotted_key(cur)
            if cur.peek() != "]":
                raise cur.error("expected ']'")
            cur.advance()
            key = tuple(path)
            if key in seen_tables:
                raise cur.error(f"table [{'.'.join(path)}] defined twice")
            seen_tables.append(key)
            current = _table_at(root, path, cur)
            cur.expect_line_end()
            continue
        path = _parse_dotted_key(cur)
        if cur.peek() != "=":
            raise cur.error("expected '='")
        cur.advance()
        cur.skip_inline_ws()
        value = _parse_value(cur)
        target = _table_at(current, path[:-1], cur)
        if path[-1] in target:
            raise cur.error(f"duplicate key {'.'.join(path)!r}")
        target[path[-1]] = value
        cur.expect_line_end()
