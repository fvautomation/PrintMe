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

BUTTON = re.compile(r"<button\b([^>]*)>(.*?)</button>", re.S | re.I)
FORM = re.compile(r"<form\b.*?</form>", re.S | re.I)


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
