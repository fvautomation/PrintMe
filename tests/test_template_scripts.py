"""Every page's inline JavaScript has to parse.

This exists because the failure mode is silent and total. A `<script>` block with
a syntax error anywhere in it does not run *at all* — so one bad line takes every
handler on the page with it, the page renders perfectly, and every button does
nothing. It has happened twice here: a local `const esc` colliding with the
global from `static/js/app.js` killed uploads on the Files page, and the same
collision killed "Log past print" and every control on four other pages (#33).
Nothing else in the suite would notice: the HTML still returns 200.

esprima-python is an ES2017 parser, so three newer bits of syntax the pages
legitimately use are rewritten before parsing. That is a deliberate trade — the
point is to catch unbalanced braces, stray backticks and duplicate declarations,
not to police which ECMAScript version is in use.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

esprima = pytest.importorskip("esprima")

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "templates"
STATIC_JS = ROOT / "static" / "js"
SCRIPT_BLOCK = re.compile(r"\{% block scripts %\}(.*?)\{% endblock %\}", re.S)


def _script_of(path: Path) -> str | None:
    m = SCRIPT_BLOCK.search(path.read_text(encoding="utf-8"))
    if not m:
        return None
    src = re.sub(r"</?script[^>]*>", "", m.group(1))
    # Jinja interpolations are server-side values; any literal will do.
    src = re.sub(r"\{\{.*?\}\}", "true", src, flags=re.S)
    # ES2020 / ES2019 syntax esprima-python predates. Meaning changes, syntax
    # doesn't, and syntax is what's being checked.
    src = src.replace("??", "||").replace("?.", ".")
    return re.sub(r"catch\s*\{", "catch(_e){", src)


def _pages() -> list[Path]:
    return sorted(p for p in TEMPLATES.glob("*.html") if SCRIPT_BLOCK.search(
        p.read_text(encoding="utf-8")))


@pytest.mark.parametrize("page", _pages(), ids=lambda p: p.name)
def test_page_script_parses(page: Path):
    src = _script_of(page)
    try:
        esprima.parseScript(src, options={"tolerant": False})
    except Exception as exc:                                    # noqa: BLE001
        line = re.search(r"Line (\d+)", str(exc))
        context = ""
        if line:
            lines = src.splitlines()
            n = int(line.group(1))
            context = "\n".join(
                f"{i+1:4} {lines[i]}"
                for i in range(max(0, n - 3), min(len(lines), n + 2)))
        pytest.fail(f"{page.name}: {exc}\n{context}")


@pytest.mark.parametrize("page", _pages(), ids=lambda p: p.name)
def test_page_declares_nothing_that_shadows_a_shared_global(page: Path):
    """`esc`, `api` and `reportClientError` come from static/js/app.js.

    Redeclaring one of those at a page's top level is a SyntaxError against the
    existing binding — which is exactly the #33 outage, and it is invisible to a
    parse of the page's own script in isolation.
    """
    shared = {"esc", "api", "reportClientError", "HTML_ESCAPES", "REPORT_URL"}
    src = _script_of(page)
    declared = set(re.findall(
        r"^(?:async\s+)?(?:const|let|var|function|class)\s+([A-Za-z_$][\w$]*)",
        src, re.M))
    assert not (declared & shared), (
        f"{page.name} redeclares {sorted(declared & shared)} at top level; "
        "these are globals from static/js/app.js")


@pytest.mark.parametrize("script", sorted(STATIC_JS.glob("*.js")),
                         ids=lambda p: p.name)
def test_static_script_parses(script: Path):
    """The same guard for the shared scripts, which have the same failure mode.

    It matters more since the file inspector moved out of `files.html` into
    `static/js/inspector.js` so the queue could open it too (#50): a stray bracket
    in there now breaks two pages instead of one, and neither the HTML nor any
    API test would notice. `app.js` is included here for the same reason — it
    holds `api()` and `esc()`, so a syntax error in it breaks every page at once.
    """
    src = script.read_text(encoding="utf-8")
    src = src.replace("??", "||").replace("?.", ".")
    src = re.sub(r"catch\s*\{", "catch(_e){", src)
    try:
        esprima.parseScript(src, options={"tolerant": False})
    except Exception as exc:                                    # noqa: BLE001
        pytest.fail(f"{script.name}: {exc}")
