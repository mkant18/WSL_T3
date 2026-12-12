"""Budget + fixture-privacy gates for the prompt shim (shim-expansion).

Copy to tests/ together with fixtures/shim_corpus.jsonl -> fixtures/shim_corpus/shim_corpus.jsonl.
"""
import copy
import json
import re
import subprocess
import sys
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
    cap = rules["max_injected_tokens"]
    assert cap <= 250
    for k, p in rules["practices"].items():
        assert tokens.count(p["instruction"]) <= PRACTICE_MAX, k
    for iid, intent in rules["intents"].items():
        if not intent["enabled"]:
            continue
        ps = [dict(rules["practices"][k], id=k) for k in intent["practices"] if rules["practices"][k]["enabled"]]
        assert tokens.count(prompt_shim.render_injection([iid], ps, 10**6)) <= 250, iid
    every = [dict(p, id=k) for k, p in rules["practices"].items() if p.get("enabled", True)]
    rendered = prompt_shim.render_injection(list(rules["intents"]), every, cap)
    assert tokens.count(rendered) <= cap
    assert "..." not in rendered
    for line in (l for l in rendered.splitlines() if l.startswith("- ")):
        assert any(line == f"- {p['title']}: {p['instruction']}" for p in every), line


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
    assert [p["id"] for p in packed] == ["a", "b", "c"]
    # Under a tight budget that fits only 2 practices, higher-priority c and earlier tie a win over b.
    two_cap = tokens.count(prompt_shim._render_block(intents, [a, c]))
    packed_tight = prompt_shim.pack_practices(intents, [a, b, c], two_cap)
    assert [p["id"] for p in packed_tight] == ["a", "c"]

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
    assert full["active_practices"] == ["delusional_amplifier", "lauren_tan_verification"]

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


# ── Phase 4: session dedup, cwd-aware practice, latency & fail-open ──

def _claude_payload(prompt, session_id, cwd=None):
    body = {"prompt": prompt, "session_id": session_id, "hook_event_name": "UserPromptSubmit"}
    if cwd is not None:
        body["cwd"] = cwd
    return json.dumps(body)


def _log_rows(state_dir):
    p = state_dir / "shim_inject.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def test_session_dedup_injects_once_then_reinjects_on_change_and_cooldown(tmp_path, monkeypatch):
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("WSL_T3_SHIM_NO_LOG", raising=False)
    db = tmp_path / "sessions.sqlite3"
    rules = prompt_shim.load_rules()
    cooldown = rules["session_cooldown_turns"]
    assert cooldown == 25
    plan = "create a plan for the migration"
    prompt_shim.handle_host_payload("claude", _claude_payload(plan, "s1"), rules=rules, offline=True, session_db_path=db)
    prompt_shim.handle_host_payload("claude", _claude_payload(plan, "s1"), rules=rules, offline=True, session_db_path=db)
    prompt_shim.handle_host_payload("claude", _claude_payload("write a prompt for the agent", "s1"),
                                    rules=rules, offline=True, session_db_path=db)
    rows = _log_rows(tmp_path)
    assert [r["source"] == "session_dedup" for r in rows] == [False, True, False]
    assert rows[1]["tokens"] == 0 and rows[1]["practices"] == []
    assert rows[0]["tokens"] > 0
    # Cooldown expiry: same intent set re-injects once turn_count - last_inject_turn reaches the cooldown.
    for _ in range(cooldown):  # turns 1..25 of s2: 1 injects, 2..25 suppressed
        prompt_shim.handle_host_payload("claude", _claude_payload("write a prompt for the agent", "s2"),
                                        rules=rules, offline=True, session_db_path=db)
    rows = [r for r in _log_rows(tmp_path) if r["session_id"] == "s2"]
    assert [r["source"] == "session_dedup" for r in rows] == [False] + [True] * (cooldown - 1)
    prompt_shim.handle_host_payload("claude", _claude_payload("write a prompt for the agent", "s2"),
                                    rules=rules, offline=True, session_db_path=db)
    assert _log_rows(tmp_path)[-1]["source"] != "session_dedup"


