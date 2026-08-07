"""Template guards.

The UI has no JS test rig, but a few page-level rules are worth pinning because
breaking them is silent — the page still renders, it just misbehaves. These are
static checks over the template sources, not renders.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
PAGES = sorted(TEMPLATES.glob("*.html"))

APP_JS = TEMPLATES.parent / "static" / "js" / "app.js"

BUTTON = re.compile(r"<button\b([^>]*)>(.*?)</button>", re.S | re.I)
FORM = re.compile(r"<form\b.*?</form>", re.S | re.I)
# Inline <script> blocks only — a src= script is a separate file, not page code.
INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S | re.I)
# Top-level declarations: column 0, which is how every one of these files is
# written. Anything indented is inside a function and cannot collide.
TOP_LEVEL_DECL = re.compile(
    r"^(?:const|let|var|class|function|async\s+function)\s+([A-Za-z_$][\w$]*)",
    re.M)


def _inline_js(page: Path) -> str:
    return "\n".join(INLINE_SCRIPT.findall(page.read_text(encoding="utf-8")))


def _declared_names(js: str) -> set[str]:
    return set(TOP_LEVEL_DECL.findall(js))


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_cancel_buttons_do_not_submit_their_form(page):
    """#25: a default <button> is a submit button, so a Cancel inside a form
    makes the browser validate every required field before it will close the
    dialog — backing out of the add-printer form demanded you fill it in first.

    Only buttons inside a <form> matter; "Cancel this print" on the jobs page is
    an action button that happens to share the word.
    """
    for form in FORM.findall(page.read_text(encoding="utf-8")):
        for attrs, label in BUTTON.findall(form):
            if "cancel" not in label.strip().lower():
                continue
            assert 'type="button"' in attrs or "formnovalidate" in attrs, (
                f"{page.name}: Cancel button is a submit button ({attrs.strip()}) — "
                "it will run form validation before closing")


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_wide_tables_scroll_or_stack_instead_of_overflowing(page):
    """#9/#27: a bare <table class="tbl"> pushes the whole page sideways on a
    phone. Every one has to be inside a .tbl-wrap."""
    text = page.read_text(encoding="utf-8")
    for m in re.finditer(r'<table class="tbl[^"]*"', text):
        before = text[:m.start()]
        assert 'class="tbl-wrap"' in before.rsplit("</div>", 1)[-1], (
            f"{page.name}: table at offset {m.start()} is not wrapped in .tbl-wrap")


@pytest.mark.parametrize(
    "page", [p for p in PAGES if 'class="tbl stack"' in p.read_text(encoding="utf-8")],
    ids=lambda p: p.name)
def test_stacked_tables_label_their_cells(page):
    """#27: the mobile card layout hides the header row and takes its labels from
    each cell's data-label. A stacked table with unlabelled cells renders as a
    column of context-free values."""
    assert "data-label=" in page.read_text(encoding="utf-8")


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_no_page_redeclares_a_global_from_app_js(page):
    """The whole-page killer, and the one that cost the most to find.

    base.html loads static/js/app.js and then the page's inline <script>. Both
    are classic scripts sharing one global scope, so a page-level
    `const esc = ...` collides with app.js's `function esc` — and a lexical
    redeclaration is a SyntaxError raised when the script is *instantiated*, not
    when the line runs. The browser therefore discards the entire inline block:
    every handler on the page goes unattached and every button does nothing,
    while the HTML renders perfectly and the server logs are silent.

    That shipped: four pages kept a local `esc` after the shared one arrived in
    app.js, which is what stopped uploads and "Log past print" working in
    production (found through /logs, once browser errors were being captured).

    Function-vs-function is legal, but flagged too: the page's copy silently
    replaces the shared one for app.js's own callers as well. Either use the
    shared helper or pick a different name.
    """
    shared = _declared_names(APP_JS.read_text(encoding="utf-8"))
    clashes = sorted(shared & _declared_names(_inline_js(page)))
    assert not clashes, (
        f"{page.name} redeclares {clashes} at the top level of its inline "
        "script, and static/js/app.js already declares them. If either side is "
        "const/let/class this is a SyntaxError that discards the page's whole "
        "script block — no handlers, every control dead. Use the shared helper "
        "or rename.")


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_a_pages_own_script_blocks_do_not_collide(page):
    """Same failure, one page: templates with both a content-block and a
    scripts-block <script> are still two classic scripts in one global scope."""
    blocks = INLINE_SCRIPT.findall(page.read_text(encoding="utf-8"))
    seen: dict[str, int] = {}
    for index, block in enumerate(blocks):
        for name in _declared_names(block):
            first = seen.setdefault(name, index)
            assert first == index, (
                f"{page.name} declares '{name}' at the top level of two "
                "separate <script> blocks — a redeclaration error that kills "
                "the second block.")


def test_the_global_helper_guard_is_not_vacuous():
    """Guard the guard: if app.js stops parsing with this regex (renamed file,
    reformatted declarations), the two checks above would pass while comparing
    against an empty set."""
    shared = _declared_names(APP_JS.read_text(encoding="utf-8"))
    assert {"esc", "api"} <= shared, (
        f"app.js's shared globals are not being found (got {sorted(shared)}) — "
        "the collision guard is comparing against nothing")


# Pages whose point is a wide interactive table rather than prose (#34).
WIDE_PAGES = ("files.html", "jobs.html")


def test_the_wide_body_class_is_wired_end_to_end():
    """#34: 1200px is a good reading column and much too narrow for the file
    library — ten columns beside a folder tree, forced into a horizontal
    scroller with a foot of empty desktop either side. A page opts out with
    {% block body_class %}wide{% endblock %}, which needs three things to agree:
    the block on <body>, the rule in the stylesheet, and the pages setting it.
    Lose any one and the scrollbar comes back silently.
    """
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert re.search(r'<body class="\{%\s*block body_class\s*%\}', base), \
        "base.html has no body_class block — no page can opt out of the column"
    css = (TEMPLATES.parent / "static" / "css" / "app.css").read_text(encoding="utf-8")
    assert "body.wide .content" in css, "app.css does not define what `wide` means"
    for name in WIDE_PAGES:
        page = (TEMPLATES / name).read_text(encoding="utf-8")
        assert "{% block body_class %}wide{% endblock %}" in page, \
            f"{name} is a wide interactive table still sitting in the 1200px column"


def test_nav_marks_the_current_page():
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert "aria-current" in base and "active" in base


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_no_page_reaches_go2rtc_directly(page):
    """#26: the live view is proxied through our own origin. A hardcoded
    go2rtc host/port only works where that port happens to be published."""
    text = page.read_text(encoding="utf-8")
    assert ":1984" not in text
    assert "stream.html" not in text
