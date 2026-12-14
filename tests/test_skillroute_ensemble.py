"""Per-batch finalists, the none-aware gate, the pacing-gated second pass, cascade accept."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "skillroute"))
import skillroute as sr  # noqa: E402

CATALOG = [{"name": f"skill-{i:03d}", "description": f"does thing {i}", "path": f"/x/{i}"}
           for i in range(393)]
TURN = "please wire the sonar display into the render loop carefully"


def fake_ask(hot: dict[str, float], none: float = 0.1, log: list | None = None):
    """`hot` maps skill name -> raw weight; the rest get a tiny weight. Softmax incl. `none`."""
    def ask(state, questions, timeout=0):
        crit = questions["pick"]["criteria"]
        if log is not None:
            log.append([v.split(":")[0] for k, v in crit.items() if k != "none"])
        w = {k: hot.get(v.split(":")[0], 0.001) for k, v in crit.items() if k != "none"}
        w["none"] = none
        tot = sum(w.values())
        return {"pick": {"probabilities": {k: x / tot for k, x in w.items()}}}
    return ask


def test_layouts_are_equal_sized_and_independent_of_input_order():
    rev = list(reversed(CATALOG))
    for layout in (0, 1):
        groups = sr._layout(CATALOG, layout)
        sizes = [len(g) for g in groups]
        assert len(groups) == 4 and max(sizes) - min(sizes) <= 1 and sum(sizes) == 393
        assert groups == sr._layout(rev, layout)
    assert {s["name"] for s in sr._layout(CATALOG, 0)[0]} != {s["name"] for s in sr._layout(CATALOG, 1)[0]}
    assert sr._layout([], 0) == [] or sr._layout([], 0) == [[]]


def test_stage1_takes_top_three_per_batch_and_gates_on_none(monkeypatch):
    # five hot skills spread over the four blocks; none stays small
    hot = {"skill-010": 5.0, "skill-020": 4.0, "skill-030": 3.0, "skill-040": 2.0,
           "skill-150": 5.0, "skill-250": 5.0, "skill-350": 5.0}
    monkeypatch.setattr(sr, "ask", fake_ask(hot))
    ranked, calls = sr.stage1(TURN, CATALOG, 5)
    assert calls == 4
    names = [s["name"] for _, s in ranked.picks]
    # batch 0 holds 010/020/030/040: only its top three survive; the others each keep their one
    assert "skill-040" not in names and {"skill-010", "skill-020", "skill-030"} <= set(names)
    assert {"skill-150", "skill-250", "skill-350"} <= set(names)
    assert ranked.gate > 0.9


def test_gate_is_low_when_none_dominates(monkeypatch):
    monkeypatch.setattr(sr, "ask", fake_ask({}, none=1.0))
    ranked, _ = sr.stage1(TURN, CATALOG, 5)
    assert ranked.gate < 0.5 and not sr.passes_gate(ranked)


def test_passes_gate_is_two_sided():
    def r(best, gate):
        out = sr.Ranked([(best, CATALOG[0])])
        out.gate = gate
        return out
    assert sr.passes_gate(r(0.39, 0.89))            # peaked low in one layout, but none is rejected
    assert sr.passes_gate(r(0.60, 0.50))
    assert not sr.passes_gate(r(0.28, 0.80))        # the "no skill" turns in the replay
    assert not sr.passes_gate(sr.Ranked())
    assert sr.passes_gate([(0.5, CATALOG[0])]) and not sr.passes_gate([(0.3, CATALOG[0])])   # plain list


def test_merge_keeps_best_prior_and_union_of_picks():
    a, b = sr.Ranked([(0.6, CATALOG[0]), (0.2, CATALOG[1])]), sr.Ranked([(0.7, CATALOG[1]), (0.1, CATALOG[2])])
    a.picks, a.gate = list(a)[:1], 0.4
    b.picks, b.gate = list(b)[:1], 0.9
    m = sr.merge_stage1(a, b)
    assert [(p, s["name"]) for p, s in m][:2] == [(0.7, "skill-001"), (0.6, "skill-000")]
    assert {s["name"] for _, s in m.picks} == {"skill-000", "skill-001"} and abs(m.gate - 0.65) < 1e-9


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SKILLROUTE_CACHE_PATH", str(tmp_path / "c.sqlite3"))
    monkeypatch.setenv("SKILLROUTE_PROFILES", str(tmp_path / "none.json"))
    monkeypatch.setenv("SKILLROUTE_ADAPTIVE", "0")
    monkeypatch.setenv("SKILLROUTE_ENSEMBLE", "1")
    log: list = []
    monkeypatch.setattr(sr, "ask", fake_ask({"skill-010": 5.0, "skill-250": 4.0}, log=log))
    monkeypatch.setattr(sr, "stage2", lambda turn, fin, timeout, need=0.5, match=0.5: {
        "needs_skill": 0.9, "matches": sorted(((0.9 - 0.1 * i, s) for i, (_, s) in enumerate(fin)),
                                              key=lambda p: -p[0])})
    return log


def test_second_pass_runs_when_pacing_is_healthy(env):
    r = sr.route(TURN, CATALOG, use_cache=False)
    assert len(env) == 8 and r["status"] == "ok" and r["needs_skill"]


def test_second_pass_skipped_when_spend_is_near_the_pace(env, monkeypatch):
    monkeypatch.setattr(sr, "budget_state", lambda now=None: {"remaining": 2.0, "today": 0.9, "allow_today": 1.0})
    sr.route(TURN, CATALOG, use_cache=False)
    assert len(env) == 4


def test_second_pass_is_off_by_default_and_by_env(env, monkeypatch):
    monkeypatch.delenv("SKILLROUTE_ENSEMBLE")
    sr.route(TURN, CATALOG, use_cache=False)
    assert len(env) == 4
    monkeypatch.setattr(sr, "ENSEMBLE", True)
    env.clear()
    sr.route(TURN, CATALOG, use_cache=False)
    assert len(env) == 8
    monkeypatch.setenv("SKILLROUTE_ENSEMBLE", "0")
    env.clear()
    sr.route(TURN, CATALOG, use_cache=False)
    assert len(env) == 4


def test_failing_second_pass_keeps_the_first(env, monkeypatch):
    real = sr.stage1
    def flaky(turn, skills, timeout, layout=0):
        if layout == 1:
            raise sr.JevTimeout("slow")
        return real(turn, skills, timeout, layout)
    monkeypatch.setattr(sr, "stage1", flaky)
    r = sr.route(TURN, CATALOG, use_cache=False)
    assert r["status"] == "ok" and r["needs_skill"]


def test_merged_gate_is_the_mean():
    a, b = sr.Ranked([(0.1, CATALOG[0])]), sr.Ranked([(0.1, CATALOG[1])])
    a.picks, b.picks, a.gate, b.gate = [], [], 0.5, 0.9
    assert abs(sr.merge_stage1(a, b).gate - 0.7) < 1e-9


def test_stage2_receives_the_union_up_to_the_cap(env, monkeypatch):
    seen = []
    orig = sr.stage2
    monkeypatch.setattr(sr, "stage2", lambda turn, fin, *a, **k: (seen.append(len(fin)), orig(turn, fin, *a, **k))[1])
    sr.route(TURN, CATALOG, use_cache=False)
    assert 2 <= seen[0] <= sr.FINALISTS_MAX


def test_cascade_answer_below_accept_threshold_escalates(tmp_path, monkeypatch):
    monkeypatch.setenv("SKILLROUTE_CACHE_PATH", str(tmp_path / "c.sqlite3"))
    monkeypatch.setenv("SKILLROUTE_PROFILES", str(tmp_path / "none.json"))
    monkeypatch.setenv("SKILLROUTE_SCOPE", "proj-x")
    monkeypatch.setattr(sr, "ENSEMBLE", False)
    calls: list = []
    monkeypatch.setattr(sr, "ask", fake_ask({"skill-010": 5.0, "skill-250": 5.0}, log=calls))
    clock = [1_000_000.0]
    monkeypatch.setattr(sr, "_now", lambda: clock[0])
    level = {"p": 0.9}
    monkeypatch.setattr(sr, "stage2", lambda turn, fin, timeout, need=0.5, match=0.5: {
        "needs_skill": 0.9, "matches": [(level["p"], s) for _, s in fin][:1]})
    for text in ("wire the sonar display into the render loop carefully",     # pin the answer
                 "audit torpedo reload timing against the crew roster")[:sr._pin_uses()]:
        sr.route(text, CATALOG, use_cache=True)
    assert sr.hot_names(sr.project_key(sr.cache_scope(None)), clock[0])
    level["p"] = 0.6                                  # passes MATCH_THRESHOLD, not CASCADE_ACCEPT
    calls.clear()
    r = sr.route("completely different phrasing about hull plating repairs", CATALOG, use_cache=True)
    assert not r.get("cascade") and len(calls) == 1 + 4      # hot-set pass, then the full catalog
    level["p"] = 0.8
    calls.clear()
    assert sr.route("yet another unrelated sentence on bilge pump valves", CATALOG, use_cache=True).get("cascade")
    assert len(calls) == 1


def test_weak_picks_are_not_learned(monkeypatch):
    seen, stored = [], []
    monkeypatch.setattr(sr, "record_use", lambda project, names, now: seen.append(names))
    monkeypatch.setattr(sr, "fuzzy_store", lambda project, turn, names, now: stored.append(names))
    base = {"status": "ok", "source": "jev"}
    sr._learn("p", "turn", dict(base, skills=[{"name": "a", "prob": 0.6}]))
    assert seen == [] and stored == []
    sr._learn("p", "turn", dict(base, skills=[{"name": "a", "prob": 0.8}, {"name": "b", "prob": 0.55}]))
    assert seen == [["a"]] and stored == [["a"]]      # the weak runner-up is dropped


def test_audit_counts_mostly_overlapping_answers_as_agreement():
    def agree(fresh, old):
        f, o = set(fresh), set(old)
        return len(f & o) / max(len(f | o), 1) >= sr.AUDIT_MIN_OVERLAP
    assert agree("a", "ab") and agree("ab", "ab") and not agree("abc", "ade")
