"""Render the SickChill page templates with Jinja and auto-escaping.

The pages are ``.html`` files. ``${...}`` expressions from the old Mako sources
are Python, so the Jinja calls ``out`` / ``py`` / ``exec_py`` to eval them.
``{% extends %}`` and ``{% block %}`` replace ``<%inherit>`` and ``<%block>``.
Interpolations are escaped. ``| n`` and ``capture(...)`` stay raw because the
value is already HTML. A template literal that is HTML is ``Markup``, so only
that fragment is trusted: the other branch of the expression is still escaped.
``gettext`` text the template wrote with entities is decoded once. Every other
value, including a form path, is escaped as supplied. A code block keeps
``Markup`` only for HTML it built from those literals.
"""

from __future__ import annotations

import ast
import base64
import builtins
import contextvars
import html
import json
import os
import re
import textwrap
from collections.abc import Callable
from types import CodeType

import markupsafe
from jinja2 import BaseLoader, Environment, Template
from markupsafe import Markup

from sickchill import settings
from sickchill.helper.filters import checked, disabled, hidden, hide, selected

_frames: contextvars.ContextVar[list[dict]] = contextvars.ContextVar("sickchill_page_frames")
_render_kwargs: contextvars.ContextVar[dict] = contextvars.ContextVar("sickchill_page_kwargs")

_COMPILED: dict[str, CompiledPage] = {}
_ENV: Environment | None = None
_FRAGMENTS: dict[str, Template] = {}
_REWRITES: dict[str, str] = {}
# Home renders the same blocks once per show. Compile each block once.
_EVAL_CODE: dict[tuple[bool, str], CodeType] = {}
_EXEC_CODE: dict[str, CodeType] = {}


class CompileError(Exception):
    """A Mako template could not be compiled."""


class Undefined:
    """Mako ``UNDEFINED`` sentinel. ``header is UNDEFINED`` stays false for real values."""

    def __bool__(self) -> bool:
        return False

    def __str__(self) -> str:
        return ""

    def __repr__(self) -> str:
        return "UNDEFINED"


UNDEFINED = Undefined()


class MakoLoop:
    """Mako ``loop.index`` is 0-based. Jinja's ``loop.index`` is 1-based."""

    def __init__(self, loop) -> None:
        self._loop = loop

    @property
    def index(self) -> int:
        return self._loop.index0

    @property
    def index0(self) -> int:
        return self._loop.index0

    def __getattr__(self, name: str):
        return getattr(self._loop, name)


class CompiledPage:
    def __init__(self, name: str) -> None:
        self.name = name
        self.inherit: str | None = None
        self.module_code = ""
        self.jinja_source = ""
        self.exprs: list[tuple[str, tuple[str, ...], bool]] = []
        self.codes: list[str] = []
        self.def_specs: list[dict] = []
        self.def_functions: dict[str, Callable] = {}
        self.fragments: dict[str, str] = {}
        self.module_ns: dict | None = None
        self.ready = False
        self.template = None


def views_dir() -> str:
    gui = getattr(settings, "GUI_NAME", None) or "slick"
    prog = getattr(settings, "PROG_DIR", None)
    if not prog:
        prog = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(prog, "gui", gui, "views")


_HEADER_RE = re.compile(r"\A\{#%%\n([A-Za-z0-9+/=]+)\n%%#\}\n")


def _template_html_name(name: str) -> str:
    if name.endswith(".mako"):
        return name[:-5] + ".html"
    return name


def _jinja_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _canonical_template_name(name: str) -> str:
    name = name.lstrip("/")
    html_name = _template_html_name(name)
    if os.path.isfile(os.path.join(views_dir(), html_name)):
        return html_name
    return name


def resolve_template(current: str, target: str) -> str:
    target = target.strip().strip("\"'")
    if target.startswith("/"):
        return target.lstrip("/")
    base = os.path.dirname(current)
    return os.path.normpath(os.path.join(base, target)).replace("\\", "/").lstrip("./")


def _fallback_gettext(message: str) -> str:
    fn = getattr(builtins, "_", None)
    if callable(fn) and fn is not _fallback_gettext:
        return fn(message)
    return message


def capture(fn, *args, **kwargs):
    """Mako ``capture(def, ...)`` returns the def's HTML."""
    return fn(*args, **kwargs)


def _known_filters(text: str) -> tuple[str, ...] | None:
    names = [part.strip() for part in text.split(",")]
    allowed = {"h", "u", "url", "trim", "n", "hide", "striptags"}
    if names and all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) and name in allowed for name in names):
        return tuple(names)
    return None


def _split_filters(expr: str) -> tuple[str, tuple[str, ...]]:
    """Split a Mako interpolation into the Python expression and trailing filters."""
    depth = 0
    quote = None
    triple = False
    pipes: list[int] = []
    i = 0
    while i < len(expr):
        if quote:
            if expr.startswith(quote, i):
                i += len(quote)
                quote = None
                continue
            if expr[i] == "\\" and not triple:
                i += 2
                continue
            i += 1
            continue
        if expr.startswith('"""', i) or expr.startswith("'''", i):
            quote = expr[i : i + 3]
            triple = True
            i += 3
            continue
        ch = expr[i]
        if ch in {"'", '"'}:
            quote = ch
            triple = False
            i += 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "|" and depth == 0:
            pipes.append(i)
        i += 1
    for pipe in reversed(pipes):
        filters = _known_filters(expr[pipe + 1 :])
        if filters:
            return expr[:pipe].strip(), filters
    return expr.strip(), ()


