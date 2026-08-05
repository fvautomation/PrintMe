"""A 403 on a page should send the user somewhere useful, not raw JSON."""
from __future__ import annotations

from auth.models import ADMIN, OPERATOR, REQUESTER, VIEWER, User
from core.database import SessionLocal


def test_viewer_hitting_a_staff_page_is_redirected_home(client_as):
    r = client_as(VIEWER).get("/files", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/"


def test_requester_hitting_a_viewer_page_is_redirected_to_requests(client_as):
    r = client_as(REQUESTER).get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/requests"


def test_api_403_stays_json(client_as):
    r = client_as(VIEWER).get("/api/files")
    assert r.status_code == 403
    assert r.json()["detail"] == "Not authorized"


def test_redirects_terminate(client_as):
    """A redirect must land somewhere the role can actually load."""
    assert client_as(REQUESTER).get("/", follow_redirects=True).status_code == 200
    assert client_as(VIEWER).get("/files", follow_redirects=True).status_code == 200


def test_genuine_404_is_untouched(client_as):
    assert client_as(ADMIN).get("/api/printers/9999").status_code == 404


def test_unrecognised_role_is_sent_to_login_not_looped(client_as):
    """M8: an unrecognised role is refused everywhere, including '/' — the
    handler's old fallback of redirecting non-requesters to '/' would send
    such a user right back into the same 403, forever (ERR_TOO_MANY_REDIRECTS)
    instead of a page it can actually load."""
    c = client_as(VIEWER)
    with SessionLocal() as db:
        db.get(User, c.user_id).role = "wizard"
        db.commit()
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"
    # The stale session was cleared, not just redirected once.
    assert c.get("/api/jobs").status_code == 401
