"""Budget + fixture-privacy gates for the prompt shim (shim-expansion).

Copy to tests/ together with fixtures/shim_corpus.jsonl -> fixtures/shim_corpus/shim_corpus.jsonl.
"""
import copy
import json
import re
import shutil
from pathlib import Path

import pytest
import yaml

from wsl_t3 import prompt_shim, shim_review, tokens

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "fixtures" / "shim_corpus" / "shim_corpus.jsonl"
PRACTICE_MAX = 40


def _rows():
    return [json.loads(l) for l in CORPUS.read_text().splitlines() if l.strip()]


def test_each_practice_instruction_within_budget():
    rules = prompt_shim.load_rules()
    over = {k: tokens.count(p["instruction"]) for k, p in rules["practices"].items() if tokens.count(p["instruction"]) > PRACTICE_MAX}
    assert not over, over


def test_worst_case_injection_within_total_budget():
    rules = prompt_shim.load_rules()
    every = [dict(p, id=k) for k, p in rules["practices"].items() if p.get("enabled", True)]
    text = prompt_shim.render_injection(list(rules["intents"]), every, rules["max_injected_tokens"])
    assert tokens.count(text) <= rules["max_injected_tokens"]


def test_untrimmed_union_and_rendered_worst_case_within_cap():
    rules = prompt_shim.load_rules()
    every = [dict(p, id=k) for k, p in rules["practices"].items() if p.get("enabled", True)]
    intents = list(rules["intents"])
    untrimmed = tokens.count(prompt_shim.render_injection(intents, every, 10**6))
    assert untrimmed <= rules["max_injected_tokens"], untrimmed
    rendered = prompt_shim.render_injection(intents, every, rules["max_injected_tokens"])
    assert tokens.count(rendered) <= rules["max_injected_tokens"]


def test_priority_packing_keeps_higher_priority_whole_and_drops_lower_whole():
    intents = ["create_plan"]
    hi = {"id": "hi", "priority": 90, "title": "High", "instruction": "Keep this sentence whole for sure."}
    mid = {"id": "mid", "priority": 60, "title": "Mid", "instruction": "Middle sentence that is long enough to matter here."}
    # Long enough that hi + lo cannot fit either, so it must be dropped whole.
    lo = {"id": "lo", "priority": 10, "title": "Low",
          "instruction": "Low priority sentence that is intentionally much longer than the others so that it cannot fit "
                         "beside the higher priority practices inside this budget and must therefore be dropped whole."}
    # Input order deliberately puts the low-priority practice first.
    active = [lo, mid, hi]
    only_hi = prompt_shim.render_injection(intents, [hi], 10**6)
    hi_mid = prompt_shim.render_injection(intents, [hi, mid], 10**6)
    cap = tokens.count(hi_mid) - 1  # hi + mid no longer fit; hi alone does
    packed = prompt_shim.pack_practices(intents, active, cap)
    assert [p["id"] for p in packed] == ["hi"]
    text = prompt_shim.render_injection(intents, active, cap)
    assert text == only_hi
    assert "- High: Keep this sentence whole for sure." in text
    assert "..." not in text
    assert "Low" not in text and "Mid" not in text


def test_priority_ties_keep_original_order_and_default_priority_is_50(tmp_path):
    intents = ["create_plan"]
    a = {"id": "a", "priority": 50, "title": "A", "instruction": "First."}
    b = {"id": "b", "priority": 50, "title": "B", "instruction": "Second."}
    c = {"id": "c", "priority": 70, "title": "C", "instruction": "Third."}
    packed = prompt_shim.pack_practices(intents, [a, b, c], 10**6)
    assert [p["id"] for p in packed] == ["c", "a", "b"]

    rpath = tmp_path / "prompt_practices.yaml"
    shutil.copy2(prompt_shim.DEFAULT_RULES_PATH, rpath)
    data = yaml.safe_load(rpath.read_text(encoding="utf-8"))
    data["practices"]["delusional_amplifier"].pop("priority", None)
    rpath.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    assert prompt_shim.load_rules(rpath)["practices"]["delusional_amplifier"]["priority"] == 50


def test_evaluate_active_practices_match_rendered_after_budget_packing():
    rules = copy.deepcopy(prompt_shim.load_rules())
    prompt = "Create a prompt for triaging GitHub issues"
    full = prompt_shim.evaluate(prompt, rules=rules, offline=True)
    assert full["active_practices"] == ["lauren_tan_verification", "delusional_amplifier"]

    # Budget that fits only the top-priority practice.
    top_only = prompt_shim.render_injection(full["intents"], [rules["practices"]["lauren_tan_verification"] | {"id": "lauren_tan_verification"}], 10**6)
    rules["max_injected_tokens"] = tokens.count(top_only)
    tight = prompt_shim.evaluate(prompt, rules=rules, offline=True)
    assert tight["active_practices"] == ["lauren_tan_verification"]
    assert tight["budget_dropped_practices"] == ["delusional_amplifier"]
    assert "Lauren Tan Verification" in tight["text"]
    assert "Delusional Amplifier" not in tight["text"]
    assert tight["active_titles"] == ["Lauren Tan Verification"]
    assert tight["tokens"] <= rules["max_injected_tokens"]


