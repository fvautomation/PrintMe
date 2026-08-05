"""SecurityHeadersMiddleware (#6): every response gets nosniff / no-referrer /
deny-framing, and deliberately no Content-Security-Policy (see the comment
in core/security_headers.py for why a CSP isn't added here)."""
from __future__ import annotations


def test_security_headers_on_a_public_json_response(client):
    r = client.get("/health")
    assert r.headers.get("X-Content-Type-Options") == "nosniff"
    assert r.headers.get("Referrer-Policy") == "no-referrer"
    assert r.headers.get("X-Frame-Options") == "DENY"


def test_security_headers_on_an_unauthenticated_redirect(client):
    """The middleware wraps everything, including the 302 AuthMiddleware
    issues before a route handler ever runs."""
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers.get("X-Frame-Options") == "DENY"


def test_security_headers_on_a_401_api_response(client):
    r = client.get("/api/printers")
    assert r.status_code == 401
    assert r.headers.get("X-Content-Type-Options") == "nosniff"


def test_no_content_security_policy_header_is_set(client):
    """A CSP with 'unsafe-inline' (required by the inline <script> tags in
    every template) would give no real protection -- see the comment in
    core/security_headers.py. Confirms nobody has added one."""
    r = client.get("/health")
    assert "Content-Security-Policy" not in r.headers
