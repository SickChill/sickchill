"""Gettext extractor for the converted HTML templates.

``out()`` keeps ``_('...')`` inside a Python string, so Babel's Python
extractor does not see those messages. This reads the calls directly.
"""

from __future__ import annotations

import json
import re

_CALL = re.compile(
    r"""(?P<name>_|gettext|ngettext|pgettext|npgettext)\(\s*(?P<quote>'''|\"\"\"|'|\")(?P<text>(?:\\.|(?!(?P=quote)).)*)(?P=quote)""",
    re.DOTALL,
)
_STRING = re.compile(
    r"""(?P<quote>'''|\"\"\"|'|\")(?P<text>(?:\\.|(?!(?P=quote)).)*)(?P=quote)""",
    re.DOTALL,
)
_WANTED = {"_", "gettext", "ngettext", "pgettext", "npgettext"}


def _message(match) -> str:
    return match.group("text").replace(r"\'", "'").replace(r"\"", '"').replace(r"\n", "\n")


def _joined_message(text: str, match) -> str:
    """Join adjacent string literals. Python concatenates them at runtime."""
    parts = [_message(match)]
    position = match.end()
    length = len(text)
    while position < length:
        while position < length and text[position].isspace():
            position += 1
        nxt = _STRING.match(text, position)
        if nxt is None:
            break
        parts.append(_message(nxt))
        position = nxt.end()
    return "".join(parts)


def _out_expressions(raw: str):
    """Decode each ``out()`` expression argument. The file stores it as JSON."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\bout\(", raw):
        index = match.end()
        while index < len(raw) and raw[index].isspace():
            index += 1
        if index >= len(raw) or raw[index] not in "\"'":
            continue
        try:
            _page, end = decoder.raw_decode(raw, index)
        except json.JSONDecodeError:
            continue
        index = end
        while index < len(raw) and raw[index].isspace():
            index += 1
        if index >= len(raw) or raw[index] != ",":
            continue
        index += 1
        while index < len(raw) and raw[index].isspace():
            index += 1
        if index >= len(raw) or raw[index] not in "\"'":
            continue
        try:
            expression, end = decoder.raw_decode(raw, index)
        except json.JSONDecodeError:
            continue
        if isinstance(expression, str):
            yield index, end, expression


def _calls(text: str, wanted: set[str]):
    for match in _CALL.finditer(text):
        name = match.group("name")
        if name in wanted:
            yield match.start(), name, _joined_message(text, match)


def extract_html(fileobj, keywords, comment_tags, options):
    """Yield ``(lineno, function, messages, comments)`` for Babel."""
    del comment_tags
    raw = fileobj.read()
    if isinstance(raw, bytes):
        raw = raw.decode((options or {}).get("encoding", "utf-8"))
    wanted = set(keywords or ()) or set(_WANTED)
    covered = []
    for start, end, expression in _out_expressions(raw):
        covered.append((start, end))
        lineno = raw.count("\n", 0, start) + 1
        for _offset, name, message in _calls(expression, wanted):
            yield lineno, name, [message], []
    for match in _CALL.finditer(raw):
        if any(start <= match.start() < end for start, end in covered):
            continue
        name = match.group("name")
        if name not in wanted:
            continue
        lineno = raw.count("\n", 0, match.start()) + 1
        yield lineno, name, [_joined_message(raw, match)], []
