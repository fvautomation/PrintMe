"""Session cookie signing that survives a host clock stepping backwards.

`SessionMiddleware` (Starlette) verifies each cookie with an
`itsdangerous.TimestampSigner`, which rejects *any* negative signature age
(`age < 0`) as expired. That is correct when the wall clock only moves
forward, but this deployment's host clock oscillates against monotonic by
up to ~25s (see todos #24) — a cookie signed moments ago can be verified
an instant later with a negative age purely because the clock stepped
backwards in between, not because anything is actually wrong with it. The
upstream behaviour then logs a perfectly valid session out.

`ClockTolerantTimestampSigner` keeps every other check (bad signature,
genuine expiry) exactly as itsdangerous defines it, and only widens the
negative-age tolerance to `_CLOCK_SKEW_TOLERANCE_SECONDS`.
"""
from __future__ import annotations

import itsdangerous
from starlette.middleware.sessions import SessionMiddleware

# How far backwards the signing timestamp is allowed to appear to be, in
# seconds, before we still treat it as expired. Sized for the ~25s clock
# oscillation measured on this host (todos #24) with headroom, not for
# long-lived clock drift — a cookie that is *actually* stale still expires
# via the normal `max_age` check below.
_CLOCK_SKEW_TOLERANCE_SECONDS = 60


class ClockTolerantTimestampSigner(itsdangerous.TimestampSigner):
    """TimestampSigner that tolerates a bounded backwards clock step.

    Delegates entirely to the upstream signature check (a tampered or
    wrongly-signed cookie still raises `BadSignature`/`BadTimeSignature`)
    and only replaces the age arithmetic: expiry (`age > max_age`) is
    unchanged, but `age < 0` is only treated as expired once it exceeds
    `_CLOCK_SKEW_TOLERANCE_SECONDS`, rather than at zero.
    """

    def unsign(self, signed_value, max_age=None, return_timestamp=False):
        # max_age=None makes the parent verify the signature and skip both
        # the expiry and negative-age checks — exactly the bits we want to
        # recompute ourselves below.
        value, timestamp = super().unsign(signed_value, max_age=None,
                                          return_timestamp=True)

        if max_age is not None:
            age = self.get_timestamp() - int(timestamp.timestamp())

            if age > max_age:
                raise itsdangerous.SignatureExpired(
                    f"Signature age {age} > {max_age} seconds",
                    payload=value,
                    date_signed=timestamp,
                )
            if age < -_CLOCK_SKEW_TOLERANCE_SECONDS:
                raise itsdangerous.SignatureExpired(
                    f"Signature age {age} < -{_CLOCK_SKEW_TOLERANCE_SECONDS} "
                    "seconds",
                    payload=value,
                    date_signed=timestamp,
                )

        if return_timestamp:
            return value, timestamp
        return value


class ClockTolerantSessionMiddleware(SessionMiddleware):
    """SessionMiddleware whose signer tolerates a bounded backwards clock step.

    Starlette's `SessionMiddleware.__init__` builds a plain
    `itsdangerous.TimestampSigner`; swap it for `ClockTolerantTimestampSigner`
    after the parent constructor runs so every other option (max_age,
    cookie name, security flags, ...) is handled exactly as upstream does.
    """

    def __init__(self, app, secret_key, **kwargs) -> None:
        super().__init__(app, secret_key, **kwargs)
        self.signer = ClockTolerantTimestampSigner(str(secret_key))