def test_session_dedup_fails_open_on_sqlite_error(tmp_path):
    bad = tmp_path / "not-a-dir" / "x.sqlite3"
    (tmp_path / "not-a-dir").write_text("file blocks the directory")
    assert prompt_shim._session_should_inject("s", ["create_plan"], 25, db_path=bad) is True


def test_cwd_practice_fires_only_in_wsl_t3_with_matching_intent():
    rules = prompt_shim.load_rules()
    text = "create a plan for the migration"
    title = "WSL_T3 Repo Discipline"
    for cwd in ("/home/user/dev/wsl_t3", "/home/user/dev/wsl_t3-shim-v2"):
        res = prompt_shim.evaluate(text, rules=rules, offline=True, mode_override="off", cwd=cwd)
        assert "wsl_t3_repo_discipline" in res["active_practices"], cwd
        assert title in res["text"]
    assert "wsl_t3_repo_discipline" not in prompt_shim.evaluate(
        text, rules=rules, offline=True, mode_override="off", cwd="/tmp/other")["active_practices"]
    assert "wsl_t3_repo_discipline" not in prompt_shim.evaluate(
        text, rules=rules, offline=True, mode_override="off")["active_practices"]
    quiet = "lunch sounds nice tomorrow at noon"
    assert prompt_shim.evaluate(quiet, rules=rules, offline=True, mode_override="off",
                                cwd="/home/user/dev/wsl_t3")["active_practices"] == []


def test_evaluate_layer1_average_latency_under_15ms():
    import time
    rules = prompt_shim.load_rules()
    prompt_shim.evaluate("warm up", rules=rules, offline=True, mode_override="off")
    t0 = time.perf_counter()
    for _ in range(50):
        prompt_shim.evaluate("create a plan for the migration and fix the failing bug", rules=rules,
                             offline=True, mode_override="off", cwd="/home/user/dev/wsl_t3")
    avg_ms = (time.perf_counter() - t0) * 1000 / 50
    assert avg_ms < 15, avg_ms


def test_cli_subprocess_fail_open_fast(tmp_path):
    import os
    import time
    env = dict(os.environ, WSL_T3_SHIM_NO_LOG="1", WSL_T3_SHIM_CACHE_PATH=str(tmp_path / "c.sqlite3"),
               WSL_T3_SHIM_OFFLINE="1")
    t0 = time.perf_counter()
    out = subprocess.run([sys.executable, "-I", "-m", "wsl_t3.prompt_shim", "--host", "claude", "--offline"],
                         input=_claude_payload("create a plan for the migration", "s"), capture_output=True,
                         text=True, env=env, timeout=10)
    assert out.returncode == 0, out.stderr
    assert time.perf_counter() - t0 < 3


def test_nested_four_backtick_fence_hides_inner_triple_backtick_block():
    rules = prompt_shim.load_rules()
    text = "Here is my markdown:\n````\n```\ncreate a prompt for X\n```\n````\nthanks"
    assert "create_prompt" not in prompt_shim.match_deterministic(text, rules)
    assert "create a prompt for X" not in prompt_shim.extract_features(text)["prose_text"]


def test_session_cooldown_refires_when_cwd_activates_practice(tmp_path, monkeypatch):
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("WSL_T3_SHIM_NO_LOG", raising=False)
    db = tmp_path / "sessions.sqlite3"
    rules = prompt_shim.load_rules()
    plan = "create a plan for the migration"
    prompt_shim.handle_host_payload("claude", _claude_payload(plan, "s-cwd", cwd="/tmp/other"),
                                    rules=rules, offline=True, session_db_path=db)
    res = prompt_shim.handle_host_payload("claude", _claude_payload(plan, "s-cwd", cwd="/home/micha/dev/wsl_t3"),
                                          rules=rules, offline=True, session_db_path=db)
    rows = [r for r in _log_rows(tmp_path) if r["session_id"] == "s-cwd"]
    assert [r["source"] == "session_dedup" for r in rows] == [False, False]
    assert "WSL_T3 Repo Discipline" in res["hookSpecificOutput"]["additionalContext"]