# ``<br>`` and ``<span title="`` are fragments. ``Rating > Votes`` is prose.
_HTML_FRAGMENT = re.compile(r"</?[A-Za-z!]")
_PROSE_GT = re.compile(r">\s*[A-Za-z]")
_HTML_ENTITY = re.compile(r"&(?:[A-Za-z][A-Za-z0-9]+|#[0-9]+|#x[0-9A-Fa-f]+);")
_GETTEXT_NAMES = {"_", "gettext", "ngettext", "pgettext", "npgettext"}
_MARKUP_NAME = "__sc_Markup"
_UNESCAPE_NAME = "__sc_unescape"


def _is_html_fragment(value: str) -> bool:
    """True when a template literal is HTML rather than text that mentions ``>``."""
    if _HTML_FRAGMENT.search(value):
        return True
    return ">" in value and _PROSE_GT.search(value) is None


def _expression_is_raw(expr: str, filters: tuple[str, ...]) -> bool:
    """True when the value is already HTML and must not be escaped again.

    A tag literal does not qualify. ``_rewrite_authored_html`` marks that
    literal ``Markup`` and leaves the selected value escaped.
    """
    return "n" in filters or "capture(" in expr


def script_json(value) -> Markup:
    """JSON for a ``<script>`` block. Quotes stay, and HTML delimiters are escaped."""
    text = json.dumps(value, ensure_ascii=True)
    text = text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    return Markup(text)


def _bind_html_helpers(namespace: dict) -> dict:
    namespace[_MARKUP_NAME] = Markup
    namespace[_UNESCAPE_NAME] = html.unescape
    namespace["html"] = html
    namespace["script_json"] = script_json
    return namespace


def _is_authored_text(node: ast.AST) -> bool:
    """True when ``node`` is built only from literals the template wrote."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        return _is_authored_text(node.left) and _is_authored_text(node.right)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_authored_text(elt) for elt in node.elts)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub, ast.Not)):
        return _is_authored_text(node.operand)
    if isinstance(node, ast.JoinedStr):
        return all(isinstance(part, ast.Constant) or (isinstance(part, ast.FormattedValue) and _is_authored_text(part.value)) for part in node.values)
    return False


def _string_constants(node: ast.AST):
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            yield child.value


def _is_gettext(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in _GETTEXT_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr in _GETTEXT_NAMES
    return False


def _authored_gettext(node: ast.Call) -> bool:
    """True when every translated string is a template literal.

    The count passed to ``ngettext`` is not a string and may be data.
    """
    if not node.args:
        return False
    saw_string = False
    for arg in node.args:
        constants = list(_string_constants(arg))
        if not constants:
            continue
        saw_string = True
        if not _is_authored_text(arg):
            return False
    return saw_string


class _AuthoredHtmlRewriter(ast.NodeTransformer):
    """Trust HTML literals, not the whole expression or an assigned string."""

    def __init__(self) -> None:
        self.changed = False

    def _name(self, name: str) -> ast.Name:
        return ast.Name(id=name, ctx=ast.Load())

    def _call(self, func: ast.AST, args: list[ast.AST]) -> ast.Call:
        return ast.Call(func=func, args=args, keywords=[])

    def _markup_of(self, node: ast.AST) -> ast.Call:
        return self._call(self._name(_MARKUP_NAME), [node])

    def _escape_call(self, node: ast.AST) -> ast.Call:
        escape = ast.Attribute(value=self._name(_MARKUP_NAME), attr="escape", ctx=ast.Load())
        return self._call(escape, [node])

    def _produces_markup(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == _MARKUP_NAME:
                return True
            if isinstance(func, ast.Attribute) and func.attr == "escape" and isinstance(func.value, ast.Name) and func.value.id == _MARKUP_NAME:
                return True
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self._produces_markup(node.left) or self._produces_markup(node.right)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            return self._produces_markup(node.left)
        return False

    def visit_Constant(self, node: ast.Constant):
        if not isinstance(node.value, str):
            return node
        if _is_html_fragment(node.value):
            self.changed = True
            return self._markup_of(node)
        # Entities in an ordinary operand stay literal. Decoding them makes
        # `path == '/media/TV &amp; Film'` false. Gettext labels are decoded
        # at the call, which is the presentation boundary.
        return node

    def visit_JoinedStr(self, node: ast.JoinedStr):
        has_fragment = any(isinstance(part, ast.Constant) and isinstance(part.value, str) and _is_html_fragment(part.value) for part in node.values)
        if not has_fragment:
            self.generic_visit(node)
            return node
        pieces: list[ast.AST] = []
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                pieces.append(self._markup_of(ast.Constant(value=part.value)))
                continue
            if isinstance(part, ast.FormattedValue):
                inner = self.visit(part.value)
                if part.conversion not in {None, -1}:
                    func = {114: "repr", 115: "str", 97: "ascii"}.get(part.conversion)
                    if func:
                        inner = self._call(self._name(func), [inner])
                if part.format_spec is not None:
                    inner = self._call(self._name("format"), [inner, self.visit(part.format_spec)])
                pieces.append(self._escape_call(inner))
                continue
            pieces.append(self._escape_call(self.visit(part)))
        self.changed = True
        joined = pieces[0]
        for piece in pieces[1:]:
            joined = ast.BinOp(left=joined, op=ast.Add(), right=piece)
        return joined

    def visit_Call(self, node: ast.Call):
        if _is_gettext(node.func) and not node.keywords and _authored_gettext(node):
            constants = list(_string_constants(node))
            if any(_is_html_fragment(value) for value in constants):
                self.changed = True
                return self._markup_of(node)
            if any(_HTML_ENTITY.search(value) for value in constants):
                self.changed = True
                return self._call(self._name(_UNESCAPE_NAME), [node])
        self.generic_visit(node)
        return node

    def visit_BinOp(self, node: ast.BinOp):
        self.generic_visit(node)
        if isinstance(node.op, ast.Add) and self._produces_markup(node.right) and not self._produces_markup(node.left):
            node.left = self._escape_call(node.left)
            self.changed = True
        return node


def _rewrite_authored_html(source: str) -> str:
    """Mark template HTML as ``Markup`` and decode entities in authored text.

    The result is cached. Page renders eval the same expressions many times.
    """
    cached = _REWRITES.get(source)
    if cached is not None:
        return cached
    tree = None
    for mode in ("eval", "exec"):
        try:
            tree = ast.parse(source, mode=mode)
        except SyntaxError:
            continue
        break
    if tree is None:
        _REWRITES[source] = source
        return source
    rewriter = _AuthoredHtmlRewriter()
    rewritten = rewriter.visit(tree)
    if not rewriter.changed:
        _REWRITES[source] = source
        return source
    ast.fix_missing_locations(rewritten)
    text = ast.unparse(rewritten)
    _REWRITES[source] = text
    return text


def _scan_until(source: str, i: int, token: str) -> tuple[str, int]:
    start = i
    quote = None
    triple = False
    depth = 0
    braces = token == "}"
    n = len(source)
    while i < n:
        if quote:
            if source.startswith(quote, i):
                i += len(quote)
                quote = None
                continue
            if source[i] == "\\" and not triple:
                i += 2
                continue
            i += 1
            continue
        ch = source[i]
        if braces and ch == "{":
            depth += 1
            i += 1
            continue
        if braces and ch == "}":
            if depth:
                depth -= 1
                i += 1
                continue
            return source[start:i], i + len(token)
        if source.startswith(token, i):
            return source[start:i], i + len(token)
        if ch == "#":
            nl = source.find("\n", i)
            i = n if nl < 0 else nl
            continue
        if source.startswith('"""', i) or source.startswith("'''", i):
            quote = source[i : i + 3]
            triple = True
            i += 3
            continue
        if ch in {"'", '"'}:
            quote = ch
            triple = False
            i += 1
            continue
        i += 1
    raise CompileError(f"Unterminated {token!r}")


