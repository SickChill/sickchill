"""Every page template is Jinja HTML and parses."""

from __future__ import annotations

import ast
import html
import json
import os
from io import BytesIO
from types import SimpleNamespace

import pytest
from markupsafe import Markup

from sickchill.gui import jinja_pages
from sickchill.gui.jinja_pages import _environment, clear_cache, compile_template, iter_template_names


def test_every_html_template_parses_as_jinja():
    clear_cache()
    environment = _environment()
    names = iter_template_names()
    assert len(names) >= 59
    assert all(name.endswith(".html") for name in names)
    for name in names:
        environment.get_template(name)


def test_tuple_for_targets_compile_to_jinja_assignments():
    clear_cache()
    source = compile_template("config_postProcessing.html").jinja_source
    assert "cur_name=cur_name, cur_generator=cur_generator" in source
    assert "(cur_name=" not in source


def test_loop_assignments_leak_to_the_parent_frame():
    token = jinja_pages._frames.set([{"kept": 1, "loop": "outer"}])
    try:
        jinja_pages._frames.get().append({"loop": "inner", "curQuality": 5, "_mako_in_loop": True})
        jinja_pages.pop_frame()
        frame = jinja_pages._frames.get()[-1]
        assert frame["curQuality"] == 5
        assert frame["loop"] == "outer"
        assert frame["kept"] == 1
        assert "_mako_in_loop" not in frame
    finally:
        jinja_pages._frames.reset(token)


def _eval_expr(expr: str, names: dict):
    rewritten = jinja_pages._rewrite_authored_html(expr)
    namespace = {"__sc_Markup": Markup, "__sc_unescape": html.unescape, "_": lambda message: message}
    namespace.update(names)
    return eval(rewritten, namespace), rewritten


def test_preescaped_entities_are_escaped_once():
    """Template labels are decoded once. A path is escaped as supplied."""
    label, _rewritten = _eval_expr("_('Help &amp; Info')", {})
    assert str(jinja_pages._format_value(label, (), False)) == "Help &amp; Info"
    quoted = jinja_pages._format_value('http://indexer/a&b"c', (), False)
    assert str(quoted) == "http://indexer/a&amp;b&#34;c"
    plain = jinja_pages._format_value("Tom & Jerry", (), False)
    assert str(plain) == "Tom &amp; Jerry"
    kept = jinja_pages._format_value("Help &amp; Info", ("n",), False)
    assert str(kept) == "Help &amp; Info"
    path = jinja_pages._format_value("/media/TV &amp; Film", (), False)
    assert str(path) == "/media/TV &amp;amp; Film"
    same, _rewritten = _eval_expr("path == '/media/TV &amp; Film'", {"path": "/media/TV &amp; Film"})
    assert same is True
    folder, rewritten = _eval_expr("provided_show_dir", {"provided_show_dir": "/media/TV &amp; Film"})
    assert rewritten == "provided_show_dir"
    assert str(jinja_pages._format_value(folder, (), False)) == "/media/TV &amp;amp; Film"
    token = jinja_pages._frames.set([{"provided_show_dir": "/media/TV &amp; Film", "name": "<b>Show</b>"}])
    kwargs = jinja_pages._render_kwargs.set({})
    try:
        path = jinja_pages.out("addShows_newShow.html", "provided_show_dir", [], False)
        assert str(path) == "/media/TV &amp;amp; Film"
        # The page still passes raw=True for tag literals. That flag must not skip escaping.
        selected = jinja_pages.out("addShows_newShow.html", "('<span class=\"red-text\">*</span>', name)[1]", [], True)
        assert str(selected) == "&lt;b&gt;Show&lt;/b&gt;"
        label = jinja_pages.out("layouts/main.html", "_('Help &amp; Info')", [], False)
        assert str(label) == "Help &amp; Info"
    finally:
        jinja_pages._frames.reset(token)
        jinja_pages._render_kwargs.reset(kwargs)


