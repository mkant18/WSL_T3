"""Hermetic tests for the deterministic per-project profile layer (vendor/skillroute).

A matching profile rule answers a turn with pinned skills: source "profile", zero
requests, zero cost, no Jev call. No match falls through to the normal pipeline.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

VENDOR = Path(__file__).resolve().parent.parent / "vendor" / "skillroute"
sys.path.insert(0, str(VENDOR))
import skillroute as sr  # noqa: E402

PROJECT = "/home/u/dev/uboat-americanized"
CATALOG = [{"name": n, "description": f"{n} desc", "path": f"/x/{n}/SKILL.md"}
           for n in ("impeccable", "design-taste-frontend", "game-developer",
                     "craft-game-floors", "unity", "other")]

PROFILES = {"profiles": [{
    "name": "uboat",
    "match": ["uboat-americanized"],
    "top_k": 4,
    "rules": [
        {"id": "look", "when": ["hud", "polish", "redesign", "look and feel"],
         "skills": ["impeccable", "design-taste-frontend"]},
        {"id": "game", "when": ["gameplay", "balance", "mechanic"],
         "skills": ["game-developer", "craft-game-floors", "ghost-skill"]},
    ],
}]}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(PROFILES))
    monkeypatch.setenv("SKILLROUTE_PROFILES", str(path))
    monkeypatch.setenv("SKILLROUTE_CACHE_PATH", str(tmp_path / "cache.sqlite3"))
    monkeypatch.setenv("SKILLROUTE_SCOPE", PROJECT)
    monkeypatch.delenv("SKILLROUTE_OFFLINE", raising=False)
    sr.cache_clear()
    return path


def route(turn, **kw):
    # A Jev call in these tests is a failure: the profile layer must answer first.
    with mock.patch.object(sr, "ask", side_effect=AssertionError("Jev was called")):
        return sr.route(turn, CATALOG, **kw)


def test_rule_hit_is_free_and_pinned():
    r = route("polish the sonar HUD")
    assert r["source"] == "profile" and r["needs_skill"] is True
    assert [s["name"] for s in r["skills"]] == ["impeccable", "design-taste-frontend"]
    assert r["requests"] == 0 and r["cost_usd"] == 0.0 and r["cache"] == "profile"
    assert r["skills"][0]["path"] == "/x/impeccable/SKILL.md"


def test_multiple_rules_union_in_rule_order_and_unknown_skill_dropped():
    r = route("redesign the HUD and rebalance gameplay")
    assert [s["name"] for s in r["skills"]] == [
        "impeccable", "design-taste-frontend", "game-developer", "craft-game-floors"]


def test_top_k_caps_profile_result():
    assert len(route("redesign the HUD and rebalance gameplay", top_k=2)["skills"]) == 2


def test_phrase_and_word_prefix_matching():
    assert route("the look and feel is off")["source"] == "profile"
    assert route("polished result please")["source"] == "profile"      # prefix of "polish"
    assert route("Gameplay loop review")["source"] == "profile"        # case-insensitive


def test_keyword_inside_a_word_does_not_match(monkeypatch):
    # "hud" must not fire on "shudder"; falls through to Jev, which we stub.
    with mock.patch.object(sr, "ask", side_effect=RuntimeError("jev down")):
        r = sr.route("shudder", CATALOG)
    assert r["source"] != "profile"


def test_other_project_is_untouched(monkeypatch):
    monkeypatch.setenv("SKILLROUTE_SCOPE", "/home/u/dev/other")
    monkeypatch.chdir("/")
    with mock.patch.object(sr, "ask", side_effect=RuntimeError("jev down")):
        r = sr.route("polish the HUD", CATALOG)
    assert r["source"] != "profile"


def test_cwd_matches_when_scope_is_global(monkeypatch, tmp_path):
    proj = tmp_path / "uboat-americanized" / "mods"
    proj.mkdir(parents=True)
    monkeypatch.delenv("SKILLROUTE_SCOPE", raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(proj)
    assert route("polish the HUD")["source"] == "profile"


def test_no_rule_match_falls_through_to_jev():
    with mock.patch.object(sr, "ask", side_effect=RuntimeError("jev down")) as ask:
        r = sr.route("fix the failing deploy script", CATALOG)
    assert ask.called and r["source"] != "profile"


def test_no_cache_bypasses_profiles():
    with mock.patch.object(sr, "ask", side_effect=RuntimeError("jev down")) as ask:
        r = sr.route("polish the HUD", CATALOG, use_cache=False)
    assert ask.called and r["source"] != "profile"


def test_missing_or_corrupt_profiles_file_is_a_miss(isolated):
    isolated.write_text("{not json")
    with mock.patch.object(sr, "ask", side_effect=RuntimeError("jev down")):
        assert sr.route("polish the HUD", CATALOG)["source"] != "profile"
    isolated.unlink()
    with mock.patch.object(sr, "ask", side_effect=RuntimeError("jev down")):
        assert sr.route("polish the HUD", CATALOG)["source"] != "profile"


def test_edit_to_profiles_file_is_picked_up(isolated):
    assert route("polish the HUD")["source"] == "profile"
    data = json.loads(isolated.read_text())
    data["profiles"][0]["rules"][0]["when"] = ["zzz"]
    isolated.write_text(json.dumps(data))
    import os
    os.utime(isolated, (1, 1))   # force a distinct mtime even on coarse clocks
    with mock.patch.object(sr, "ask", side_effect=RuntimeError("jev down")):
        assert sr.route("polish the HUD", CATALOG)["source"] != "profile"


def test_profile_check_reports_unresolved_skills():
    report = sr.profile_check(CATALOG)
    assert report["profiles"] == 1
    assert report["unresolved"] == {"uboat": ["ghost-skill"]}
