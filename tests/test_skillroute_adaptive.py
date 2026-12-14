"""Hermetic tests for adaptive routing (vendor/skillroute): learned per-project hot set
with decay, Jev cascade over the hot set, fuzzy reuse of near-identical past turns, and
shadow audits of free answers. Jev stage functions are faked; no network, no ~/.agents.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

VENDOR = Path(__file__).resolve().parent.parent / "vendor" / "skillroute"
sys.path.insert(0, str(VENDOR))
import skillroute as sr  # noqa: E402

DAY = 86400.0
SCOPE = "/home/u/dev/proj-a"
CATALOG = [{"name": f"s{i}", "description": f"s{i} desc", "path": f"/x/s{i}/SKILL.md"} for i in range(30)]
BASE = "polish the sonar display layout and spacing in the HUD panel"
NEAR = BASE + " please"
UNRELATED = ["alpha bravo charlie delta echo", "foxtrot golf hotel india juliet",
             "kilo lima mike november oscar", "papa quebec romeo sierra tango",
             "uniform victor whiskey xray yankee", "zulu amber basil cedar dahlia"]


class FakeJev:
    """Stage 1/2 stand-ins. `answer` maps skill name -> match probability."""

    def __init__(self):
        self.s1: list[list[str]] = []
        self.answer: dict[str, float] = {}
        self.fail = False

    def stage1(self, turn, skills, timeout):
        self.s1.append([s["name"] for s in skills])
        ranked = sorted(((self.answer.get(s["name"], 0.05), s) for s in skills),
                        key=lambda p: (-p[0], p[1]["name"]))
        return ranked, 1

    def stage2(self, turn, finalists, timeout, need=0.5, match=0.5):
        if self.fail:
            raise sr.JevTimeout("slow")
        matches = sorted(((self.answer.get(s["name"], 0.0), s) for _, s in finalists),
                         key=lambda p: (-p[0], p[1]["name"]))
        return {"needs_skill": 0.9 if matches and matches[0][0] >= .5 else 0.1, "matches": matches}


@pytest.fixture
def env(tmp_path, monkeypatch):
    jev = FakeJev()
    clock = [1_000_000.0]
    monkeypatch.setenv("SKILLROUTE_CACHE_PATH", str(tmp_path / "c.sqlite3"))
    monkeypatch.setenv("SKILLROUTE_PROFILES", str(tmp_path / "none.json"))
    monkeypatch.setenv("SKILLROUTE_SCOPE", SCOPE)
    monkeypatch.delenv("SKILLROUTE_ADAPTIVE", raising=False)
    monkeypatch.delenv("SKILLROUTE_OFFLINE", raising=False)
    monkeypatch.setattr(sr, "stage1", jev.stage1)
    monkeypatch.setattr(sr, "stage2", jev.stage2)
    monkeypatch.setattr(sr, "_now", lambda: clock[0])
    monkeypatch.setattr(sr, "AUDIT_EVERY", 10**9)   # no audits unless a test asks
    sr.cache_clear()
    jev.clock = clock
    return jev


def route(turn, **kw):
    return sr.route(turn, CATALOG, **kw)


def hot():
    return sr.hot_names(sr.project_key(SCOPE))


def train(jev, name, n=2, start=0):
    """n distinct Jev-confirmed selections of `name` (distinct turns: no fuzzy hit)."""
    jev.answer = {name: 0.9}
    for i in range(n):
        r = route(UNRELATED[start + i])
        assert [s["name"] for s in r["skills"]] == [name]


# ── project key ──────────────────────────────────────────────────────────────

def test_project_key_collapses_worktrees():
    assert sr.project_key("/home/micha/dev/uboat-americanized") == "uboat-americanized"
    assert sr.project_key("/home/micha/.t3/worktrees/uboat-americanized/t3-8027340d") == "uboat-americanized"
    assert sr.project_key("global") == "global"


# ── hot set: pin and evict ───────────────────────────────────────────────────

def test_pinned_after_two_jev_selections_not_one(env):
    train(env, "s1", n=1)
    assert hot() == []
    train(env, "s1", n=1, start=1)
    assert hot() == ["s1"]


def test_evicted_after_seven_idle_days_and_count_restarts(env):
    train(env, "s1", n=2)
    env.clock[0] += 6.9 * DAY
    assert hot() == ["s1"]
    env.clock[0] += 0.2 * DAY
    assert hot() == []
    train(env, "s1", n=1, start=2)          # counter restarted: one use is not a pin
    assert hot() == []


def test_free_hit_refreshes_idle_clock_without_counting(env):
    train(env, "s1", n=2)
    env.clock[0] += 6 * DAY
    route(UNRELATED[0] + " again")          # fuzzy hit: refreshes s1, no new Jev call
    env.clock[0] += 6 * DAY
    assert hot() == ["s1"]


# ── cascade ──────────────────────────────────────────────────────────────────

def test_cascade_asks_jev_over_hot_set_only(env):
    train(env, "s1", n=2)
    env.s1.clear()
    env.answer = {"s1": 0.9}
    r = route("completely different request words here today")
    assert env.s1 == [["s1"]]               # one small batch, never the 30-skill catalog
    assert r["source"] == "jev" and [s["name"] for s in r["skills"]] == ["s1"]


def test_cascade_miss_escalates_to_full_catalog(env):
    train(env, "s1", n=2)
    env.s1.clear()
    env.answer = {"s7": 0.9}                # the right skill is not hot
    r = route("another unrelated request about something else")
    assert env.s1[0] == ["s1"] and len(env.s1[1]) == 30
    assert [s["name"] for s in r["skills"]] == ["s7"]


def test_cascade_is_switched_off_when_it_keeps_missing(env):
    train(env, "s1", n=2)
    for i in range(sr.CASCADE_WARMUP):      # every attempt misses
        env.answer = {f"s{10 + i}": 0.9}
        route(f"miss number {i} with distinct words q{i}x r{i}y t{i}z")
    env.s1.clear()
    env.answer = {"s20": 0.9}
    route("a brand new unrelated turn with fresh vocabulary")
    assert len(env.s1[0]) == 30             # went straight to the full catalog


# ── fuzzy reuse ──────────────────────────────────────────────────────────────

def test_near_identical_turn_reuses_answer_for_free(env):
    env.answer = {"s3": 0.9}
    route(BASE)
    env.s1.clear()
    r = route(NEAR)
    assert env.s1 == [] and r["source"] == "fuzzy" and r["cache"] == "fuzzy"
    assert r["requests"] == 0 and r["cost_usd"] == 0.0
    assert [s["name"] for s in r["skills"]] == ["s3"]


def test_dissimilar_turn_is_not_reused(env):
    env.answer = {"s3": 0.9}
    route(BASE)
    env.s1.clear()
    route("polish the sonar colors")
    assert env.s1


def test_fuzzy_is_per_project(env, monkeypatch):
    env.answer = {"s3": 0.9}
    route(BASE)
    monkeypatch.setenv("SKILLROUTE_SCOPE", "/home/u/dev/proj-b")
    env.s1.clear()
    route(NEAR)
    assert env.s1


def test_worktree_shares_the_project_with_its_main_checkout(env, monkeypatch):
    env.answer = {"s3": 0.9}
    route(BASE)
    monkeypatch.setenv("SKILLROUTE_SCOPE", "/home/u/.t3/worktrees/proj-a/t3-abc")
    env.s1.clear()
    assert route(NEAR)["source"] == "fuzzy"


def test_fuzzy_answer_naming_a_vanished_skill_is_a_miss(env):
    env.answer = {"s3": 0.9}
    route(BASE)
    env.s1.clear()
    r = sr.route(NEAR, [s for s in CATALOG if s["name"] != "s3"])
    assert env.s1 and r["source"] != "fuzzy"


def test_negative_answers_need_a_closer_match(env):
    env.answer = {}                          # Jev says: no skill
    assert route(BASE)["needs_skill"] is False
    a, b = sr._fuzzy_tokens(BASE), sr._fuzzy_tokens("polish the sonar display layout and spacing in the HUD panel again today")
    sim = sr._cos(a, b)
    assert sr.FUZZY_POS <= sim < sr.FUZZY_NEG
    env.s1.clear()
    route("polish the sonar display layout and spacing in the HUD panel again today")
    assert env.s1                            # a positive would have been reused at this similarity
    env.s1.clear()
    assert route(NEAR)["source"] == "fuzzy"


# ── shadow audit ─────────────────────────────────────────────────────────────

def test_audit_agreement_serves_fuzzy_answer_and_costs_one_jev_pass(env, monkeypatch):
    env.answer = {"s3": 0.9}
    route(BASE)
    monkeypatch.setattr(sr, "AUDIT_EVERY", 1)
    env.s1.clear()
    r = route(NEAR)
    assert len(env.s1) == 1 and r["source"] == "fuzzy" and r.get("audited") is True


def test_audit_ignores_weak_picks_the_row_never_stored(env, monkeypatch):
    env.answer = {"s3": 0.9, "s4": 0.65, "s5": 0.64}      # s4/s5 are returned but below CASCADE_ACCEPT
    assert len(route(BASE)["skills"]) == 3
    monkeypatch.setattr(sr, "AUDIT_EVERY", 1)
    r = route(NEAR)
    assert r["source"] == "fuzzy" and r.get("audited") is True      # same answer = agreement, row kept


def test_audit_disagreement_returns_fresh_answer_and_fixes_the_row(env, monkeypatch):
    env.answer = {"s3": 0.9}
    route(BASE)
    monkeypatch.setattr(sr, "AUDIT_EVERY", 1)
    env.answer = {"s4": 0.9}
    r = route(NEAR)
    assert [s["name"] for s in r["skills"]] == ["s4"] and r["cache"] == "audit"
    monkeypatch.setattr(sr, "AUDIT_EVERY", 10**9)
    env.s1.clear()
    assert [s["name"] for s in route(BASE + " again")["skills"]] == ["s4"]   # stale row is gone


def test_repeated_disagreement_switches_fuzzy_reuse_off(env, monkeypatch):
    for i in range(sr.AUDIT_MIN_SAMPLES):
        base = f"tune widget{i} flange{i} bracket{i} gasket{i} sleeve{i}"
        env.answer = {"s3": 0.9}
        route(base)
        monkeypatch.setattr(sr, "AUDIT_EVERY", 1)
        env.answer = {"s4": 0.9}
        route(base + " now")
        monkeypatch.setattr(sr, "AUDIT_EVERY", 10**9)
    env.answer = {"s5": 0.9}
    route("tune gizmo flange bracket gasket sleeve")     # would hit a row if reuse were on
    env.s1.clear()
    route("tune gizmo flange bracket gasket sleeve now")
    assert env.s1                                         # reuse is off: Jev answers


# ── safety: what is never learned ────────────────────────────────────────────

def test_degraded_answers_are_never_learned(env):
    env.answer = {"s3": 0.9}
    env.fail = True
    assert route(BASE)["degraded"] is True
    env.fail = False
    env.s1.clear()
    route(NEAR)
    assert env.s1 and hot() == []


def test_kill_switch_and_no_cache_bypass_learning(env, monkeypatch):
    env.answer = {"s1": 0.9}
    for i in range(3):
        route(UNRELATED[i], use_cache=False)
    assert hot() == []
    monkeypatch.setenv("SKILLROUTE_ADAPTIVE", "0")
    for i in range(3):
        route(UNRELATED[i] + " x")
    assert hot() == []


def test_clear_cache_forgets_everything_learned(env):
    train(env, "s1", n=2)
    route(BASE)
    sr.cache_clear()
    assert hot() == []
    env.s1.clear()
    route(NEAR)
    assert env.s1


def test_adaptive_stats_reports_hot_sets(env):
    train(env, "s1", n=2)
    stats = sr.adaptive_stats()
    assert stats["projects"]["proj-a"]["hot"] == ["s1"]