def test_template_html_is_not_escaped():
    """A tag literal is trusted. Data selected by the same expression is escaped."""
    assert jinja_pages._expression_is_raw("_('see <b>all</b> shows')", ()) is False
    assert jinja_pages._expression_is_raw("show.name", ()) is False
    assert jinja_pages._expression_is_raw("capture(renderQualityPill, x)", ()) is True
    label, _rewritten = _eval_expr("_('see <b>all</b> shows')", {})
    assert str(jinja_pages._format_value(label, (), False)) == "see <b>all</b> shows"
    star, _rewritten = _eval_expr("('<span class=\"red-text\">*</span>', name)[0]", {"name": "<b>Show</b>"})
    assert str(jinja_pages._format_value(star, (), False)) == '<span class="red-text">*</span>'
    selected, _rewritten = _eval_expr("('<span class=\"red-text\">*</span>', name)[1]", {"name": "<b>Show</b>"})
    assert str(jinja_pages._format_value(selected, (), False)) == "&lt;b&gt;Show&lt;/b&gt;"
    network, _rewritten = _eval_expr("('', '<span> on %s</span>' % network)[bool(network)]", {"network": "<img src=x>"})
    rendered = str(jinja_pages._format_value(network, (), False))
    assert rendered == "<span> on &lt;img src=x&gt;</span>"
    rating, _rewritten = _eval_expr("f'{rating} / 10 {_(\"Stars\")}<br>{votes}'", {"rating": "<b>8", "votes": "10"})
    assert str(jinja_pages._format_value(rating, (), False)) == "&lt;b&gt;8 / 10 Stars<br>10"


def test_code_block_does_not_trust_assigned_strings():
    """A string is escaped unless the code block built it from an HTML literal."""
    code = "\n".join(
        [
            "label = name",
            "badge = '<span class=\"badge\">' + name + '</span>'",
            "tools = ' <span class=\"badge' + css + '\">' + str(total) + '</span>'",
            "tip = '<span title=\"' + where + '\" class=\"addQTip\">' + label + '</span>'",
            "percent = '(<span class=\"footerhighlight\">%s%%</span>)' % name",
            "rating_tip = str(name) + ' / 10' + '<br>' + 'votes'",
            "line = '&#013;' + name",
        ]
    )
    token = jinja_pages._frames.set([{"name": "<script>", "css": " btn-danger", "total": 2, "where": 'room "a" <b>'}])
    kwargs = jinja_pages._render_kwargs.set({})
    try:
        jinja_pages.exec_py("config_subtitles.html", code)
        namespace = jinja_pages._frames.get()[-1]
        assert not isinstance(namespace["label"], Markup)
        assert str(jinja_pages._format_value(namespace["label"], (), False)) == "&lt;script&gt;"
        assert str(namespace["badge"]) == '<span class="badge">&lt;script&gt;</span>'
        assert str(namespace["tools"]) == ' <span class="badge btn-danger">2</span>'
        assert str(namespace["tip"]) == '<span title="room &#34;a&#34; &lt;b&gt;" class="addQTip">&lt;script&gt;</span>'
        assert str(namespace["percent"]) == '(<span class="footerhighlight">&lt;script&gt;%</span>)'
        assert str(namespace["rating_tip"]) == "&lt;script&gt; / 10<br>votes"
        assert namespace["line"] == "&#013;<script>"
        assert str(jinja_pages._format_value(namespace["line"], (), False)) == "&amp;#013;&lt;script&gt;"
    finally:
        jinja_pages._frames.reset(token)
        jinja_pages._render_kwargs.reset(kwargs)


def test_code_block_continue_compiles_to_jinja_continue():
    clear_cache()
    source = compile_template("config_subtitles.html").jinja_source
    assert "{% if loop_control() == 'continue' %}{{ pop_frame() }}{% continue %}{% endif %}" in source
    assert "{% if loop_control() == 'break' %}{{ pop_frame() }}{% break %}{% endif %}" in jinja_pages._loop_jump("break\n")


def test_continue_pops_the_iteration_frame():
    clear_cache()
    token = jinja_pages._frames.set([{"kept": 1}])
    kwargs = jinja_pages._render_kwargs.set({})
    try:
        source = (
            "{% for item in [1, 2] %}"
            "{{ push_frame() }}{{ loop_bind(loop, item=item) }}"
            "{{ exec_py('config_subtitles.html', 'if item == 1:\\n    skipped = item\\n    continue\\nfinished = item') }}"
            "{% if loop_control() == 'continue' %}{{ pop_frame() }}{% continue %}{% endif %}"
            "{{ pop_frame() }}"
            "{% endfor %}"
        )
        _environment().from_string(source).render()
        frames = jinja_pages._frames.get()
        assert len(frames) == 1
        assert frames[0]["kept"] == 1
        assert frames[0]["skipped"] == 1
        assert frames[0]["finished"] == 2
    finally:
        jinja_pages._frames.reset(token)
        jinja_pages._render_kwargs.reset(kwargs)


