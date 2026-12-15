"""Offline tests for the closed-loop shim optimizer: bounded edits, ratchet gate, finalize/staging, packet boundary."""
import json
import re
import shutil

import pytest
import yaml

from wsl_t3 import prompt_shim, safe_temp, shim_opt, shim_review, tokens
from wsl_t3.store import Store

HELD_POS = "zzqx frobnicate the widget"
HELD_NEG = "zzqx frobnicate nothing at all"
HELD_NEGATED = "zzqx do not frobnicate anything"
SECRET = "confidential held-out prompt about the zebra-9981 migration"


def _write_corpus(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


@pytest.fixture
def env(cfg, tmp_path, monkeypatch):
    """Private copy of the live rules + a tiny synthetic corpus, independent of the live regex wording."""
    monkeypatch.setattr(safe_temp, "filesystem", lambda p: "ext4")  # tiny recorded filesystem fixture
    rules = tmp_path / "rules.yaml"
    shutil.copy(prompt_shim.DEFAULT_RULES_PATH, rules)
    monkeypatch.setenv("WSL_T3_SHIM_RULES", str(rules))
    corpus = _write_corpus(tmp_path / "corpus.jsonl", [
        {"id": "a", "intent": "fix_bug", "label": "pos", "split": "held", "text": HELD_POS},
        {"id": "b", "intent": "fix_bug", "label": "neg", "split": "held", "text": HELD_NEG},
        {"id": "c", "intent": "fix_bug", "label": "pos", "split": "held", "text": SECRET},
    ])
    cfg["paths"]["staged_dir"].mkdir(parents=True, exist_ok=True)
    return {"cfg": cfg, "rules": rules, "corpus": corpus, "text": rules.read_text()}


def _baseline_review(env):
    return shim_review.review(env["cfg"], days=1, corpus=env["corpus"])


# ------------------------------------------------------------------ apply_bounded_edits
def test_update_instruction_surgical_preserves_comments():
    text = prompt_shim.DEFAULT_RULES_PATH.read_text()
    new, rep = shim_opt.apply_bounded_edits(text, [
        {"op": "update_instruction", "practice": "prove_it_works", "instruction": "Run the exact check before saying done."}])
    assert rep[0]["status"] == "applied" and rep[0]["reason"] == "surgical"
    assert yaml.safe_load(new)["practices"]["prove_it_works"]["instruction"] == "Run the exact check before saying done."
    assert "# 10x ambition/leverage on design" in new and new.startswith("# Editable Prompt Best-Practices Shim rules.")
    # only the target instruction changed
    old_d, new_d = yaml.safe_load(text), yaml.safe_load(new)
    new_d["practices"]["prove_it_works"]["instruction"] = old_d["practices"]["prove_it_works"]["instruction"]
    assert new_d == old_d


def test_priority_and_enabled_keep_trailing_comment():
    text = prompt_shim.DEFAULT_RULES_PATH.read_text()
    new, rep = shim_opt.apply_bounded_edits(text, [
        {"op": "tune_priority", "practice": "delusional_amplifier", "priority": 70},
        {"op": "toggle_enabled", "practice": "grill_first", "enabled": False}], budget=2)
    assert [r["status"] for r in rep] == ["applied", "applied"]
    d = yaml.safe_load(new)["practices"]
    assert d["delusional_amplifier"]["priority"] == 70 and d["grill_first"]["enabled"] is False
    assert re.search(r"priority: 70\s+# 10x ambition/leverage on design", new)
    assert new.count("\n") == text.count("\n")  # single-line value swaps never move lines


def test_add_opt_out_and_add_pattern_append_in_place():
    text = prompt_shim.DEFAULT_RULES_PATH.read_text()
    new, rep = shim_opt.apply_bounded_edits(text, [
        {"op": "add_opt_out", "practice": "prove_it_works", "pattern": r"\bit's fine\b"},
        {"op": "add_pattern", "intent": "fix_bug", "pattern": r"\bfrobnicate\b"}])
    assert all(r["reason"] == "surgical" for r in rep)
    d = yaml.safe_load(new)
    assert d["practices"]["prove_it_works"]["opt_out_patterns"][-1] == r"\bit's fine\b"
    assert d["intents"]["fix_bug"]["match_patterns"][-1] == r"\bfrobnicate\b"
    assert "# Editable Prompt Best-Practices Shim rules." in new


def test_missing_key_is_inserted_surgically():
    text = "practices:\n  a:\n    title: A\n    instruction: >-\n      old\n  b:\n    title: B\n    instruction: x\n"
    new, rep = shim_opt.apply_bounded_edits(text, [{"op": "add_opt_out", "practice": "a", "pattern": "foo"},
                                                   {"op": "tune_priority", "practice": "b", "priority": 5}], budget=2)
    assert [r["reason"] for r in rep] == ["surgical", "surgical"]
    d = yaml.safe_load(new)["practices"]
    assert d["a"]["opt_out_patterns"] == ["foo"] and d["b"]["priority"] == 5 and d["a"]["instruction"] == "old"


def test_inline_flow_list_falls_back_to_dump():
    text = "# keep?\npractices:\n  a:\n    title: A\n    instruction: x\n    opt_out_patterns: []\n"
    new, rep = shim_opt.apply_bounded_edits(text, [{"op": "add_opt_out", "practice": "a", "pattern": "foo"}])
    assert rep[0]["status"] == "applied" and rep[0]["reason"] == "dump"
    assert yaml.safe_load(new)["practices"]["a"]["opt_out_patterns"] == ["foo"]


def test_budget_clips_valid_edits_but_not_invalid_ones():
    text = prompt_shim.DEFAULT_RULES_PATH.read_text()
    edits = [{"op": "tune_priority", "practice": "grill_first", "priority": 1},
             {"op": "tune_priority", "practice": "grill_first", "priority": 999},      # invalid: free
             {"op": "tune_priority", "practice": "docs_before_api", "priority": 2},
             {"op": "tune_priority", "practice": "pr_evidence", "priority": 3}]        # valid but over budget
    new, rep = shim_opt.apply_bounded_edits(text, edits, budget=2)
    assert [r["status"] for r in rep] == ["applied", "skipped", "applied", "skipped"]
    assert "priority must be" in rep[1]["reason"] and "over edit budget" in rep[3]["reason"]
    d = yaml.safe_load(new)["practices"]
    assert d["grill_first"]["priority"] == 1 and d["pr_evidence"]["priority"] != 3
    same, rep0 = shim_opt.apply_bounded_edits(text, edits, budget=0)
    assert same == text and {r["status"] for r in rep0} == {"skipped"}


@pytest.mark.parametrize("edit,needle", [
    ({"op": "nope"}, "unknown op"),
    ({"op": "update_instruction", "practice": "ghost", "instruction": "x"}, "unknown practice"),
    ({"op": "add_pattern", "intent": "ghost", "pattern": "x"}, "unknown intent"),
    ({"op": "add_pattern", "intent": "fix_bug", "pattern": "("}, "invalid regex"),
    ({"op": "add_opt_out", "practice": "prove_it_works", "pattern": "x*"}, "empty string"),
    ({"op": "add_opt_out", "practice": "prove_it_works", "pattern": "a\nb"}, "single line"),
    ({"op": "update_instruction", "practice": "prove_it_works", "instruction": "word " * 80}, "tokens"),
    ({"op": "update_instruction", "practice": "prove_it_works", "instruction": "Trailing off..."}, "'...'"),
    ({"op": "update_instruction", "practice": "prove_it_works", "instruction": "  "}, "empty"),
    ({"op": "tune_priority", "practice": "prove_it_works", "priority": True}, "priority must be"),
    ({"op": "toggle_enabled", "practice": "prove_it_works", "enabled": "no"}, "bool"),
    ({"op": "toggle_enabled", "practice": "prove_it_works", "enabled": True}, "no-op"),
    ("not-a-dict", "object"),
])
def test_invalid_edits_are_skipped_with_reason(edit, needle):
    text = prompt_shim.DEFAULT_RULES_PATH.read_text()
    new, rep = shim_opt.apply_bounded_edits(text, [edit])
    assert new == text and rep[0]["status"] == "skipped" and needle in rep[0]["reason"]


def test_duplicate_pattern_and_unchanged_instruction_are_noops():
    text = prompt_shim.DEFAULT_RULES_PATH.read_text()
    d = yaml.safe_load(text)
    pat = d["intents"]["fix_bug"]["match_patterns"][0]
    cur = d["practices"]["prove_it_works"]["instruction"]
    _, rep = shim_opt.apply_bounded_edits(text, [
        {"op": "add_pattern", "intent": "fix_bug", "pattern": pat},
        {"op": "update_instruction", "practice": "prove_it_works", "instruction": cur}])
    assert all(r["status"] == "skipped" and "no-op" in r["reason"] for r in rep)


def test_ponytail_levels_untouched_by_instruction_edit():
    text = prompt_shim.DEFAULT_RULES_PATH.read_text()
    new, _ = shim_opt.apply_bounded_edits(text, [
        {"op": "update_instruction", "practice": "ponytail_default", "instruction": "Minimum complete diff."}])
    a, b = yaml.safe_load(text)["practices"]["ponytail_default"], yaml.safe_load(new)["practices"]["ponytail_default"]
    assert a["levels"] == b["levels"] and b["instruction"] == "Minimum complete diff."


def test_non_rules_yaml_raises():
    with pytest.raises(ValueError):
        shim_opt.apply_bounded_edits("- just\n- a list\n", [])


# ------------------------------------------------------------------ parse_edits
def test_parse_edits_shapes():
    one = {"op": "tune_priority", "practice": "grill_first", "priority": 1}
    assert shim_opt.parse_edits(None) == [] and shim_opt.parse_edits("  ") == []
    assert shim_opt.parse_edits([one]) == [one] and shim_opt.parse_edits(one) == [one]
    assert shim_opt.parse_edits({"edits": [one]}) == [one]
    assert shim_opt.parse_edits(json.dumps([one])) == [one]
    assert shim_opt.parse_edits("```json\n" + json.dumps({"edits": [one]}) + "\n```") == [one]
    with pytest.raises(ValueError):
        shim_opt.parse_edits("{not json")
    with pytest.raises(ValueError):
        shim_opt.parse_edits(42)


# ------------------------------------------------------------------ gate_candidate
def test_gate_accepts_strict_f1_improvement(env):
    base = _baseline_review(env)
    assert shim_opt.score(base) == 0.0  # fix_bug misses both held positives
    cand, _ = shim_opt.apply_bounded_edits(env["text"], [
        {"op": "add_pattern", "intent": "fix_bug", "pattern": r"\bfrobnicate\s+the\s+widget\b"}])
    g = shim_opt.gate_candidate(env["cfg"], cand, corpus_path=env["corpus"])
    assert g["accepted"] and g["candidate_score"] > g["baseline_score"] and g["score_delta"] > 0
    assert g["tokens_before"] == g["tokens_after"] and "candidate_review" in g
    assert set(g) >= {"accepted", "reason", "baseline_score", "candidate_score", "score_delta", "tokens_before", "tokens_after"}


def test_gate_rejects_false_positive_increase_even_if_f1_rises(env):
    cand, _ = shim_opt.apply_bounded_edits(env["text"], [
        {"op": "add_pattern", "intent": "fix_bug", "pattern": r"\bfrobnicate\b"}])
    g = shim_opt.gate_candidate(env["cfg"], cand, corpus_path=env["corpus"])
    assert not g["accepted"] and g["score_delta"] > 0 and "false positives 0 -> 1" in g["reason"]


def test_gate_rejects_negated_fired(env):
    _write_corpus(env["corpus"], [
        {"id": "a", "intent": "fix_bug", "label": "pos", "split": "held", "text": HELD_POS},
        {"id": "n", "intent": "fix_bug", "label": "negated", "split": "held", "text": HELD_NEGATED}])
    cand, _ = shim_opt.apply_bounded_edits(env["text"], [{"op": "add_pattern", "intent": "fix_bug", "pattern": r"\bfrobnicate\b"}])
    g = shim_opt.gate_candidate(env["cfg"], cand, corpus_path=env["corpus"])
    assert not g["accepted"] and "negated prompts fire" in g["reason"]


def test_gate_tie_needs_strictly_fewer_tokens(env):
    d = yaml.safe_load(env["text"])
    cur = " ".join(d["practices"]["delusional_amplifier"]["instruction"].split())
    shorter, _ = shim_opt.apply_bounded_edits(env["text"], [
        {"op": "update_instruction", "practice": "delusional_amplifier", "instruction": "Re-aim 10x; lock invariants."}])
    g = shim_opt.gate_candidate(env["cfg"], shorter, corpus_path=env["corpus"])
    assert g["accepted"] and g["score_delta"] == 0 and g["tokens_after"] < g["tokens_before"] and "tie" in g["reason"]
    longer, _ = shim_opt.apply_bounded_edits(env["text"], [
        {"op": "update_instruction", "practice": "delusional_amplifier", "instruction": cur + " Be bold."}])
    g2 = shim_opt.gate_candidate(env["cfg"], longer, corpus_path=env["corpus"])
    assert not g2["accepted"] and g2["tokens_after"] > g2["tokens_before"]  # longer never wins (cap or ratchet)
    same = shim_opt.gate_candidate(env["cfg"], env["text"], corpus_path=env["corpus"])
    assert not same["accepted"] and same["score_delta"] == 0


def test_gate_tie_breaker_can_be_disabled(env):
    env["cfg"]["skillopt"]["tie_breaker"] = "none"
    shorter, _ = shim_opt.apply_bounded_edits(env["text"], [
        {"op": "update_instruction", "practice": "delusional_amplifier", "instruction": "Re-aim 10x."}])
    assert not shim_opt.gate_candidate(env["cfg"], shorter, corpus_path=env["corpus"])["accepted"]


def test_gate_rejects_over_40_token_practice_and_ellipsis(env):
    d = yaml.safe_load(env["text"])
    d["practices"]["prove_it_works"]["instruction"] = "word " * 80
    g = shim_opt.gate_candidate(env["cfg"], yaml.safe_dump(d, sort_keys=False), corpus_path=env["corpus"])
    assert not g["accepted"] and "over 40 tokens: prove_it_works" in g["reason"]
    d = yaml.safe_load(env["text"])
    d["practices"]["prove_it_works"]["instruction"] = "Run it, then keep going..."
    g = shim_opt.gate_candidate(env["cfg"], yaml.safe_dump(d, sort_keys=False), corpus_path=env["corpus"])
    assert not g["accepted"] and "ellipsis" in g["reason"]


def test_gate_rejects_unloadable_candidate(env):
    g = shim_opt.gate_candidate(env["cfg"], "practices: [broken", corpus_path=env["corpus"])
    assert not g["accepted"] and "failed to load" in g["reason"] and g["score_delta"] == 0.0


def test_score_falls_back_to_overall_f1_without_held_rows(env):
    _write_corpus(env["corpus"], [
        {"id": "a", "intent": "fix_bug", "label": "pos", "split": "tune", "text": HELD_POS},
        {"id": "b", "intent": "fix_bug", "label": "pos", "split": "tune", "text": "zzqx frobnicate the gadget"}])
    base = _baseline_review(env)
    assert shim_opt.score(base) == 0.0
    cand, _ = shim_opt.apply_bounded_edits(env["text"], [{"op": "add_pattern", "intent": "fix_bug", "pattern": r"\bfrobnicate\b"}])
    cr = shim_review.review(env["cfg"], days=1, rules_path=_tmp(env, cand), corpus=env["corpus"])
    assert shim_opt.score(cr) == 1.0


def _tmp(env, text):
    p = env["rules"].parent / "cand.yaml"
    p.write_text(text)
    return p


# ------------------------------------------------------------------ finalize
GOOD = [{"op": "add_pattern", "intent": "fix_bug", "pattern": r"\bfrobnicate\s+the\s+widget\b"}]
BAD = [{"op": "add_pattern", "intent": "fix_bug", "pattern": r"\bfrobnicate\b"}]


def test_finalize_accepted_stages_full_proposal(env):
    cfg = env["cfg"]
    r = shim_opt.finalize(cfg, json.dumps(GOOD), corpus_path=env["corpus"], slug="Widget Fix", epoch=3)
    assert r["accepted"] and r["edits_applied"] == 1 and r["slug"] == "shimopt-widget-fix" and r["llm_tokens"] == 0
    d = cfg["paths"]["staged_dir"] / r["staged"].rsplit("/", 1)[1]
    assert d.name.endswith("-shimopt-widget-fix")
    assert sorted(p.name for p in d.iterdir()) == ["audit_meta.json", "edit_apply_report.json", "prompt_practices.yaml", "proposal.md"]
    assert "frobnicate" in yaml.safe_load((d / "prompt_practices.yaml").read_text())["intents"]["fix_bug"]["match_patterns"][-1]
    meta = json.loads((d / "audit_meta.json").read_text())
    assert meta["slug"] == "shimopt-widget-fix" and meta["pillar"] == "shim" and meta["lever"] == "shim"
    assert meta["baseline_score"] < meta["candidate_score"] and meta["created_ts"] > 0
    assert {"pre_health", "pre_win_rate"} <= set(meta)
    assert "wsl-t3 apply shimopt-widget-fix" in (d / "proposal.md").read_text()
    assert json.loads((d / "edit_apply_report.json").read_text())[0]["status"] == "applied"
    runs = Store(cfg).opt_runs(pillar="shim")
    assert len(runs) == 1 and runs[0]["accepted"] == 1 and runs[0]["epoch"] == 3 and runs[0]["edits_applied"] == 1
    assert Store(cfg).rejected_edits(pillar="shim") == []
    # the live rules file is never touched
    assert env["rules"].read_text() == env["text"]


def test_finalize_rejected_records_buffer_and_does_not_stage(env):
    cfg = env["cfg"]
    r = shim_opt.finalize(cfg, BAD, corpus_path=env["corpus"], epoch=2)
    assert not r["accepted"] and r["staged"] is None and "false positives" in r["reason"]
    assert list(cfg["paths"]["staged_dir"].iterdir()) == []
    rej = Store(cfg).rejected_edits(pillar="shim")
    assert len(rej) == 1 and rej[0]["target"] == "fix_bug" and rej[0]["epoch"] == 2
    assert rej[0]["edit"]["op"] == "add_pattern" and rej[0]["score_delta"] > 0 and "false positives" in rej[0]["gate_reason"]
    run = Store(cfg).opt_runs(pillar="shim")[0]
    assert run["accepted"] == 0 and run["target"] == "prompt_practices" and run["report"]["reason"] == r["reason"]


def test_finalize_dry_run_has_no_side_effects(env):
    cfg = env["cfg"]
    ok = shim_opt.finalize(cfg, GOOD, corpus_path=env["corpus"], dry_run=True)
    bad = shim_opt.finalize(cfg, BAD, corpus_path=env["corpus"], dry_run=True)
    assert ok["accepted"] and ok["staged"] is None and not bad["accepted"]
    assert list(cfg["paths"]["staged_dir"].iterdir()) == []
    assert Store(cfg).opt_runs() == [] and Store(cfg).rejected_edits() == []


def test_finalize_unique_staged_dir_per_run(env):
    cfg = env["cfg"]
    a = shim_opt.finalize(cfg, GOOD, corpus_path=env["corpus"], slug="x")
    # second identical run: live rules unchanged, so it is accepted again and must not overwrite the first
    b = shim_opt.finalize(cfg, GOOD, corpus_path=env["corpus"], slug="x")
    assert a["staged"] != b["staged"] and b["slug"] == "shimopt-x-2"


def test_finalize_budget_clips_applied_edits(env):
    cfg = env["cfg"]
    cfg["skillopt"]["edit_budget_shim"] = 1
    edits = GOOD + [{"op": "tune_priority", "practice": "grill_first", "priority": 1}]
    r = shim_opt.finalize(cfg, edits, corpus_path=env["corpus"], dry_run=True)
    assert r["edits_applied"] == 1 and r["report"][1]["status"] == "skipped" and "budget" in r["report"][1]["reason"]


def test_finalize_no_valid_edits_and_bad_json(env):
    cfg = env["cfg"]
    r = shim_opt.finalize(cfg, [{"op": "nope"}], corpus_path=env["corpus"])
    assert not r["accepted"] and r["edits_applied"] == 0 and "no edits applied" in r["reason"] and r["staged"] is None
    assert len(Store(cfg).opt_runs(pillar="shim")) == 1 and Store(cfg).rejected_edits() == []
    bad = shim_opt.finalize(cfg, "{not json", corpus_path=env["corpus"])
    assert not bad["accepted"] and "invalid edits" in bad["reason"] and len(Store(cfg).opt_runs()) == 1


def test_finalize_records_every_applied_edit_on_reject(env):
    cfg = env["cfg"]
    edits = BAD + [{"op": "tune_priority", "practice": "grill_first", "priority": 1}]
    r = shim_opt.finalize(cfg, edits, corpus_path=env["corpus"])
    assert not r["accepted"] and r["edits_applied"] == 2
    assert sorted(e["target"] for e in Store(cfg).rejected_edits(pillar="shim")) == ["fix_bug", "grill_first"]


# ------------------------------------------------------------------ prepare
def test_prepare_packet_budget_and_boundary(env):
    cfg = env["cfg"]
    st = Store(cfg)
    # a rejected edit that (maliciously or accidentally) embeds held-out text must be scrubbed
    st.put_rejected_edit("shim", "fix_bug", {"op": "add_pattern", "intent": "fix_bug", "pattern": SECRET}, -0.1, "fp up")
    pk = shim_opt.prepare(cfg, days=7, corpus_path=env["corpus"])
    assert pk["prepare"] is True and pk["llm_tokens"] == 0 and pk["rejected_edits"] == 1
    assert pk["total"] == tokens.count(pk["system"]) + tokens.count(pk["user"]) <= shim_opt.PACKET_MAX_TOKENS
    blob = pk["system"] + pk["user"]
    for leaked in (SECRET, HELD_POS, HELD_NEG):
        assert leaked not in blob
    assert "[held-out]" in pk["user"] and "REJECTED EDITS" in pk["user"] and "fix_bug" in pk["user"]
    assert "prove_it_works" in pk["user"] and "AT MOST 2 edits" in pk["system"]
    assert pk["review"]["baseline_score"] == 0.0
    json.dumps(pk)  # packet must be JSON-serialisable


def test_prepare_is_hard_capped_at_4000_tokens(env):
    cfg = env["cfg"]
    st = Store(cfg)
    for i in range(15):
        st.put_rejected_edit("shim", f"t{i}", {"op": "add_pattern", "intent": "x", "pattern": "word " * 400}, -0.5, "r " * 300)
    pk = shim_opt.prepare(cfg, corpus_path=env["corpus"])
    assert pk["total"] <= shim_opt.PACKET_MAX_TOKENS and pk["rejected_edits"] == 15


def test_prepare_with_empty_corpus_and_no_rejections(env, tmp_path):
    empty = _write_corpus(tmp_path / "empty.jsonl", [])
    pk = shim_opt.prepare(env["cfg"], corpus_path=empty)
    assert "REJECTED EDITS: none" in pk["user"] and pk["total"] <= shim_opt.PACKET_MAX_TOKENS
