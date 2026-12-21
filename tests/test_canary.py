from __future__ import annotations

from guarded_gateway.canary import HourlyCanaryStore


def test_same_token_within_an_hour_and_across_replicas():
    now = [7200.0 * 10]
    a = HourlyCanaryStore("s", clock=lambda: now[0])
    b = HourlyCanaryStore("s", clock=lambda: now[0])
    t1 = a.issue("app")
    now[0] += 1800
    assert a.issue("app") == t1 == b.issue("app")
    assert t1.startswith("LGR-CANARY-") and len(t1) == len("LGR-CANARY-") + 16


def test_rotates_hourly_and_previous_hour_still_detected():
    now = [3600.0 * 5]
    s = HourlyCanaryStore("s", clock=lambda: now[0])
    old = s.issue("app")
    now[0] += 3600
    new = s.issue("app")
    assert new != old
    fresh_replica = HourlyCanaryStore("s", clock=lambda: now[0])
    assert old in fresh_replica.tokens("app") and new in fresh_replica.tokens("app")


def test_apps_and_secrets_differ():
    s = HourlyCanaryStore("s", clock=lambda: 0.0)
    assert s.issue("a") != s.issue("b")
    assert HourlyCanaryStore("other", clock=lambda: 0.0).issue("a") != s.issue("a")