def _template_calls(text: str):
    decoder = json.JSONDecoder()

    def parse_call(start: int, name: str):
        index = start + len(name) + 1
        args = []
        while True:
            while text[index] in " \n\t":
                index += 1
            if text[index] == ")":
                return args
            if text.startswith(("True", "False"), index):
                word = "True" if text.startswith("True", index) else "False"
                args.append(word == "True")
                index += len(word)
            else:
                value, end = decoder.raw_decode(text, index)
                args.append(value)
                index = end
            while index < len(text) and text[index] in " \n\t":
                index += 1
            if text[index] == ",":
                index += 1

    index = 0
    while True:
        positions = [(text.find(name + "(", index), name) for name in ("out", "exec_py", "try_render", "py")]
        positions = [(pos, name) for pos, name in positions if pos >= 0]
        if not positions:
            return
        pos, name = min(positions)
        if pos and (text[pos - 1].isalnum() or text[pos - 1] in "_\\"):
            index = pos + 1
            continue
        try:
            args = parse_call(pos, name)
        except (json.JSONDecodeError, IndexError, ValueError):
            index = pos + 1
            continue
        yield name, args
        index = pos + len(name)


def test_rewritten_template_code_still_parses():
    """Every stored expression and code block still compiles after the rewrite."""
    from sickchill.gui.jinja_pages import views_dir

    clear_cache()
    root_text = []
    for name in iter_template_names():
        with open(os.path.join(views_dir(), name), encoding="utf-8") as handle:
            source = handle.read()
        if "w300_and_h450_bestv2" in source:
            assert "f'" not in source
        root_text.append(source)
        for spec in compile_template(name).def_specs:
            fragment = spec.get("fragment")
            if isinstance(fragment, str):
                root_text.append(fragment)
    pending = list(root_text)
    seen = 0
    while pending:
        blob = pending.pop()
        for name, args in _template_calls(blob):
            if name == "try_render":
                pending.extend(jinja_pages._unwrap_embedded_jinja(arg) for arg in args[:2] if isinstance(arg, str))
                continue
            if len(args) < 2 or not isinstance(args[1], str):
                continue
            source = args[1]
            if name == "exec_py":
                source = jinja_pages._rewrite_loop_control(source)
            rewritten = jinja_pages._rewrite_authored_html(source)
            mode = "eval" if name in {"out", "py"} else "exec"
            filename = args[0] if isinstance(args[0], str) else "<template>"
            try:
                compile(rewritten, filename, mode)
            except SyntaxError as error:
                raise AssertionError(f"{filename} {name}: {error}") from error
            if name == "exec_py" and "&#013;" in args[1]:
                assert "&#013;" in rewritten
            seen += 1
    assert seen > 100


def test_try_render_unwraps_linter_placeholders():
    """Nested delimiters are stored so the HTML linter can see one {{ try_render }}."""
    clear_cache()
    embedded = jinja_pages._embed_jinja("{{ 7 }}")
    assert "{{" not in embedded and "{%" not in embedded
    token = jinja_pages._frames.set([{}])
    kwargs = jinja_pages._render_kwargs.set({})
    try:
        rendered = jinja_pages.try_render(embedded, "fallback", "Exception")
        assert str(rendered) == "7"
        plain = jinja_pages.try_render("{{ 8 }}", "fallback", "Exception")
        assert str(plain) == "8"
        assert len(jinja_pages._FRAGMENTS) == 2
        jinja_pages.try_render("{{ 8 }}", "fallback", "Exception")
        assert len(jinja_pages._FRAGMENTS) == 2
        assert str(jinja_pages.try_render("{{ 1/0 }}", "fallback", "Exception")) == "fallback"
        assert "fallback" in jinja_pages._FRAGMENTS
    finally:
        jinja_pages._frames.reset(token)
        jinja_pages._render_kwargs.reset(kwargs)
        clear_cache()
    assert jinja_pages._FRAGMENTS == {}