def _read_open_tag(source: str, i: int) -> tuple[str, int, bool]:
    """Read from '<%' through the closing '>' of a named tag. Returns body, end, self_closing."""
    start = i + 2
    quote = None
    n = len(source)
    while i < n:
        ch = source[i]
        if quote:
            if ch == "\\" and quote in {"'", '"'}:
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            i += 1
            continue
        if ch == ">":
            body = source[start:i]
            self_closing = body.rstrip().endswith("/")
            if self_closing:
                body = body.rstrip()[:-1]
            return body.strip(), i + 1, self_closing
        i += 1
    raise CompileError("Unterminated tag")


def _parse_attrs(body: str) -> tuple[str, dict[str, str]]:
    match = re.match(r"([A-Za-z]+)\b(.*)$", body, re.DOTALL)
    if not match:
        raise CompileError(f"Bad tag {body!r}")
    rest = match.group(2)
    attrs: dict[str, str] = {}
    for found in re.finditer(r"""([A-Za-z_:][\w:.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""", rest):
        attrs[found.group(1)] = found.group(2) if found.group(2) is not None else found.group(3)
    return match.group(1), attrs


def _split_top_commas(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    quote = None
    start = 0
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in {"'", '"'}:
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_signature(signature: str) -> tuple[str, list[tuple[str, str | None]]]:
    match = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?:\((.*)\))?\s*$", signature, re.DOTALL)
    if not match:
        raise CompileError(f"Bad def signature {signature!r}")
    raw_args = match.group(2)
    args: list[tuple[str, str | None]] = []
    if raw_args and raw_args.strip():
        for part in _split_top_commas(raw_args):
            if "=" in part:
                name, default = part.split("=", 1)
                args.append((name.strip(), default.strip()))
            else:
                args.append((part.strip(), None))
    return match.group(1), args


def _control_keyword(line: str) -> tuple[str, str] | None:
    stripped = line.lstrip(" \t")
    if not stripped.startswith("%"):
        return None
    body = stripped[1:].strip()
    match = re.match(r"(if|elif|else|endif|for|endfor|try|except|endtry|while|endwhile)\b\s*(.*)$", body)
    if not match:
        return None
    arg = match.group(2).strip()
    if arg.endswith(":"):
        arg = arg[:-1].strip()
    return match.group(1), arg