def test_render_never_truncates_mid_sentence_at_any_budget():
    rules = prompt_shim.load_rules()
    every = [dict(p, id=k) for k, p in rules["practices"].items() if p.get("enabled", True)]
    intents = list(rules["intents"])
    whole_lines = {f"- {p['title']}: {p['instruction']}" for p in every}
    for cap in range(20, 260, 5):
        text = prompt_shim.render_injection(intents, every, cap)
        assert text == "" or tokens.count(text) <= cap, cap
        assert "..." not in text, cap
        for line in (l for l in text.splitlines() if l.startswith("- ")):
            assert line in whole_lines, (cap, line)


def test_skill_router_instruction_names_task_arg():
    rules = prompt_shim.load_rules()
    assert "{task}" in rules["practices"]["skill_router_discipline"]["instruction"]


def test_fixture_is_anonymised():
    rows = _rows()
    assert rows
    for r in rows:
        t = r["text"]
        assert len(t.split()) <= 16, r["id"]
        assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+|https?://|(^|\s)[~./]\S*/\S|\d{3,}|sk-|ghp_|AKIA", t), r["id"]
        run = best = 0
        for w in t.split():
            run = 0 if w == "<w>" else run + 1
            best = max(best, run)
        if r["src"] == "real":
            assert best <= 6, (r["id"], "verbatim run too long")


def test_negated_rows_do_not_fire_existing_intents():
    rules = prompt_shim.load_rules()
    bad = [r["id"] for r in _rows() if r["label"] == "negated"
           and prompt_shim.evaluate(r["text"], rules=rules, offline=True, mode_override="off")["intents"]]
    assert not bad, bad


# ── Phase 2: tightened create_plan / create_prompt + prose-isolated Layer 1 ──

BASELINE_FP_INTENTS = {
    "create_prompt:recall:0248": "create_prompt",  # "<w> revert, but make a prompt that ..."
    "create_plan:recall:0292": "create_plan",      # "... and plan out an ..."
    "create_plan:recall:0293": "create_plan",      # "... plan out a run at ..."
    "create_plan:recall:0296": "create_plan",      # "Please plan out an ..."
}


@pytest.mark.parametrize("row_id", sorted(BASELINE_FP_INTENTS))
def test_baseline_false_positive_no_longer_fires(row_id):
    row = next(r for r in _rows() if r["id"] == row_id)
    assert row["label"] == "neg"
    hits = prompt_shim.match_deterministic(row["text"], prompt_shim.load_rules())
    assert BASELINE_FP_INTENTS[row_id] not in hits, (row_id, hits)


def test_plan_out_phrase_is_no_longer_a_plan_trigger():
    rules = prompt_shim.load_rules()
    assert "create_plan" not in prompt_shim.match_deterministic("plan out the rollout for the auth layer", rules)


def test_fenced_code_never_triggers_plan_or_prompt_intents():
    rules = prompt_shim.load_rules()
    for snippet in ("create a plan for the migration", "write a prompt for the agent"):
        text = f"The test log is below, please fix it.\n```python\n# {snippet}\nprint('x')\n```\nThanks."
        hits = prompt_shim.match_deterministic(text, rules)
        assert "create_plan" not in hits and "create_prompt" not in hits, (snippet, hits)


def test_same_phrases_in_prose_still_trigger():
    rules = prompt_shim.load_rules()
    assert "create_plan" in prompt_shim.match_deterministic("Please create a plan for the migration.", rules)
    assert "create_prompt" in prompt_shim.match_deterministic("Please write a prompt for the agent.", rules)


def test_match_code_intent_scans_full_prompt_including_fences():
    rules = copy.deepcopy(prompt_shim.load_rules())
    rules["intents"]["create_plan"]["match_code"] = True
    text = "Log:\n```\ncreate a plan\n```"
    assert "create_plan" in prompt_shim.match_deterministic(text, rules)


def test_extract_features_isolates_prose_code_and_flags():
    text = ("Fix this:\n```python\nprint('x')\n```\n"
            "Traceback (most recent call last):\n  File \"a.py\", line 3\nValueError: bad")
    f = prompt_shim.extract_features(text, cwd="/work/repo")
    assert "print('x')" not in f["prose_text"] and "print('x')" in f["code_text"]
    assert "```" not in f["prose_text"]
    assert f["has_stack_trace"] is True
    assert f["starts_with_slash"] is False
    assert f["cwd"] == "/work/repo"

    g = prompt_shim.extract_features("  /plan migrate auth", None)
    assert g["starts_with_slash"] is True and g["cwd"] == "" and g["code_text"] == ""
    assert g["has_stack_trace"] is False


