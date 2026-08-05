"""A viewer's pages must not render controls the server will refuse."""
from __future__ import annotations

from auth.models import ADMIN, OPERATOR, VIEWER


def test_viewer_jobs_page_has_no_action_controls(client_as):
    html = client_as(VIEWER).get("/jobs").text
    assert "CAN_OPERATE = false" in html
    assert "+ Add to queue" not in html


def test_operator_jobs_page_has_action_controls(client_as):
    html = client_as(OPERATOR).get("/jobs").text
    assert "CAN_OPERATE = true" in html
    assert "+ Add to queue" in html


def test_viewer_can_reach_every_endpoint_the_jobs_page_loads_on_start(client_as):
    """C2: jobs.html's loadAll() used to unconditionally Promise.all() in
    /api/printers, /api/files and /api/jobs. /api/files is require_operator,
    so a viewer's queues page 403'd on load forever ("Could not load queues
    ... Retrying...") despite the viewer role existing precisely so it could
    see queues. The fix must stop calling /api/files unless CAN_OPERATE, and
    every endpoint the page unconditionally calls must therefore be reachable
    by a viewer."""
    c = client_as(VIEWER)
    assert c.get("/jobs").status_code == 200
    assert c.get("/api/printers").status_code == 200
    assert c.get("/api/jobs").status_code == 200
    # /api/files stays operator-and-up — the page must not depend on it.
    assert c.get("/api/files").status_code == 403


def test_viewer_jobs_page_only_fetches_files_when_can_operate(client_as):
    """Pins the actual fix (not just its effect above): the add-to-queue
    dialog's file list must be gated behind the same CAN_OPERATE flag that
    already hides the "+ Add to queue" button, not fetched unconditionally."""
    html = client_as(VIEWER).get("/jobs").text
    assert "if(CAN_OPERATE) calls.push(api('/api/files'))" in html


def test_viewer_nav_hides_files_and_users(client_as):
    html = client_as(VIEWER).get("/").text
    assert 'href="/files"' not in html
    assert 'href="/users"' not in html
    assert 'href="/printers"' in html


def test_admin_nav_shows_users(client_as):
    assert 'href="/users"' in client_as(ADMIN).get("/").text


SYNC_BUTTON = 'class="btn sm ghost sync-btn"'  # the rendered element, not the JS selector string


def test_viewer_printers_page_has_no_sync_control(client_as):
    html = client_as(VIEWER).get("/printers").text
    assert SYNC_BUTTON not in html


def test_operator_printers_page_has_sync_control(client_as):
    html = client_as(OPERATOR).get("/printers").text
    assert SYNC_BUTTON in html