def _parse(source: str, start: int = 0, stop: frozenset[str] | None = None) -> tuple[list, int]:
    nodes: list = []
    i = start
    n = len(source)
    stop = stop or frozenset()
    while i < n:
        if source.startswith("</%", i):
            match = re.match(r"</%\s*([A-Za-z]+)\s*>", source[i:])
            if match and match.group(1) in stop:
                return nodes, i + match.end()
        at_line = i == 0 or source[i - 1] == "\n"
        if at_line:
            line_end = source.find("\n", i)
            if line_end < 0:
                line_end = n
            line = source[i:line_end]
            stripped = line.lstrip(" \t")
            if stripped.startswith("##"):
                i = line_end + 1 if line_end < n else n
                continue
            control = _control_keyword(line)
            if control:
                nodes.append(("control", control[0], control[1]))
                i = line_end + 1 if line_end < n else n
                continue
        if source.startswith("<%", i):
            node, i = _parse_tag(source, i)
            nodes.append(node)
            continue
        if source.startswith("${", i):
            expr, i = _scan_until(source, i + 2, "}")
            nodes.append(("expr", expr.strip()))
            continue
        j = i + 1
        while j < n:
            if source.startswith("<%", j) or source.startswith("${", j) or source.startswith("</%", j):
                break
            if source[j - 1] == "\n":
                nxt = source[j : source.find("\n", j) if source.find("\n", j) >= 0 else n]
                if nxt.lstrip(" \t").startswith("%") or nxt.lstrip(" \t").startswith("##"):
                    break
            j += 1
        nodes.append(("text", source[i:j]))
        i = j
    if stop:
        raise CompileError(f"Unclosed {', '.join(sorted(stop))}")
    return nodes, i


def _parse_tag(source: str, i: int) -> tuple[tuple, int]:
    rest = source[i + 2 :]
    if rest.startswith("!"):
        body, end = _scan_until(source, i + 3, "%>")
        return ("module", body), end
    if rest[:1].isalpha():
        body, end, self_closing = _read_open_tag(source, i)
        kind, attrs = _parse_attrs(body)
        if kind == "inherit":
            return ("inherit", attrs.get("file", "")), end
        if kind == "page":
            return ("page", attrs.get("args", "")), end
        if kind == "include":
            return ("include", attrs.get("file", ""), attrs.get("args", "")), end
        if kind == "namespace":
            return ("namespace", attrs.get("file", ""), attrs.get("import", "")), end
        if kind in {"def", "block"}:
            if self_closing:
                inner: list = []
                close = end
            else:
                inner, close = _parse(source, end, stop=frozenset({kind}))
            signature = attrs.get("name", "")
            return (kind, signature, inner), close
        if kind in {"doc", "text"}:
            if self_closing:
                return ("text", ""), end
            text, close = _scan_until(source, end, f"</%{kind}>")
            if kind == "doc":
                return ("text", ""), close
            return ("text", text), close
        raise CompileError(f"Unknown tag {kind}")
    body, end = _scan_until(source, i + 2, "%>")
    return ("code", body), end


def _escape_text(text: str) -> str:
    parts: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith(("{{", "{%", "{#"), i):
            parts.append("{{ " + repr(text[i : i + 2]) + " }}")
            i += 2
        else:
            parts.append(text[i])
            i += 1
    return "".join(parts)


class _LoopContinue(Exception):
    """Raised in place of ``continue`` inside a Mako ``<% %>`` block."""


class _LoopBreak(Exception):
    """Raised in place of ``break`` inside a Mako ``<% %>`` block."""


def _for_targets(target: str) -> list[str]:
    """Split a Mako ``for`` target. ``(cur_name, cur_generator)`` is two names."""
    target = target.strip()
    if len(target) >= 2 and target[0] == "(" and target[-1] == ")":
        depth = 0
        wraps = True
        for index, char in enumerate(target):
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            if depth == 0 and index != len(target) - 1:
                wraps = False
                break
        if wraps:
            target = target[1:-1].strip()
    return _split_top_commas(target)


_PY_LOOPS = (ast.For, ast.AsyncFor, ast.While)
_NESTED_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _loop_controls(code: str) -> set[str]:
    """Return jumps that belong to the surrounding template loop.

    A ``break`` or ``continue`` inside a Python ``for`` or ``while``, or inside
    a nested function, stays in that block. Skip the parse when those words are
    absent. A word inside a string still reaches the tree and is not a jump.
    """
    if "continue" not in code and "break" not in code:
        return set()
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()
    found: set[str] = set()

    def walk(node: ast.AST, nested: bool, in_py_loop: bool) -> None:
        if isinstance(node, _NESTED_SCOPES):
            for child in ast.iter_child_nodes(node):
                walk(child, True, False)
            return
        if isinstance(node, _PY_LOOPS):
            for child in ast.iter_child_nodes(node):
                walk(child, nested, True)
            return
        if not nested and not in_py_loop:
            if isinstance(node, ast.Continue):
                found.add("continue")
            elif isinstance(node, ast.Break):
                found.add("break")
        for child in ast.iter_child_nodes(node):
            walk(child, nested, in_py_loop)

    walk(tree, False, False)
    return found