def test_nested_braces_close_the_interpolation():
    nodes, _end = jinja_pages._parse("${{'a': 1}['a']}")
    assert nodes == [("expr", "{'a': 1}['a']")]
    nodes, _end = jinja_pages._parse("${name}")
    assert nodes == [("expr", "name")]


def test_python_loop_break_stays_in_python():
    token = jinja_pages._frames.set([{}])
    kwargs = jinja_pages._render_kwargs.set({})
    try:
        jinja_pages.exec_py("config_subtitles.html", "for item in [1]:\n    break\nfinished = 1")
        frame = jinja_pages._frames.get()[-1]
        assert frame["finished"] == 1
        assert frame["_mako_loop_control"] == ""
    finally:
        jinja_pages._frames.reset(token)
        jinja_pages._render_kwargs.reset(kwargs)


def test_script_json_escapes_html_and_keeps_quotes():
    rendered = jinja_pages.script_json({"a": "<script>&"})
    assert isinstance(rendered, Markup)
    assert str(rendered) == '{"a": "\\u003cscript\\u003e\\u0026"}'


def test_attribute_tuples_keep_the_original_branch():
    nobg, _rewritten = _eval_expr("('nobg', '')[layout == 'poster']", {"layout": "banner"})
    assert nobg == "nobg"
    span, _rewritten = _eval_expr("('1', '3')[layout == 'poster']", {"layout": "poster"})
    assert span == "3"
    padded, _rewritten = _eval_expr("('', 'padding-left: 15px;')[label.endswith('0p')]", {"label": "720p"})
    assert padded == "padding-left: 15px;"
    plain, _rewritten = _eval_expr("('', 'padding-left: 15px;')[label.endswith('0p')]", {"label": "HD"})
    assert plain == ""


