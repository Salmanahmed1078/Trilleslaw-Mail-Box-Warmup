import datetime as dt
import random

from warmup import config, content
from warmup.__main__ import main
from warmup.runner import spread_times
from warmup.schedule import target_range, week_number

CFG = config.load()


def test_calendar_and_shift():
    assert target_range(CFG, dt.date(2026, 11, 12)) == (5, 10)
    assert target_range(CFG, dt.date(2026, 11, 19)) == (10, 15)
    assert target_range(CFG, dt.date(2026, 11, 23)) == (15, 25)  # Week 3 pulled forward to Mon 23 Nov
    assert target_range(CFG, dt.date(2026, 11, 30)) == (25, 35)
    assert target_range(CFG, dt.date(2026, 12, 10)) == (25, 35)
    assert target_range(CFG, dt.date(2026, 11, 14)) == (0, 0)  # Saturday
    original_start = CFG.start_date
    CFG.start_date = dt.date(2026, 11, 16)
    try:
        assert week_number(CFG, dt.date(2026, 11, 23)) == 2
        assert target_range(CFG, dt.date(2026, 11, 13)) == (0, 0)
    finally:
        CFG.start_date = original_start


def test_spread_times_gaps_and_hours():
    start, end = CFG.at(dt.date(2026, 11, 12), dt.time(9)), CFG.at(dt.date(2026, 11, 12), dt.time(16, 15))
    for seed in range(20):
        times = spread_times(50, start, end, [5, 15], random.Random(seed))
        assert all(start <= t <= end for t in times)
        assert all((b - a).total_seconds() >= 5 * 60 - 1 for a, b in zip(times, times[1:]))


def test_pool_is_clean_and_signed():
    pool = content.load_pool()
    assert len(pool["templates"]) >= 40
    a, b = CFG.inboxes["awais"], CFG.inboxes["salman"]
    email, values = content.render_email(CFG, pool, pool["templates"][0], a, b, random.Random(1))
    assert email.body.rstrip().endswith("St. Petersburg, FL 33702")
    assert f"{a.title}, Trilles Law" in email.body
    assert main(["check"]) == 0


def test_simulation_respects_caps_and_no_repeats(capsys):
    import csv
    main(["simulate", "--days", "15", "--seed", "3"])
    rows = list(csv.DictReader(open(CFG.data_dir / "sim" / "daily.csv")))
    for r in rows:
        lo, hi = target_range(CFG, dt.date.fromisoformat(r["date"]))
        assert int(r["sent"]) + int(r["replied"]) <= min(hi, CFG.hard_daily_cap)
    acts = list(csv.DictReader(open(CFG.data_dir / "sim" / "actions.csv")))
    sends = [(a["inbox"], a["subject"].lower()) for a in acts if a["action"] == "send" and a["status"] == "ok"]
    assert len(sends) == len(set(sends))  # 15 days < 14-day window + weekends: no subject repeats at all
    assert any(a["action"] == "reply" for a in acts)


def test_bounce_stops_everything(capsys):
    main(["simulate", "--days", "2", "--bounce", "salman"])
    out = capsys.readouterr().out
    assert "ALERT" in out and "stopped by alert" in out


def test_week_filter_and_pi_content():
    pool = content.load_pool()
    a, b = CFG.inboxes["awais"], CFG.inboxes["salman"]
    for week, outreach_allowed in ((1, False), (2, True)):
        seen = set()
        for seed in range(300):
            email, _ = content.pick_email(CFG, pool, a, b, random.Random(seed), set(), [], 2, week)
            seen.add(email.template_id)
        assert any(t.startswith("out-") for t in seen) == outreach_allowed
        assert not any(t in seen for t in ("tracker-weekly", "admin-training"))  # parked generic pool
    for tpl in pool["templates"]:
        if tpl.get("min_week", 1) < 99:
            email, _ = content.render_email(CFG, pool, tpl, a, b, random.Random(3))
            assert 2 <= content.sentence_count(email.body.split("\n\n")[1]) <= 5, tpl["id"]
            assert "Trilles LLC" not in email.body
            for r in tpl["replies"]:
                content.check_clean(r.format(first="Sam", day="Friday", firm="X", n="two", time="10:00", tool="Slack", matter="m"))


def _fake_google(monkeypatch):
    """Stub googleapiclient.errors.HttpError so the retry logic is testable without the library."""
    import sys
    import types

    class FakeResp:
        def __init__(self, status):
            self.status = status

    class FakeHttpError(Exception):
        def __init__(self, status):
            super().__init__(f"http {status}")
            self.resp = FakeResp(status)

    pkg = types.ModuleType("googleapiclient")
    errors = types.ModuleType("googleapiclient.errors")
    errors.HttpError = FakeHttpError
    pkg.errors = errors
    monkeypatch.setitem(sys.modules, "googleapiclient", pkg)
    monkeypatch.setitem(sys.modules, "googleapiclient.errors", errors)
    return FakeHttpError


def _client_with(outcomes, monkeypatch):
    """GmailClient whose requests fail/succeed according to `outcomes` (exception or value)."""
    import time

    from warmup.gmail import GmailClient

    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    calls = []

    class Req:
        def execute(self):
            calls.append(1)
            out = outcomes[len(calls) - 1]
            if isinstance(out, Exception):
                raise out
            return out

    client = GmailClient.__new__(GmailClient)
    client.svc = object()
    client._build = lambda: object()
    return client, (lambda svc: Req()), calls, sleeps


def test_gmail_retries_transient_5xx(monkeypatch):
    import pytest

    err = _fake_google(monkeypatch)
    # 503 then 500 then success: retried with backoff 2s, 4s
    client, make, calls, sleeps = _client_with([err(503), err(500), {"ok": 1}], monkeypatch)
    assert client._run(make) == {"ok": 1}
    assert len(calls) == 3 and sleeps == [2, 4]
    # 429 is retried too
    client, make, calls, sleeps = _client_with([err(429), {"ok": 2}], monkeypatch)
    assert client._run(make) == {"ok": 2} and len(calls) == 2
    # persistent 503: gives up after 5 attempts and raises
    client, make, calls, sleeps = _client_with([err(503)] * 5, monkeypatch)
    with pytest.raises(err):
        client._run(make)
    assert len(calls) == 5 and sleeps == [2, 4, 8, 16]
    # non-transient errors (401/403/404) are raised immediately
    client, make, calls, sleeps = _client_with([err(403), {"ok": 3}], monkeypatch)
    with pytest.raises(err):
        client._run(make)
    assert len(calls) == 1 and sleeps == []
