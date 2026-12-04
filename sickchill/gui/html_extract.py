"""Gettext extractor for the converted HTML templates.

``out()`` keeps ``_('...')`` inside a Python string, so Babel's Python
extractor does not see those messages. This reads the calls directly.
"""

from __future__ import annotations

import re

_CALL = re.compile(
    r"""(?P<name>_|gettext|ngettext|pgettext|npgettext)\(\s*(?P<quote>'''|\"\"\"|'|\")(?P<text>(?:\\.|(?!(?P=quote)).)*)(?P=quote)""",
    re.DOTALL,
)


def extract_html(fileobj, keywords, comment_tags, options):
    """Yield ``(lineno, function, messages, comments)`` for Babel."""
    del comment_tags
    raw = fileobj.read()
    if isinstance(raw, bytes):
        raw = raw.decode((options or {}).get("encoding", "utf-8"))
    wanted = set(keywords or ()) or {"_", "gettext", "ngettext", "pgettext", "npgettext"}
    for match in _CALL.finditer(raw):
        name = match.group("name")
        if name not in wanted:
            continue
        text = match.group("text").replace(r"\'", "'").replace(r"\"", '"').replace(r"\n", "\n")
        lineno = raw.count("\n", 0, match.start()) + 1
        yield lineno, name, [text], []
