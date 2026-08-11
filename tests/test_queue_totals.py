"""How much printing is on a queue, in minutes and in days (#52).

The total print time was already on the page (#44). What it did not answer is the
question people actually ask about a deep queue — is this done this shift, or still
running on Thursday — so the minutes are spelled out and the hours are turned into
days.

Days need one assumption: how many hours a day these machines really print. That
is a property of the deployment, not of the page, so it is
`QUEUE_PRINT_HOURS_PER_DAY` in config and the page is *given* it. Which is the
thing worth a test: a server-injected constant that fails to arrive renders as
`const QUEUE_HOURS_PER_DAY = ;` — a syntax error that silently takes every handler
on the page with it, and one no HTML status code or API test would notice.
"""
from __future__ import annotations

import re

import pytest

from auth.models import OPERATOR, VIEWER

esprima = pytest.importorskip("esprima")

INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S | re.I)


def test_the_page_is_told_the_hours_per_day_it_divides_by(client_as):
    html = client_as(OPERATOR).get("/jobs").text
    m = re.search(r"const QUEUE_HOURS_PER_DAY = ([^;]+);", html)
    assert m, "the jobs page no longer carries the days-per-queue assumption"
    assert float(m.group(1)) > 0, "a zero or blank would divide the days figure by 0"


def test_the_setting_reaches_the_page_rather_than_a_hard_coded_24(client_as,
                                                                 monkeypatch):
    """Changing the config has to change the page, or the number in the tooltip is
    describing an assumption nothing actually used."""
    from core import config
    from jobs import router as jobs_router

    monkeypatch.setattr(jobs_router.settings, "queue_print_hours_per_day", 8.0)
    html = client_as(OPERATOR).get("/jobs").text
    assert "const QUEUE_HOURS_PER_DAY = 8.0;" in html
    assert config.settings is jobs_router.settings      # one Settings, not a copy


@pytest.mark.parametrize("role", [OPERATOR, VIEWER])
def test_the_rendered_jobs_page_script_still_parses(client_as, role):
    """tests/test_template_scripts.py parses the *template*, with every `{{ }}`
    stubbed to a literal. This parses what the browser is actually handed, for
    both roles — the page is rendered differently for each — so a value that
    arrives empty or unquoted is caught rather than shipped."""
    html = client_as(role).get("/jobs").text
    src = "\n".join(INLINE_SCRIPT.findall(html))
    assert "QUEUE_HOURS_PER_DAY" in src, "wrong script block"
    src = src.replace("??", "||").replace("?.", ".")
    src = re.sub(r"catch\s*\{", "catch(_e){", src)
    esprima.parseScript(src, options={"tolerant": False})
