"""Shared monthly Jev budget: hard cap, daily pacing, fail-closed ledger (skillroute + prompt shim)."""
from __future__ import annotations

import io
import json
import sqlite3
import sys
from pathlib import Path

import pytest

VENDOR = Path(__file__).resolve().parent.parent / "vendor" / "skillroute"
sys.path.insert(0, str(VENDOR))
import skillroute as sr  # noqa: E402
from wsl_t3 import prompt_shim  # noqa: E402

DAY = 86400.0
T0 = 1_768_435_200.0          # 2026-01-15 00:00 UTC; mid-month, 17 days left in a 31-day month (local tz +-)
CATALOG = [{"name": f"s{i}", "description": f"s{i} d", "path": f"/x/s{i}"} for i in range(10)]
TURN = "polish the sonar display layout and spacing in the HUD panel"


class Fake:
    def __init__(self):
        self.s1 = 0

    def stage1(self, turn, skills, timeout):
        self.s1 += 1
        return sorted(((0.9 if s["name"] == "s3" else 0.05, s) for s in skills), key=lambda p: -p[0]), 1

    def stage2(self, turn, finalists, timeout, need=0.5, match=0.5):
        return {"needs_skill": 0.9, "matches": sorted(((0.9 if s["name"] == "s3" else 0.0, s) for _, s in finalists),
                                                      key=lambda p: -p[0])}


@pytest.fixture
def env(tmp_path, monkeypatch):
    fake = Fake()
    monkeypatch.setenv("SKILLROUTE_CACHE_PATH", str(tmp_path / "c.sqlite3"))
    monkeypatch.setenv("SKILLROUTE_PROFILES", str(tmp_path / "none.json"))
    monkeypatch.setenv("SKILLROUTE_SCOPE", "/home/u/dev/proj-a")
    monkeypatch.setenv("JEV_BUDGET_PATH", str(tmp_path / "budget.sqlite3"))
    monkeypatch.delenv("JEV_PACING", raising=False)
    monkeypatch.delenv("JEV_MONTHLY_USD", raising=False)
    monkeypatch.delenv("SKILLROUTE_OFFLINE", raising=False)
    monkeypatch.setattr(sr, "stage1", fake.stage1)
    monkeypatch.setattr(sr, "stage2", fake.stage2)
    monkeypatch.setattr(sr, "_now", lambda: T0)
    monkeypatch.setattr(sr, "AUDIT_EVERY", 10**9)
    sr.cache_clear()
    return fake


def test_hard_cap_blocks_every_request_and_is_reported(env):
    sr.budget_record(2.995, T0)                      # within the $0.01 reserve of the $3 cap
    r = sr.route(TURN, CATALOG)
    assert r["degraded"] is True and r["budget"] is True and "monthly budget" in r["reason"]
    assert env.s1 == 0 and r["requests"] == 0


def test_pacing_serves_free_tiers_only_once_todays_allowance_is_spent(env):
    st = sr.budget_state(T0)
    sr.budget_record(st["allow_today"] + 0.001, T0)
    r = sr.route(TURN, CATALOG)
    assert r["degraded"] is True and "pace" in r["reason"] and env.s1 == 0


def test_pacing_rolls_unspent_days_forward(env):
    sr.budget_record(0.01, T0 - DAY)                 # underspent yesterday
    frugal = sr.budget_state(T0)["allow_today"]
    sr.budget_record(0.20, T0 - DAY)                 # ...versus overspent yesterday
    assert frugal > sr.budget_state(T0)["allow_today"]
    assert frugal > (sr.budget_cap() - sr.BUDGET_RESERVE) / 31   # more than an even split


def test_pacing_can_be_disabled_but_the_hard_cap_stays(env, monkeypatch):
    monkeypatch.setenv("JEV_PACING", "0")
    st = sr.budget_state(T0)
    sr.budget_record(st["allow_today"] + 0.05, T0)
    assert sr.route(TURN, CATALOG)["source"] == "jev"
    sr.budget_record(3.0, T0)
    assert sr.route("rebalance torpedo difficulty across missions", CATALOG)["degraded"] is True


