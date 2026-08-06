"""ClockTolerantTimestampSigner — session cookies survive a backwards clock step.

This host's wall clock oscillates against monotonic by up to ~25s (todos #24).
`itsdangerous.TimestampSigner.unsign` treats *any* negative signature age as
expired, which would log a freshly-authenticated user out the instant the
clock stepped backwards. `ClockTolerantTimestampSigner` widens that check to a
bounded tolerance while leaving every other check — real expiry, signature
tampering — exactly as itsdangerous defines it.

Timestamps are constructed directly against the signer (by overriding
`get_timestamp` for the duration of a single `sign()` call) rather than by
touching the system clock, so these tests are deterministic regardless of the
host's actual clock behaviour.
"""
from __future__ import annotations

import time

import itsdangerous
import pytest

from auth.session import _CLOCK_SKEW_TOLERANCE_SECONDS, ClockTolerantTimestampSigner

_SECRET = "test-secret-key"
_MAX_AGE = 60 * 60 * 24 * 14  # matches settings.session_max_age


def _sign_at(signer: ClockTolerantTimestampSigner, ts: int, payload: bytes = b"payload") -> bytes:
    """Sign `payload` as though it happened at wall-clock second `ts`."""
    signer.get_timestamp = lambda: ts  # instance attr shadows the class method
    try:
        return signer.sign(payload)
    finally:
        del signer.get_timestamp  # restore the real clock for unsign()


def test_cookie_from_25s_in_the_future_is_accepted():
    # Within the ~25s oscillation this deployment sees (todos #24) and well
    # inside the 60s tolerance.
    signer = ClockTolerantTimestampSigner(_SECRET)
    signed = _sign_at(signer, int(time.time()) + 25)

    assert signer.unsign(signed, max_age=_MAX_AGE) == b"payload"


def test_cookie_from_10_minutes_in_the_future_is_rejected():
    # Far beyond the 60s tolerance — a clock step this large is not the
    # oscillation being tolerated, and must still be rejected.
    signer = ClockTolerantTimestampSigner(_SECRET)
    signed = _sign_at(signer, int(time.time()) + 600)

    assert _CLOCK_SKEW_TOLERANCE_SECONDS < 600
    with pytest.raises(itsdangerous.SignatureExpired):
        signer.unsign(signed, max_age=_MAX_AGE)


def test_genuinely_expired_cookie_is_still_rejected():
    # Normal expiry (age > max_age) must be completely unaffected by the
    # backwards-clock tolerance.
    signer = ClockTolerantTimestampSigner(_SECRET)
    signed = _sign_at(signer, int(time.time()) - (_MAX_AGE + 3600))

    with pytest.raises(itsdangerous.SignatureExpired):
        signer.unsign(signed, max_age=_MAX_AGE)


def test_tampered_cookie_still_raises_bad_signature():
    # The security property that must not regress: forging or corrupting a
    # cookie must never be excused by clock tolerance.
    #
    # Flip a byte in the middle of the token rather than the last character:
    # the trailing base64 character of the signature encodes some bits that
    # are discarded on decode, so twiddling *that specific* character can
    # occasionally decode to the same bytes and fail to actually tamper
    # anything — flipping an interior byte always changes the decoded value.
    signer = ClockTolerantTimestampSigner(_SECRET)
    signed = _sign_at(signer, int(time.time()))
    mid = len(signed) // 2
    flipped = b"x" if signed[mid:mid + 1] != b"x" else b"y"
    tampered = signed[:mid] + flipped + signed[mid + 1:]

    with pytest.raises(itsdangerous.BadSignature):
        signer.unsign(tampered, max_age=_MAX_AGE)


def test_wrong_secret_key_still_raises_bad_signature():
    signer = ClockTolerantTimestampSigner(_SECRET)
    signed = _sign_at(signer, int(time.time()))

    other = ClockTolerantTimestampSigner("a-different-secret")
    with pytest.raises(itsdangerous.BadSignature):
        other.unsign(signed, max_age=_MAX_AGE)
