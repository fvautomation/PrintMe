"""In-process login throttling.

Kept out of auth/router.py so the failure-counting logic is testable without
going through HTTP at all — see tests/test_login_throttle.py.

Failures are tracked per *username* and per *client IP* independently; either
one crossing its threshold blocks that key, so a single username can't be
locked out by traffic aimed at a different account from the same IP, and vice
versa. This is a single-process app, so a plain in-memory dict is sufficient
— nothing here needs to survive a restart or be shared across workers.

Uses `time.monotonic()`, never wall-clock time: this host's clock steps
backwards by roughly 25 seconds from time to time (see todos #24 and
auth/session.py), which would corrupt a wall-clock window — a burst of
failures could look like they happened seconds apart, or vice versa.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

# 5 wrong passwords in a 15-minute window trigger a lockout; the lockout
# itself lasts a few minutes. Loose enough that a legitimate user fumbling
# their password a few times isn't punished, tight enough to blunt a rapid
# password-guessing script.
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 15 * 60
LOCKOUT_SECONDS = 5 * 60


@dataclass
class _Counter:
    """Failure timestamps for one key (a username or an IP), plus whether
    that key is currently locked out."""

    failures: list[float] = field(default_factory=list)
    blocked_until: float | None = None

    def is_blocked(self, now: float) -> float | None:
        """Return remaining lockout seconds, or None if not blocked."""
        if self.blocked_until is not None and self.blocked_until > now:
            return self.blocked_until - now
        return None

    def is_stale(self, now: float, window: float) -> bool:
        """True once this counter has nothing left worth remembering, so it
        can be pruned instead of growing the store forever."""
        if self.blocked_until is not None and self.blocked_until > now:
            return False
        return not self.failures or (now - self.failures[-1]) > window


class LoginThrottle:
    """Tracks login failures per-username and per-IP and decides whether a
    given attempt should be blocked."""

    def __init__(self, max_failures: int = MAX_FAILURES,
                 window_seconds: float = FAILURE_WINDOW_SECONDS,
                 lockout_seconds: float = LOCKOUT_SECONDS) -> None:
        self._max_failures = max_failures
        self._window_seconds = window_seconds
        self._lockout_seconds = lockout_seconds
        self._by_username: dict[str, _Counter] = {}
        self._by_ip: dict[str, _Counter] = {}

    def retry_after(self, username: str, ip: str) -> float | None:
        """Seconds until this (username, ip) pair may attempt to log in
        again, or None if it's allowed right now.

        Checked BEFORE verifying the password, so a blocked attempt never
        touches the password hasher.
        """
        now = time.monotonic()
        self._prune(now)
        waits = [
            w for w in (
                self._peek(self._by_username, username.lower(), now),
                self._peek(self._by_ip, ip, now),
            ) if w is not None
        ]
        return max(waits) if waits else None

    def record_failure(self, username: str, ip: str) -> None:
        """Register one more wrong-password attempt against both keys."""
        now = time.monotonic()
        self._record(self._by_username, username.lower(), now)
        self._record(self._by_ip, ip, now)

    def clear(self, username: str) -> None:
        """A successful login resets that username's failure count.

        Deliberately does NOT touch the IP counter — other accounts sharing
        that IP (e.g. behind the same NAT/proxy) shouldn't have their
        throttling state wiped by an unrelated successful login.
        """
        self._by_username.pop(username.lower(), None)

    def reset(self) -> None:
        """Wipe all state. Test-only — production never needs this."""
        self._by_username.clear()
        self._by_ip.clear()

    @staticmethod
    def _peek(store: dict[str, _Counter], key: str, now: float) -> float | None:
        counter = store.get(key)
        return counter.is_blocked(now) if counter else None

    def _record(self, store: dict[str, _Counter], key: str, now: float) -> None:
        counter = store.setdefault(key, _Counter())
        counter.failures.append(now)
        counter.failures = [
            t for t in counter.failures if now - t <= self._window_seconds
        ]
        if len(counter.failures) >= self._max_failures:
            counter.blocked_until = now + self._lockout_seconds

    def _prune(self, now: float) -> None:
        """Drop counters with nothing left to say, so memory use is bounded
        by recently-active keys, not by every username/IP ever seen."""
        for store in (self._by_username, self._by_ip):
            stale = [k for k, c in store.items()
                     if c.is_stale(now, self._window_seconds)]
            for k in stale:
                del store[k]


# Process-wide singleton — a single-process app needs exactly one of these.
throttle = LoginThrottle()