def _rewrite_loop_control(code: str) -> str:
    """Turn template-loop jumps into exceptions so ``exec`` can report them to Jinja."""
    if not _loop_controls(code):
        return code
    tree = ast.parse(code)

    class Rewrite(ast.NodeTransformer):
        def __init__(self) -> None:
            self.nested = 0
            self.py_loops = 0

        def visit_FunctionDef(self, node):
            return self._nested(node)

        visit_AsyncFunctionDef = visit_FunctionDef
        visit_Lambda = visit_FunctionDef
        visit_ClassDef = visit_FunctionDef

        def _nested(self, node):
            self.nested += 1
            self.generic_visit(node)
            self.nested -= 1
            return node

        def visit_For(self, node):
            return self._py_loop(node)

        visit_AsyncFor = visit_For
        visit_While = visit_For

        def _py_loop(self, node):
            self.py_loops += 1
            self.generic_visit(node)
            self.py_loops -= 1
            return node

        def _keep(self, node) -> bool:
            return bool(self.nested or self.py_loops)

        def visit_Continue(self, node):
            if self._keep(node):
                return node
            raised = ast.Raise(exc=ast.Name(id="_LoopContinue", ctx=ast.Load()), cause=None)
            return ast.copy_location(raised, node)

        def visit_Break(self, node):
            if self._keep(node):
                return node
            raised = ast.Raise(exc=ast.Name(id="_LoopBreak", ctx=ast.Load()), cause=None)
            return ast.copy_location(raised, node)

    rewritten = Rewrite().visit(tree)
    ast.fix_missing_locations(rewritten)
    return ast.unparse(rewritten)


def _loop_jump(code: str) -> str:
    """Pop the iteration frame on the jump, and again on the normal path.

    Jinja evaluates the ``if`` test before the body, so ``loop_control`` still
    sees the flag. ``pop_frame`` keeps assignments made before the jump.
    """
    controls = _loop_controls(code)
    parts = []
    if "continue" in controls:
        parts.append("{% if loop_control() == 'continue' %}{{ pop_frame() }}{% continue %}{% endif %}")
    if "break" in controls:
        parts.append("{% if loop_control() == 'break' %}{{ pop_frame() }}{% break %}{% endif %}")
    return "".join(parts)


def _emit(nodes: list, page: CompiledPage, name: str, loop_depth: int = 0) -> str:
    parts: list[str] = []
    depth = loop_depth
    html_name = _template_html_name(name)
    i = 0
    while i < len(nodes):
        node = nodes[i]
        kind = node[0]
        if kind == "text":
            parts.append(_escape_text(node[1]))
        elif kind == "expr":
            expr, filters = _split_filters(node[1])
            raw = _expression_is_raw(expr, filters)
            page.exprs.append((expr, filters, raw))
            parts.append(f"{{{{ out({_jinja_str(html_name)}, {_jinja_str(expr)}, {json.dumps(list(filters))}, {raw}) }}}}")
        elif kind == "code":
            code = textwrap.dedent(node[1])
            page.codes.append(code)
            parts.append(f"{{{{ exec_py({_jinja_str(html_name)}, {_jinja_str(code)}) }}}}")
            if depth:
                parts.append(_loop_jump(code))
        elif kind == "include":
            target = _template_html_name(resolve_template(page.name, node[1]))
            if node[2]:
                for assignment in _split_top_commas(node[2]):
                    key, value = assignment.split("=", 1)
                    expr = value.strip()
                    page.exprs.append((expr, (), False))
                    parts.append(f"{{{{ set_var({_jinja_str(key.strip())}, py({_jinja_str(html_name)}, {_jinja_str(expr)})) }}}}")
            parts.append(f"{{% include {_jinja_str(target)} %}}")
        elif kind == "namespace":
            target = _template_html_name(resolve_template(page.name, node[1]))
            imported = [part.strip() for part in node[2].split(",") if part.strip()]
            parts.append(f"{{{{ import_defs({_jinja_str(target)}, {json.dumps(imported)}) }}}}")
        elif kind == "block":
            block_name = node[1]
            parts.append(f"{{% block {block_name} %}}")
            parts.append(f"{{{{ ensure({_jinja_str(html_name)}) }}}}")
            parts.append(_emit(node[2], page, name, depth))
            parts.append("{% endblock %}")
        elif kind == "control":
            keyword, arg = node[1], node[2]
            if keyword == "try":
                try_nodes, except_spec, except_nodes, i = _split_try(nodes, i)
                try_src = _embed_jinja(_emit(try_nodes, page, name))
                except_src = _embed_jinja(_emit(except_nodes, page, name))
                spec = except_spec or "Exception"
                parts.append(f"{{{{ try_render({_jinja_str(try_src)}, {_jinja_str(except_src)}, {_jinja_str(spec)}) }}}}")
                continue
            if keyword == "if":
                page.exprs.append((arg, (), False))
                parts.append(f"{{% if py({_jinja_str(html_name)}, {_jinja_str(arg)}) %}}")
            elif keyword == "elif":
                page.exprs.append((arg, (), False))
                parts.append(f"{{% elif py({_jinja_str(html_name)}, {_jinja_str(arg)}) %}}")
            elif keyword == "else":
                parts.append("{% else %}")
            elif keyword == "endif":
                parts.append("{% endif %}")
            elif keyword == "for":
                match = re.match(r"(.+?)\s+in\s+(.+)$", arg, re.DOTALL)
                if not match:
                    raise CompileError(f"Bad for loop in {name}: {arg!r}")
                targets = _for_targets(match.group(1))
                if not targets or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", target) for target in targets):
                    raise CompileError(f"Bad for target in {name}: {match.group(1)!r}")
                iterable = match.group(2).strip()
                page.exprs.append((iterable, (), False))
                target_src = ", ".join(targets)
                bind = ", ".join(f"{target}={target}" for target in targets)
                parts.append(f"{{% for {target_src} in py({_jinja_str(html_name)}, {_jinja_str(iterable)}) %}}")
                parts.append(f"{{{{ push_frame() }}}}{{{{ loop_bind(loop, {bind}) }}}}")
                depth += 1
            elif keyword == "endfor":
                depth = max(0, depth - 1)
                parts.append("{{ pop_frame() }}{% endfor %}")
            elif keyword in {"while", "endwhile"}:
                raise CompileError(f"Unsupported % while in {name}")
            else:
                raise CompileError(f"Unexpected %{keyword} in {name}")
        elif kind in {"module", "inherit", "page", "def"}:
            pass
        else:
            raise CompileError(f"Unexpected node {kind} in {name}")
        i += 1
    return "".join(parts)