def test_stack_trace_patterns_match_prose_only_when_trace_present(tmp_path):
    rules_file = tmp_path / "prompt_practices.yaml"
    data = yaml.safe_load(prompt_shim.DEFAULT_RULES_PATH.read_text(encoding="utf-8"))
    data["intents"]["probe_trace"] = {
        "enabled": True,
        "description": "probe",
        "match_patterns": [r"\bnever-matches-this-token\b"],
        "stack_trace_patterns": [r"\bKeyError\b"],
        "practices": ["delusional_amplifier"],
    }
    rules_file.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    rules = prompt_shim.load_rules(rules_file)
    assert "probe_trace" in prompt_shim.match_deterministic("Crashed:\nKeyError: 'k' in handler", rules)
    assert "probe_trace" not in prompt_shim.match_deterministic("Why does KeyError matter here?", rules)


def test_match_deterministic_cwd_is_optional_and_backward_compatible():
    rules = prompt_shim.load_rules()
    text = "Create a prompt for triaging GitHub issues"
    assert prompt_shim.match_deterministic(text, rules) == prompt_shim.match_deterministic(text, rules, cwd="/x")


GATED_INTENTS = {"create_plan", "create_prompt", "build_feature", "fix_bug", "optimize", "ship_claim"}


def _match(text, rules=None):
    return prompt_shim.match_deterministic(text, rules or prompt_shim.load_rules())


def test_build_feature_matches_and_excludes_build_tooling():
    rules = prompt_shim.load_rules()
    assert "build_feature" in _match("build me a new feature", rules)
    assert "build_feature" not in _match("run the build", rules)
    assert "build_feature" not in _match("docker build failed on the base image", rules)
    assert "build_feature" not in _match("don't build a new feature yet", rules)


def test_fix_bug_matches_and_stack_trace_assist():
    rules = prompt_shim.load_rules()
    for text in ("Fix the off-by-one bug in pagination.py line 42", "debug this crash",
                 "why is the importer failing", "there's a broken test in the parser"):
        assert "fix_bug" in _match(text, rules), text
    trace = "Traceback (most recent call last):\n  File \"app.py\", line 9, in run\nKeyError: 'k'"
    assert "fix_bug" in _match(f"Help, this keeps happening:\n{trace}", rules)
    assert "fix_bug" not in _match(trace, rules)  # pasted trace without a prose cue
    assert "fix_bug" not in _match("don't fix the bug yet, just explain why", rules)


def test_optimize_matches_and_excludes_negated_and_premature():
    rules = prompt_shim.load_rules()
    for text in ("optimize this query", "speed up the parser", "reduce latency", "make it faster",
                 "profile memory usage"):
        assert "optimize" in _match(text, rules), text
    assert "optimize" not in _match("don't optimize this yet", rules)
    assert "optimize" not in _match("premature optimization is the root of evil", rules)


def test_ship_claim_matches_and_excludes_negated():
    rules = prompt_shim.load_rules()
    for text in ("is this ready to ship", "mark this done", "ready to merge", "verify it works",
                 "can we ship this", "prove it passes"):
        assert "ship_claim" in _match(text, rules), text
    assert "ship_claim" not in _match("not ready to ship", rules)
    assert "ship_claim" not in _match("don't ship this", rules)


def test_shadow_intents_ship_disabled():
    rules = prompt_shim.load_rules()
    assert rules["intents"]["review_and_fix"]["enabled"] is False
    assert rules["intents"]["ship_git"]["enabled"] is False
    assert [p for p in rules["intents"]["review_and_fix"]["practices"]] == ["repro_first", "prove_it_works"]
    assert rules["intents"]["ship_git"]["practices"] == ["prove_it_works"]
    assert "review_and_fix" not in _match("review this and fix the issues", rules)
    assert "ship_git" not in _match("commit and push this", rules)


def test_corpus_gate_per_intent_precision_recall_and_no_negated_fire():
    rules = prompt_shim.load_rules()
    rows = _rows()
    gated = {i for i, v in rules["intents"].items() if v["enabled"]} & {r["intent"].split(":")[0] for r in rows}
    assert gated == GATED_INTENTS, gated
    for scope, subset in (("overall", rows), ("held", [r for r in rows if r["split"] == "held"])):
        report = shim_review.replay(rules, subset)
        assert report["negated_fired"] == 0, (scope, report["negated_fired"])
        for iid in sorted(gated):
            c = report["intents"].get(iid)
            assert c is not None and c["n_pos"] > 0, (scope, iid)
            assert c["precision"] is not None and c["precision"] >= 0.90, (scope, iid, c)
            assert c["recall"] >= 0.60, (scope, iid, c)