def test_failed_html_load_is_not_cached(tmp_path, monkeypatch):
    from sickchill import settings

    views = tmp_path / "gui" / "slick" / "views"
    views.mkdir(parents=True)
    (views / "broken.html").write_text("{#%%\nAAAA\n%%#}\n", encoding="utf-8")
    monkeypatch.setattr(settings, "PROG_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "GUI_NAME", "slick")
    clear_cache()
    try:
        with pytest.raises(json.JSONDecodeError):
            compile_template("broken.html")
        assert "broken.html" not in jinja_pages._COMPILED
    finally:
        clear_cache()


def test_missing_mako_name_is_rejected():
    with pytest.raises(jinja_pages.CompileError, match="Missing HTML template"):
        compile_template("does-not-exist.mako")


def _exec_source(template_name: str, marker: str) -> str:
    with open(os.path.join(jinja_pages.views_dir(), template_name), encoding="utf-8") as handle:
        text = handle.read()
    at = text.find(marker)
    assert at != -1
    prefix = f'exec_py("{template_name}", '
    start = text.rfind(prefix, 0, at)
    assert start != -1
    rest = text[start + len(prefix) :]
    end = rest.find('") }}')
    assert end != -1
    return ast.literal_eval(rest[: end + 1])


def test_show_without_stats_does_not_keep_the_previous_download_count(monkeypatch):
    from sickchill import settings

    scheduler = SimpleNamespace(action=SimpleNamespace(is_in_remove_queue=lambda _show: False, is_being_removed=lambda _show: False))
    monkeypatch.setattr(settings, "showQueueScheduler", scheduler)
    code = _exec_source("inc_home_show_list.html", "download_stat = str(cur_downloaded)")
    show_stat = {1: {"ep_airs_next": "", "ep_airs_prev": "", "ep_snatched": 1, "ep_downloaded": 2, "ep_total": 3}}
    token = jinja_pages._frames.set([{"show_stat": show_stat}])
    kwargs = jinja_pages._render_kwargs.set({})
    try:
        jinja_pages.push_frame()
        jinja_pages._frames.get()[-1]["curShow"] = SimpleNamespace(indexerid=1, show_size=0)
        jinja_pages.exec_py("inc_home_show_list.html", code)
        assert jinja_pages._frames.get()[-1]["download_stat"] == "2+1 / 3"
        jinja_pages.pop_frame()
        jinja_pages.push_frame()
        jinja_pages._frames.get()[-1]["curShow"] = SimpleNamespace(indexerid=2, show_size=0)
        jinja_pages.exec_py("inc_home_show_list.html", code)
        assert jinja_pages._frames.get()[-1]["download_stat"] == "0 / 0"
        assert jinja_pages._frames.get()[-1]["download_stat_tip"] == "Unaired"
    finally:
        jinja_pages._frames.reset(token)
        jinja_pages._render_kwargs.reset(kwargs)


def test_mass_add_uses_the_default_indexer_without_metadata(monkeypatch):
    from sickchill import settings

    monkeypatch.setattr(settings, "INDEXER_DEFAULT", 4)
    code = _exec_source("home_massAddTable.html", "INDEXER_DEFAULT")
    token = jinja_pages._frames.set([{"curDir": {"dir": "/shows/Foo", "existing_info": (None, None, None)}}])
    kwargs = jinja_pages._render_kwargs.set({})
    try:
        jinja_pages.exec_py("home_massAddTable.html", code)
        assert jinja_pages._frames.get()[-1]["indexer"] == 4
        jinja_pages._frames.get()[-1]["curDir"] = {"dir": "/shows/Bar", "existing_info": (123, "Bar", 2)}
        jinja_pages.exec_py("home_massAddTable.html", code)
        assert jinja_pages._frames.get()[-1]["indexer"] == 2
        assert jinja_pages._frames.get()[-1]["show_id"] == "/shows/Bar|123|Bar"
    finally:
        jinja_pages._frames.reset(token)
        jinja_pages._render_kwargs.reset(kwargs)


def test_force_update_link_escapes_one_ampersand():
    rendered = jinja_pages._format_value("home/refreshShow?show=7&force=1", (), False)
    assert str(rendered) == "home/refreshShow?show=7&amp;force=1"


def test_html_extractor_sees_the_backup_prompt():
    from sickchill.gui.html_extract import extract_html
    from sickchill.gui.jinja_pages import views_dir

    with open(os.path.join(views_dir(), "config_backuprestore.html"), "rb") as handle:
        messages = [item[2] for item in extract_html(handle, ["_"], [], {"encoding": "utf-8"})]
    assert ["Select the folder you wish to save your backup file to"] in messages


def test_html_extractor_keeps_an_encoded_apostrophe():
    from sickchill.gui.html_extract import extract_html
    from sickchill.gui.jinja_pages import views_dir

    with open(os.path.join(views_dir(), "config_general.html"), "rb") as handle:
        messages = [item[2][0] for item in extract_html(handle, ["_"], [], {"encoding": "utf-8"})]
    key = "Optional personal v4 API key and subscriber PIN. Leave the API key blank to use SickChill's built-in project key."
    assert key in messages
    assert not any(item.startswith("Optional personal") and item != key for item in messages)

    source = """{{ out("page.html", "_('SickChill\\\\'s built-in project key.')", [], False) }}
_('Direct')
"""
    extracted = list(extract_html(BytesIO(source.encode()), ["_"], [], {"encoding": "utf-8"}))
    assert [(item[0], item[2][0]) for item in extracted] == [(1, "SickChill's built-in project key."), (2, "Direct")]


def test_html_extractor_joins_adjacent_string_literals():
    from sickchill.gui.html_extract import extract_html
    from sickchill.gui.jinja_pages import views_dir

    with open(os.path.join(views_dir(), "config_postProcessing.html"), "rb") as handle:
        messages = [item[2][0] for item in extract_html(handle, ["_"], [], {"encoding": "utf-8"})]
    full = "<b>EXPERTS ONLY.</b><br>Enable only if you know what <b>circular symbolic links</b> are,<br>and can <b>verify that you have none</b>."
    assert full in messages
    assert "<b>EXPERTS ONLY.</b><br>" not in messages

    source = """{{ out("page.html", "_('SickChill\\\\'s ' 'built-in key.')", [], False) }}
_('Keep' ' this')
"""
    extracted = [item[2][0] for item in extract_html(BytesIO(source.encode()), ["_"], [], {"encoding": "utf-8"})]
    assert extracted == ["SickChill's built-in key.", "Keep this"]
