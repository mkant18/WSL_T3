"""Hermetic tests for the quality levers: explicit-only gating, 8 stage-2 finalists, and the
route -> load feedback log. Jev stage functions are faked; no network, no ~/.agents.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

VENDOR = Path(__file__).resolve().parent.parent / "vendor" / "skillroute"
sys.path.insert(0, str(VENDOR))
import skillroute as sr  # noqa: E402

CATALOG = [{"name": f"skill-{i}", "description": f"skill {i} does a thing", "path": f"/x/{i}/SKILL.md"}
           for i in range(12)]
CATALOG += [{"name": "architect", "description": "design", "path": "/x/a", "explicit_only": True},
            {"name": "fable-orchestrator", "description": "orch", "path": "/x/f", "explicit_only": True},
            {"name": "how", "description": "explain", "path": "/x/h", "explicit_only": True}]
TURN = "please wire the sonar display into the render loop carefully"


@pytest.fixture
def seen(tmp_path, monkeypatch):
    monkeypatch.setenv("SKILLROUTE_CACHE_PATH", str(tmp_path / "c.sqlite3"))
    monkeypatch.setenv("SKILLROUTE_PROFILES", str(tmp_path / "none.json"))
    monkeypatch.setenv("SKILLROUTE_ADAPTIVE", "0")
    monkeypatch.delenv("SKILLROUTE_INCLUDE_EXPLICIT", raising=False)
    log = {"s1": [], "s2": []}

    def stage1(turn, skills, timeout):
        log["s1"].append([s["name"] for s in skills])
        return [(0.9 - i * 0.05, s) for i, s in enumerate(skills)], 1

    def stage2(turn, finalists, timeout, need=0.5, match=0.5):
        log["s2"].append([s["name"] for _, s in finalists])
        return {"needs_skill": 0.9, "matches": [(0.9, finalists[0][1])]}

    monkeypatch.setattr(sr, "stage1", stage1)
    monkeypatch.setattr(sr, "stage2", stage2)
    return log


def test_explicit_only_skills_stay_out_of_stage_one_unless_named(seen):
    sr.route(TURN, CATALOG, use_cache=False)
    assert "architect" not in seen["s1"][0] and "fable-orchestrator" not in seen["s1"][0]
    assert len(seen["s1"][0]) == 12


@pytest.mark.parametrize("turn, name", [
    ("run /architect on this", "architect"),
    ("use fable-orchestrator for the plan", "fable-orchestrator"),
    ("Fable-Orchestrator please", "fable-orchestrator"),
])
def test_naming_an_explicit_skill_brings_it_in(seen, turn, name):
    sr.route(turn, CATALOG, use_cache=False)
    assert name in seen["s1"][0]


def test_short_common_names_need_the_slash(seen):
    sr.route("show me how the sonar render loop works", CATALOG, use_cache=False)
    assert "how" not in seen["s1"][0]
    sr.route("run /how on the sonar render loop", CATALOG, use_cache=False)
    assert "how" in seen["s1"][1]


def test_hyphenated_name_is_not_matched_inside_a_longer_word(seen):
    sr.route("my fable-orchestrators-extra thing", CATALOG, use_cache=False)
    assert "fable-orchestrator" not in seen["s1"][0]


def test_env_restores_old_behaviour(seen, monkeypatch):
    monkeypatch.setenv("SKILLROUTE_INCLUDE_EXPLICIT", "1")
    sr.route(TURN, CATALOG, use_cache=False)
    assert "architect" in seen["s1"][0]


def test_stage_two_judges_eight_finalists(seen):
    sr.route(TURN, CATALOG, use_cache=False)
    assert sr.FINALISTS == 8 and len(seen["s2"][0]) == 8


# ── feedback log ────────────────────────────────────────────────────────────

def test_feedback_follow_rate_counts_loads_after_a_route(tmp_path, monkeypatch):
    monkeypatch.setenv("SKILLROUTE_FEEDBACK_PATH", str(tmp_path / "f.jsonl"))
    sr.feedback_log("route", now=100.0, project="p", turn="t1", skills=["a", "b"], degraded=False)
    sr.feedback_log("load", now=130.0, name="a")
    sr.feedback_log("route", now=200.0, project="p", turn="t2", skills=["c"], degraded=False)
    sr.feedback_log("route", now=300.0, project="p", turn="t3", skills=["d"], degraded=True)
    sr.feedback_log("load", now=5000.0, name="c")                    # far too late to count
    rep = sr.feedback_report()
    assert rep["routes_with_skills"] == 2 and rep["followed"] == 1 and rep["follow_rate"] == 0.5
    assert rep["skills"]["a"] == {"routed": 1, "loaded": 1}
    assert rep["skills"]["c"] == {"routed": 1, "loaded": 0}


def test_feedback_clips_the_turn_and_never_raises(tmp_path, monkeypatch):
    path = tmp_path / "f.jsonl"
    monkeypatch.setenv("SKILLROUTE_FEEDBACK_PATH", str(path))
    sr.feedback_log("route", turn="x " * 500, skills=[])
    assert len(json.loads(path.read_text())["turn"]) <= sr.FEEDBACK_TURN_CHARS
    monkeypatch.setenv("SKILLROUTE_FEEDBACK_PATH", str(tmp_path / "f.jsonl" / "nope" / "x.jsonl"))
    sr.feedback_log("route", turn="t")                                 # parent is a file: swallowed


def test_feedback_can_be_switched_off(tmp_path, monkeypatch):
    path = tmp_path / "f.jsonl"
    monkeypatch.setenv("SKILLROUTE_FEEDBACK_PATH", str(path))
    monkeypatch.setenv("SKILLROUTE_FEEDBACK", "0")
    sr.feedback_log("route", turn="t")
    assert not path.exists()


def test_feedback_file_is_trimmed_at_the_cap(tmp_path, monkeypatch):
    path = tmp_path / "f.jsonl"
    monkeypatch.setenv("SKILLROUTE_FEEDBACK_PATH", str(path))
    monkeypatch.setattr(sr, "FEEDBACK_MAX_BYTES", 2000)
    for i in range(200):
        sr.feedback_log("load", now=float(i), name=f"n{i}")
    assert path.stat().st_size < 4000
    assert json.loads(path.read_text().splitlines()[-1])["name"] == "n199"


def test_report_on_missing_or_corrupt_file(tmp_path, monkeypatch):
    path = tmp_path / "f.jsonl"
    monkeypatch.setenv("SKILLROUTE_FEEDBACK_PATH", str(path))
    assert sr.feedback_report()["follow_rate"] is None
    path.write_text("not json\n{\"event\": \"load\", \"ts\": 1, \"name\": \"a\"}\n")
    assert sr.feedback_report()["loads"] == 1