def _split_try(nodes: list, start: int) -> tuple[list, str, list, int]:
    depth = 1
    i = start + 1
    try_nodes: list = []
    except_nodes: list = []
    except_spec = "Exception"
    phase = "try"
    while i < len(nodes):
        node = nodes[i]
        if node[0] == "control":
            keyword = node[1]
            if keyword == "try":
                depth += 1
            elif keyword == "endtry":
                depth -= 1
                if depth == 0:
                    return try_nodes, except_spec, except_nodes, i + 1
            elif keyword == "except" and depth == 1 and phase == "try":
                phase = "except"
                except_spec = node[2] or "Exception"
                i += 1
                continue
        if phase == "try":
            try_nodes.append(node)
        else:
            except_nodes.append(node)
        i += 1
    raise CompileError("Unclosed % try")


def _compile_defs(nodes: list, page: CompiledPage) -> None:
    for node in nodes:
        if node[0] == "def":
            signature, args = _parse_signature(node[1])
            fragment = _emit(node[2], page, page.name)
            page.def_specs.append({"name": signature, "args": [[arg_name, default] for arg_name, default in args], "fragment": fragment})
            page.def_functions[signature] = _make_def(_template_html_name(page.name), args, fragment)
        elif node[0] == "block":
            _compile_defs(node[2], page)


def _make_def(template_name: str, args: list[tuple[str, str | None]], fragment: str) -> Callable:
    def call(*call_args, **call_kwargs):
        page = compile_template(template_name)
        ensure_module(page)
        bound: dict = {}
        if len(call_args) > len(args):
            raise TypeError(f"{template_name} def expected at most {len(args)} arguments")
        for index, value in enumerate(call_args):
            bound[args[index][0]] = value
        for name, default in args:
            if name in bound:
                continue
            if name in call_kwargs:
                bound[name] = call_kwargs.pop(name)
            elif default is not None:
                bound[name] = eval(default, page.module_ns)
            else:
                raise TypeError(f"Missing argument {name}")
        if call_kwargs:
            raise TypeError(f"Unexpected arguments {sorted(call_kwargs)}")
        frames = _frames.get()
        frames.append(dict(bound))
        try:
            rendered = _fragment(fragment).render()
        finally:
            frames.pop()
        return Markup(rendered)

    return call


def compile_mako(name: str) -> CompiledPage:
    """Compile one ``.mako`` file. Export uses this to write the ``.html`` page."""
    name = name.lstrip("/")
    cached = _COMPILED.get(name)
    if cached is not None:
        return cached
    path = os.path.join(views_dir(), name)
    try:
        with open(path, encoding="utf-8") as handle:
            source = handle.read()
    except OSError as error:
        raise CompileError(f"Cannot read template {name}: {error}") from error
    source = source.replace("\r\n", "\n")
    page = CompiledPage(name)
    _COMPILED[name] = page
    try:
        nodes, _ = _parse(source)
    except CompileError as error:
        _COMPILED.pop(name, None)
        raise CompileError(f"{name}: {error}") from error
    modules = [textwrap.dedent(node[1]) for node in nodes if node[0] == "module"]
    page.module_code = "\n".join(modules)
    inherits = [node[1] for node in nodes if node[0] == "inherit"]
    if inherits:
        page.inherit = _template_html_name(resolve_template(name, inherits[0]))
    try:
        _compile_defs(nodes, page)
        body = _emit(nodes, page, name)
    except CompileError as error:
        _COMPILED.pop(name, None)
        raise CompileError(f"{name}: {error}") from error
    html_name = _template_html_name(name)
    if page.inherit:
        page.jinja_source = "{% extends " + _jinja_str(page.inherit) + " %}\n" + body
    else:
        page.jinja_source = "{{ ensure(" + _jinja_str(html_name) + ") }}" + body
    return page


def _load_html(name: str) -> CompiledPage:
    path = os.path.join(views_dir(), name)
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError as error:
        raise CompileError(f"Cannot read template {name}: {error}") from error
    page = CompiledPage(name)
    match = _HEADER_RE.match(text)
    if match:
        payload = json.loads(base64.b64decode(match.group(1)))
        body = text[match.end() :]
    else:
        payload = {}
        body = text
    page.jinja_source = body
    page.module_code = payload.get("module") or ""
    extends = re.match(r"\{% extends \"([^\"]+)\" %\}", body)
    if extends:
        page.inherit = extends.group(1)
    for spec in payload.get("defs") or []:
        args = [(item[0], item[1]) for item in spec["args"]]
        page.def_specs.append(spec)
        page.def_functions[spec["name"]] = _make_def(name, args, spec["fragment"])
    _COMPILED[name] = page
    return page


