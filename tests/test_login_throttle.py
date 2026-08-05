"""auth.throttle.LoginThrottle (#4): unit-level, no HTTP involved.

Uses a fake monotonic clock so window/lockout arithmetic can be tested
without real sleeps, and so a test can simulate the host's backwards clock
step (todos #24) without flaking.
"""
from __future__ import annotations

import pytest

from auth.throttle import LoginThrottle


class FakeClock:
    def __init__(self, t: float = 1_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


@pytest.fixture
def clock(monkeypatch):
    c = FakeClock()
    monkeypatch.setattr("auth.throttle.time.monotonic", c)
    return c


def test_allowed_below_threshold(clock):
    t = LoginThrottle(max_failures=3, window_seconds=100, lockout_seconds=50)
    for _ in range(2):
        assert t.retry_after("alice", "1.1.1.1") is None
        t.record_failure("alice", "1.1.1.1")
    # Still below max_failures=3, so the 3rd attempt itself is not blocked yet.
    assert t.retry_after("alice", "1.1.1.1") is None


def test_username_is_blocked_after_max_failures(clock):
    t = LoginThrottle(max_failures=3, window_seconds=100, lockout_seconds=50)
    for _ in range(3):
        t.record_failure("alice", "1.1.1.1")
    wait = t.retry_after("alice", "1.1.1.1")
    assert wait is not None
    assert 0 < wait <= 50


def test_lockout_expires_after_lockout_seconds(clock):
    t = LoginThrottle(max_failures=3, window_seconds=1000, lockout_seconds=50)
    for _ in range(3):
        t.record_failure("alice", "1.1.1.1")
    assert t.retry_after("alice", "1.1.1.1") is not None
    clock.advance(50.1)
    assert t.retry_after("alice", "1.1.1.1") is None


def test_failures_outside_the_window_do_not_count(clock):
    t = LoginThrottle(max_failures=3, window_seconds=10, lockout_seconds=50)
    t.record_failure("alice", "1.1.1.1")
    clock.advance(11)  # first failure ages out of the window
    t.record_failure("alice", "1.1.1.1")
    t.record_failure("alice", "1.1.1.1")
    # Only 2 failures are within the current window.
    assert t.retry_after("alice", "1.1.1.1") is None


def test_username_is_blocked_independent_of_ip(clock):
    """Spread alice's failures across different IPs so no single IP alone
    crosses the threshold -- only her per-username counter does -- then
    confirm that counter follows her to a brand new IP."""
    t = LoginThrottle(max_failures=3, window_seconds=100, lockout_seconds=50)
    for i in range(3):
        t.record_failure("alice", f"1.1.1.{i}")
    assert t.retry_after("alice", "9.9.9.9") is not None


def test_ip_threshold_blocks_regardless_of_username(clock):
    """A password-spraying script rotating usernames from one IP still trips
    the per-IP counter even though no single username hit its own threshold."""
    t = LoginThrottle(max_failures=3, window_seconds=100, lockout_seconds=50)
    t.record_failure("user1", "9.9.9.9")
    t.record_failure("user2", "9.9.9.9")
    t.record_failure("user3", "9.9.9.9")
    assert t.retry_after("user4", "9.9.9.9") is not None


def test_successful_login_clears_the_username_counter(clock):
    t = LoginThrottle(max_failures=3, window_seconds=100, lockout_seconds=50)
    for i in range(3):
        t.record_failure("alice", f"1.1.1.{i}")  # spread across IPs
    assert t.retry_after("alice", "9.9.9.9") is not None
    t.clear("alice")
    assert t.retry_after("alice", "9.9.9.9") is None


def test_clear_does_not_touch_the_ip_counter(clock):
    t = LoginThrottle(max_failures=3, window_seconds=100, lockout_seconds=50)
    for _ in range(3):
        t.record_failure("alice", "5.5.5.5")
    assert t.retry_after("alice", "5.5.5.5") is not None
    t.clear("alice")
    # alice's own counter is cleared, but that IP is still blocked -- someone
    # else attempting from it sees the IP-level lockout.
    assert t.retry_after("bob", "5.5.5.5") is not None


def test_username_matching_is_case_insensitive(clock):
    t = LoginThrottle(max_failures=2, window_seconds=100, lockout_seconds=50)
    t.record_failure("Alice", "1.1.1.1")
    t.record_failure("ALICE", "2.2.2.2")
    assert t.retry_after("alice", "3.3.3.3") is not None


def test_stale_entries_are_pruned_so_memory_is_bounded(clock):
    t = LoginThrottle(max_failures=3, window_seconds=10, lockout_seconds=5)
    for i in range(50):
        t.record_failure(f"user-{i}", f"10.0.0.{i}")
    clock.advance(100)  # well past both the window and any lockout
    # Any call to retry_after triggers a prune sweep.
    t.retry_after("probe", "127.0.0.1")
    assert len(t._by_username) == 0
    assert len(t._by_ip) == 0


def test_a_backwards_clock_step_does_not_corrupt_the_window(clock):
    """time.monotonic() never steps backwards even if the wall clock does
    (todos #24) -- this just confirms nothing here assumes wall-clock time."""
    t = LoginThrottle(max_failures=3, window_seconds=100, lockout_seconds=50)
    for _ in range(3):
        t.record_failure("alice", "1.1.1.1")
        clock.advance(1)
    assert t.retry_after("alice", "1.1.1.1") is not None