def test_saver_mode_still_reuses_near_misses_for_free(env):
    assert sr.route(TURN, CATALOG)["source"] == "jev"
    st = sr.budget_state(T0)
    sr.budget_record(st["allow_today"] + 0.01, T0)
    env.s1 = 0
    r = sr.route("polish the sonar display layout spacing HUD tweak", CATALOG)   # ~0.76 cosine, but saver floor is lower
    assert r["source"] == "fuzzy" and env.s1 == 0 and r["requests"] == 0


def test_degraded_budget_answers_are_never_learned(env):
    sr.budget_record(3.0, T0)
    sr.route(TURN, CATALOG)
    assert sr.hot_names("proj-a", T0) == []
    assert sr.adaptive_stats()["projects"] == {}


def test_unreadable_ledger_fails_closed(env, tmp_path, monkeypatch):
    bad = tmp_path / "bad.sqlite3"
    bad.write_bytes(b"this is not a sqlite database at all" * 50)
    monkeypatch.setenv("JEV_BUDGET_PATH", str(bad))
    ok, why = sr.budget_ok(T0)
    assert ok is False and "unreadable" in why
    assert sr.route(TURN, CATALOG)["degraded"] is True and env.s1 == 0


class _Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


def test_ask_books_reported_cost_and_estimates_when_cost_is_missing(env, monkeypatch):
    monkeypatch.setattr(sr, "api_key", lambda: "k")
    replies = [{"answers": {"q": {}}, "usage": {"cost_details": {"upstream_inference_cost": 0.0007}}},
               {"answers": {"q": {}}, "usage": {}}]
    monkeypatch.setattr(sr.urllib.request, "urlopen", lambda req, timeout=0: _Resp(json.dumps(replies.pop(0)).encode()))
    sr.ask({}, {"q": {}})
    sr.ask({}, {"q": {}})
    assert sr.budget_state(T0)["spent"] == pytest.approx(0.0007 + sr.EST_REQUEST_USD)


def test_ask_refuses_to_send_once_the_cap_is_reached(env, monkeypatch):
    sent = []
    monkeypatch.setattr(sr, "api_key", lambda: "k")
    monkeypatch.setattr(sr.urllib.request, "urlopen", lambda *a, **k: sent.append(1))
    sr.budget_record(3.0, T0)
    with pytest.raises(RuntimeError, match="budget"):
        sr.ask({}, {"q": {}})
    assert sent == []


def test_a_timed_out_request_is_still_booked(env, monkeypatch):
    monkeypatch.setattr(sr, "api_key", lambda: "k")
    def boom(*a, **k): raise TimeoutError("slow")
    monkeypatch.setattr(sr.urllib.request, "urlopen", boom)
    with pytest.raises(sr.JevTimeout):
        sr.ask({}, {"q": {}})
    assert sr.budget_state(T0)["spent"] == pytest.approx(sr.EST_REQUEST_USD)


def test_month_rollover_resets_the_cap(env):
    sr.budget_record(3.0, T0 - 40 * DAY)             # an earlier month
    assert sr.budget_ok(T0)[0] is True


# ── prompt shim shares the same ledger ───────────────────────────────────────

def test_shim_is_blocked_by_spend_recorded_by_skillroute(env):
    sr.budget_record(3.0, T0)
    import time
    sr.budget_record(3.0, time.time())
    ok, why = prompt_shim.budget_ok()
    assert ok is False and why == "monthly_budget"


def test_shim_books_its_own_spend_and_skillroute_sees_it(env):
    import time
    prompt_shim.budget_record(0.0004)
    conn = sqlite3.connect(str(sr.budget_path()))
    assert conn.execute("SELECT source, usd FROM spend").fetchall() == [("prompt-shim", pytest.approx(0.0004))]
    assert sr.budget_state(time.time())["by_source"] == {"prompt-shim": pytest.approx(0.0004)}