def compile_template(name: str) -> CompiledPage:
    name = _canonical_template_name(name)
    cached = _COMPILED.get(name)
    if cached is not None:
        return cached
    if name.endswith(".html"):
        return _load_html(name)
    raise CompileError(f"Missing HTML template {name}")


def export_html_templates() -> list[str]:
    """Write a Jinja ``.html`` file next to each ``.mako`` template."""
    root = views_dir()
    written: list[str] = []
    names: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in filenames:
            if filename.endswith(".mako"):
                full = os.path.join(dirpath, filename)
                names.append(os.path.relpath(full, root).replace("\\", "/"))
    for name in sorted(names):
        page = compile_mako(name)
        html_name = _template_html_name(name)
        dest = os.path.join(root, html_name)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        payload = {"module": page.module_code, "defs": page.def_specs}
        if payload["module"] or payload["defs"]:
            blob = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode()
            text = "{#%%\n" + blob + "\n%%#}\n" + page.jinja_source
        else:
            text = page.jinja_source
        with open(dest, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        written.append(html_name)
    return written


def ensure_module(page: CompiledPage) -> None:
    if page.ready:
        return
    namespace: dict = {
        "__builtins__": builtins.__dict__,
        "capture": capture,
        "UNDEFINED": UNDEFINED,
        "_": _fallback_gettext,
        "checked": checked,
        "disabled": disabled,
        "hidden": hidden,
        "selected": selected,
        "hide": hide,
    }
    if page.module_code.strip():
        exec(page.module_code, namespace)  # noqa: S102 - template module block, same trust as Mako
    for def_name, function in page.def_functions.items():
        namespace[def_name] = function
    page.module_ns = namespace
    page.ready = True


def _namespace(template_name: str) -> dict:
    page = compile_template(template_name)
    ensure_module(page)
    namespace = dict(page.module_ns or {})
    namespace.update(_render_kwargs.get({}))
    for frame in _frames.get():
        namespace.update(frame)
    return namespace


def _format_value(value, filters: tuple[str, ...], raw: bool):
    for name in filters:
        if name == "trim":
            value = str(value).strip()
        elif name in {"u", "url"}:
            from urllib.parse import quote

            value = quote(str(value), safe="")
        elif name == "hide":
            value = hide(value)
        elif name == "striptags":
            value = re.sub(r"<[^>]*>", "", str(value))
    if raw or "n" in filters or hasattr(value, "__html__"):
        return Markup(value)
    return Markup(markupsafe.escape(value))


def _eval_code(source: str, *, rewrite: bool) -> CodeType:
    key = (rewrite, source)
    code = _EVAL_CODE.get(key)
    if code is None:
        prepared = _rewrite_authored_html(source) if rewrite else source
        code = compile(prepared, "<sickchill-template>", "eval")
        _EVAL_CODE[key] = code
    return code


def _exec_code(source: str) -> CodeType:
    code = _EXEC_CODE.get(source)
    if code is None:
        runnable = _rewrite_authored_html(_rewrite_loop_control(source))
        code = compile(runnable, "<sickchill-template>", "exec")
        _EXEC_CODE[source] = code
    return code


def out(template_name: str, expr: str, filters: list | tuple = (), raw: bool = False):
    """Format one template expression.

    The ``raw`` flag stored on the page is ignored. Older pages set it when any
    literal in the expression contained a tag, which also skipped escaping for
    the other branch. ``| n`` and ``capture(...)`` are decided from ``expr``.
    """
    del raw
    filters = tuple(filters)
    value = eval(_eval_code(expr, rewrite=True), _bind_html_helpers(_namespace(template_name)))
    return _format_value(value, filters, _expression_is_raw(expr, filters))


def py(template_name: str, expr: str):
    return eval(_eval_code(expr, rewrite=False), _namespace(template_name))


def exec_py(template_name: str, code: str):
    page = compile_template(template_name)
    namespace = _namespace(template_name)
    namespace["_LoopContinue"] = _LoopContinue
    namespace["_LoopBreak"] = _LoopBreak
    _bind_html_helpers(namespace)
    before = {key: namespace[key] for key in namespace}
    control = ""
    try:
        exec(_exec_code(code), namespace)  # noqa: S102 - template code block, same trust as Mako
    except _LoopContinue:
        control = "continue"
    except _LoopBreak:
        control = "break"
    frame = _frames.get()[-1]
    if control and not frame.get("_mako_in_loop"):
        raise SyntaxError(f"'{control}' not properly in loop")
    module_ns = page.module_ns or {}
    for key, value in namespace.items():
        if key.startswith("__") or key in {"_LoopContinue", "_LoopBreak"}:
            continue
        if key in module_ns and module_ns[key] is value:
            continue
        if key not in before or before[key] is not value:
            frame[key] = value
    frame["_mako_loop_control"] = control
    return Markup("")


def loop_control() -> str:
    """Jinja reads this after ``exec_py`` to ``continue`` or ``break`` the Mako loop."""
    frames = _frames.get()
    if not frames:
        return ""
    return frames[-1].get("_mako_loop_control", "")


def set_var(name: str, value):
    _frames.get()[-1][name] = value
    return Markup("")


def push_frame():
    _frames.get().append({})
    return Markup("")


def pop_frame():
    """Close a Mako loop frame. Assignments leak to the parent, as they do in Mako.

    The inner ``loop`` object stays on the inner frame so an outer loop keeps its own.
    """
    frames = _frames.get()
    if len(frames) < 2:
        return Markup("")
    inner = frames.pop()
    parent = frames[-1]
    for key, value in inner.items():
        if key in {"loop", "_mako_in_loop", "_mako_loop_control"}:
            continue
        parent[key] = value
    return Markup("")


def loop_bind(loop, **names):
    frame = _frames.get()[-1]
    frame["loop"] = MakoLoop(loop)
    frame["_mako_in_loop"] = True
    frame.update(names)
    return Markup("")


def import_defs(template_name: str, names: list[str]):
    page = compile_template(template_name)
    ensure_module(page)
    frame = _frames.get()[-1]
    for name in names:
        if name == "*":
            frame.update(page.def_functions)
        else:
            frame[name] = page.def_functions[name]
    return Markup("")


def ensure(template_name: str):
    ensure_module(compile_template(template_name))
    return Markup("")


def _embed_jinja(source: str) -> str:
    """Hide nested Jinja delimiters from the HTML parser.

    ``{{ try_render("{{ ... }}") }}`` is one Jinja string, but the linter treats the
    inner ``{{`` as a second template open. Placeholders round-trip in ``try_render``.
    """
    return (
        source.replace("{{", "{[expr]")
        .replace("}}", "[/expr]}")
        .replace("{%", "{[stmt]")
        .replace("%}", "[/stmt]}")
        .replace("{#", "{[cmt]")
        .replace("#}", "[/cmt]}")
    )


def _unwrap_embedded_jinja(source: str) -> str:
    return (
        source.replace("{[expr]", "{{")
        .replace("[/expr]}", "}}")
        .replace("{[stmt]", "{%")
        .replace("[/stmt]}", "%}")
        .replace("{[cmt]", "{#")
        .replace("[/cmt]}", "#}")
    )


def _fragment(source: str) -> Template:
    template = _FRAGMENTS.get(source)
    if template is None:
        template = _environment().from_string(source)
        _FRAGMENTS[source] = template
    return template


def try_render(try_source: str, except_source: str, spec: str):
    frames = _frames.get()
    depth = len(frames)
    try_source = _unwrap_embedded_jinja(try_source)
    except_source = _unwrap_embedded_jinja(except_source)
    try:
        return Markup(_fragment(try_source).render())
    except Exception as error:
        del frames[depth:]
        if _exception_matches(error, spec):
            return Markup(_fragment(except_source).render())
        raise


def _exception_matches(error: BaseException, spec: str) -> bool:
    if spec in {"", "Exception"}:
        return isinstance(error, Exception)
    types = eval(spec, {"Exception": Exception, "ValueError": ValueError, "OSError": OSError, "OverflowError": OverflowError})
    if isinstance(types, type):
        types = (types,)
    return isinstance(error, types)


class _PageLoader(BaseLoader):
    def get_source(self, environment: Environment, template: str):
        page = compile_template(template)
        path = os.path.join(views_dir(), template)
        return page.jinja_source, path, lambda: True


def _environment() -> Environment:
    global _ENV
    if _ENV is None:
        env = Environment(loader=_PageLoader(), autoescape=True, extensions=["jinja2.ext.loopcontrols"])
        env.globals.update(
            {
                "out": out,
                "py": py,
                "exec_py": exec_py,
                "set_var": set_var,
                "push_frame": push_frame,
                "pop_frame": pop_frame,
                "loop_bind": loop_bind,
                "loop_control": loop_control,
                "import_defs": import_defs,
                "ensure": ensure,
                "try_render": try_render,
            }
        )
        _ENV = env
    return _ENV


def render_template(name: str, context: dict) -> str:
    """Render one template. ``name`` is a path such as ``home.html``."""
    page = compile_template(name)
    frames = _frames.set([{}])
    kwargs = _render_kwargs.set(dict(context))
    try:
        ensure_module(page)
        if page.inherit:
            ensure_module(compile_template(page.inherit))
        if page.template is None:
            page.template = _environment().get_template(name)
        return page.template.render()
    finally:
        _frames.reset(frames)
        _render_kwargs.reset(kwargs)


def clear_cache() -> None:
    """Drop compiled templates. Tests that change the view directory use this."""
    global _ENV
    _COMPILED.clear()
    _REWRITES.clear()
    _FRAGMENTS.clear()
    _EVAL_CODE.clear()
    _EXEC_CODE.clear()
    _ENV = None


def iter_template_names() -> list[str]:
    root = views_dir()
    html_names: list[str] = []
    mako_names: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in filenames:
            full = os.path.join(dirpath, filename)
            relative = os.path.relpath(full, root).replace("\\", "/")
            if filename.endswith(".html"):
                html_names.append(relative)
            elif filename.endswith(".mako"):
                mako_names.append(relative)
    return sorted(html_names or mako_names)
