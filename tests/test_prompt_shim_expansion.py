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
    assert cap <= 350
    for k, p in rules["practices"].items():
        assert tokens.count(p["instruction"]) <= PRACTICE_MAX, k
    for iid, intent in rules["intents"].items():
        if not intent["enabled"]:
            continue
        ps = [dict(rules["practices"][k], id=k) for k in intent["practices"] if rules["practices"][k]["enabled"]]
        assert tokens.count(prompt_shim.render_injection([iid], ps, 10**6)) <= cap, iid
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
    assert full["active_practices"] == ["delusional_amplifier", "lauren_tan_verification", "ponytail_default"]

    # Budget that fits only the top-priority practice.
    top_only = prompt_shim.render_injection(full["intents"], [rules["practices"]["ponytail_default"] | {"id": "ponytail_default"}], 10**6)
    rules["max_injected_tokens"] = tokens.count(top_only)
    tight = prompt_shim.evaluate(prompt, rules=rules, offline=True)
    assert tight["active_practices"] == ["ponytail_default"]  # highest priority (98) survives
    assert tight["budget_dropped_practices"] == ["delusional_amplifier", "lauren_tan_verification"]
    assert "Ponytail" in tight["text"]
    assert "Delusional Amplifier" not in tight["text"] and "Lauren Tan" not in tight["text"]
    assert tight["active_titles"] == ["Ponytail"]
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
    # A negated row must not fire its OWN intent. Legacy rows whose intent is not in the rules must fire nothing.
    # Other intents may legitimately fire ("don't fix the bug yet, just explain why" is an explain request).
    bad = []
    for r in _rows():
        if r["label"] != "negated":
            continue
        fired = prompt_shim.evaluate(r["text"], rules=rules, offline=True, mode_override="off")["intents"]
        own = r["intent"].split(":")[0]
        if (own in rules["intents"] and own in fired) or (own not in rules["intents"] and fired):
            bad.append(r["id"])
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


NEW_INTENTS = {"ui_change", "refactor_arch", "triage_issues", "session_handoff", "explain_or_learn",
               "author_agent_docs", "ops_wizard", "use_library_api"}
GATED_INTENTS = {"security_shipping", "create_plan", "create_prompt", "use_skills", "build_feature", "fix_bug", "optimize", "ship_claim",
                 "review_and_fix", "ship_git", "integration_delivery"} | NEW_INTENTS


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


def test_review_and_fix_and_ship_git_promoted_to_active():
    rules = prompt_shim.load_rules()
    assert rules["intents"]["review_and_fix"]["enabled"] is True
    assert rules["intents"]["ship_git"]["enabled"] is True
    assert rules["intents"]["review_and_fix"]["practices"] == ["fresh_context_review", "prove_it_works"]
    assert rules["intents"]["ship_git"]["practices"] == ["pr_evidence", "prove_it_works"]
    assert "review_and_fix" in _match("review this and fix the issues", rules)
    assert "review_and_fix" in _match("Review src/app.py, fix issues", rules)
    assert "ship_git" in _match("commit and push this", rules)
    # meta-questions and negated forms stay quiet
    for text in ("what is a merge conflict", "don't push yet", "how do I write good commit messages",
                 "stop, don't commit anything", "explain what git rebase does"):
        assert "ship_git" not in _match(text, rules), text


def test_ship_git_ignores_push_or_merge_of_non_git_objects():
    rules = prompt_shim.load_rules()
    for text in ("Can you help me push notifications to the phone with firebase?",
                 "push updates to the mobile client", "push data to the device",
                 "push events to users", "push a notification to the browser",
                 "merge events into the analytics table"):
        assert "ship_git" not in _match(text, rules), text
    for text in ("push this to origin", "commit and push the changes", "merge the PR"):
        assert "ship_git" in _match(text, rules), text


def test_use_skills_matches_unchanged_and_is_linear_time():
    import time
    rules = prompt_shim.load_rules()
    for text in ("use skills for this", "which skill should I use", "run a skill on it",
                 "use the skill router", "invoke my skills", "find any skill for CSV",
                 "load the skill-router", "use skill", "use askills"):
        assert "use_skills" in _match(text, rules), text
    for text in ("create a skill for deploys", "use the library api"):
        assert "use_skills" not in _match(text, rules), text
    start = time.perf_counter()
    # Benchmark matcher complexity, using the rules already loaded above.
    _match("use" + " " * 20000, rules)
    _match("use a" + " " * 20000 + "x", rules)
    assert time.perf_counter() - start < 0.2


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
            assert c["recall"] >= (0.85 if scope == "overall" else 0.60), (scope, iid, c)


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
    # always_on ponytail is "something active", so the cwd practice attaches alongside it
    assert prompt_shim.evaluate(quiet, rules=rules, offline=True, mode_override="off",
                                cwd="/home/user/dev/wsl_t3")["active_practices"] == ["ponytail_default", "wsl_t3_repo_discipline"]
    # with ponytail off and no intent, nothing is active, so the cwd practice stays silent
    assert prompt_shim.evaluate(quiet, rules=rules, offline=True, mode_override="off", ponytail_level="off",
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


# ── Phase 1: always_on, session ponytail_level, skill_hints ──

PLAIN = "what port does the dev server listen on"


def _handle(prompt, sid, db, rules=None, cwd=None):
    return prompt_shim.handle_host_payload(
        "claude", _claude_payload(prompt, sid, cwd), rules=rules or prompt_shim.load_rules(), offline=True, session_db_path=db)


def _ctx(out):
    return (out.get("hookSpecificOutput") or {}).get("additionalContext", "")


def test_always_on_fires_on_plain_prompt_without_intent():
    rules = prompt_shim.load_rules()
    assert rules["practices"]["ponytail_default"]["always_on"] is True
    res = prompt_shim.evaluate(PLAIN, rules=rules, offline=True, mode_override="off")
    assert res["intents"] == [] and res["matched"] and res["source"] == "always_on"
    assert res["active_practices"] == ["ponytail_default"]
    assert "Active practices: Ponytail" in res["text"] and "Matched intents" not in res["text"]
    assert 0 < res["tokens"] <= rules["max_injected_tokens"]
    assert "..." not in res["text"]


def test_always_on_skips_trivial_and_opted_out_prompts():
    rules = prompt_shim.load_rules()
    assert not prompt_shim.evaluate("ok", rules=rules, offline=True)["matched"]
    assert not prompt_shim.evaluate("thanks", rules=rules, offline=True)["matched"]
    rules2 = copy.deepcopy(rules)
    rules2["practices"]["ponytail_default"]["opt_out_re"] = [re.compile(r"no ponytail please", re.I)]
    res = prompt_shim.evaluate("what port does it use, no ponytail please", rules=rules2, offline=True, mode_override="off")
    assert "ponytail_default" not in res["active_practices"]


def test_always_on_disabled_and_synthetic_always_on_practice():
    rules = copy.deepcopy(prompt_shim.load_rules())
    rules["practices"]["ponytail_default"]["enabled"] = False
    res = prompt_shim.evaluate(PLAIN, rules=rules, offline=True, mode_override="off")
    assert not res["matched"] and res["text"] == "" and res["active_practices"] == []
    rules["practices"]["baseline_always"] = dict(rules["practices"]["prove_it_works"], id="baseline_always", always_on=True, priority=5)
    res = prompt_shim.evaluate(PLAIN, rules=rules, offline=True, mode_override="off")
    assert res["active_practices"] == ["baseline_always"]


def test_always_on_load_rules_yaml_flag(tmp_path):
    src = yaml.safe_load((ROOT / "harness" / "prompt_practices.yaml").read_text())
    assert src["practices"]["ponytail_default"]["always_on"] is True
    assert src["practices"]["ponytail_default"]["priority"] == 98
    assert src["settings"]["max_injected_tokens"] == 350
    assert "surgical_scope" not in src["practices"]
    assert all("surgical_scope" not in i.get("practices", []) for i in src["intents"].values())
    assert src["practices"]["delusional_amplifier"]["priority"] == 88


@pytest.mark.parametrize("prompt,expected", [
    ("/ponytail lite", "lite"), ("/Ponytail ULTRA please", "ultra"), ("/ponytail full", "full"),
    ("/ponytail off", "off"), ("Stop Ponytail", "off"), ("back to NORMAL MODE", "off"),
    ("/ponytail ultra then normal mode", "off"), ("normal mode then /ponytail lite", "lite"),
    ("nothing here", None), ("ponytail is a hairstyle", None),
    ("```\n/ponytail lite\n```\nwhat port", None),
])
def test_detect_ponytail_control(prompt, expected):
    assert prompt_shim.detect_ponytail_control(prompt) == expected


def test_ponytail_level_persists_and_toggles_per_session(tmp_path):
    db = tmp_path / "s.sqlite3"
    assert prompt_shim._session_ponytail("a", db_path=db) == "full"
    assert prompt_shim._session_ponytail("a", "lite", db_path=db) == "lite"
    assert prompt_shim._session_ponytail("a", db_path=db) == "lite"
    assert prompt_shim._session_ponytail("b", db_path=db) == "full"  # sessions are isolated
    for lvl in ("ultra", "off", "full"):
        assert prompt_shim._session_ponytail("a", lvl, db_path=db) == lvl
        assert prompt_shim._session_ponytail("a", db_path=db) == lvl
    assert prompt_shim._session_ponytail("", "lite", db_path=db) == "lite"  # no session: nothing stored
    assert prompt_shim._session_ponytail("", db_path=db) == "full"


def test_ponytail_levels_through_host_payload(tmp_path):
    db = tmp_path / "s.sqlite3"
    rules = prompt_shim.load_rules()
    pony = rules["practices"]["ponytail_default"]
    full = _ctx(_handle(PLAIN, "s1", db))
    assert pony["instruction"] in full and "Ponytail (full)" in full
    lite = _ctx(_handle("/ponytail lite", "s1", db))
    assert pony["levels"]["lite"] in lite and "(lite)" in lite
    # The level persists for later prompts of the same session; the new level text re-fires despite dedup.
    again = _ctx(_handle("another plain question about ports", "s1", db))
    assert again == "" or "(lite)" in again
    ultra = _ctx(_handle("/ponytail ultra", "s1", db))
    assert pony["levels"]["ultra"] in ultra
    assert tokens.count(pony["levels"]["lite"]) <= PRACTICE_MAX and tokens.count(pony["levels"]["ultra"]) <= PRACTICE_MAX
    off = _handle("stop ponytail", "s1", db)
    assert _ctx(off) == ""  # off + no intents -> nothing injected
    assert _ctx(_handle("what port does the server use", "s1", db)) == ""
    back = _ctx(_handle("/ponytail full", "s1", db))
    assert pony["instruction"] in back
    # Other sessions are unaffected by s1's level.
    assert pony["instruction"] in _ctx(_handle(PLAIN, "s2", db))


def test_ponytail_off_suppresses_ponytail_but_keeps_intent_practices(tmp_path):
    db = tmp_path / "s.sqlite3"
    out = _ctx(_handle("/ponytail off and create a plan for the migration", "s1", db))
    assert "Ponytail" not in out and "Delusional Amplifier" in out
    res = prompt_shim.evaluate("create a plan for the migration", rules=prompt_shim.load_rules(), offline=True,
                               mode_override="off", ponytail_level="off")
    assert "ponytail_default" not in res["active_practices"] and res["ponytail_level"] == "off"


def test_ponytail_level_texts_reflected_in_evaluate():
    rules = prompt_shim.load_rules()
    seen = {}
    for lvl in ("full", "lite", "ultra"):
        res = prompt_shim.evaluate(PLAIN, rules=rules, offline=True, mode_override="off", ponytail_level=lvl)
        assert res["ponytail_level"] == lvl and f"Ponytail ({lvl})" in res["text"]
        seen[lvl] = res["text"]
    assert len(set(seen.values())) == 3


def test_ponytail_control_row_does_not_break_dedup(tmp_path):
    db = tmp_path / "s.sqlite3"
    plan = "create a plan for the migration"
    first = _ctx(_handle("/ponytail lite", "s1", db))
    assert first  # first injection of the session still fires after the control row was pre-created
    assert _ctx(_handle(plan, "s1", db))  # intents changed -> re-fires
    assert _ctx(_handle(plan, "s1", db)) == ""  # same key -> deduped
    assert _ctx(_handle("/ponytail ultra", "s1", db))  # level change -> re-fires


def test_session_table_migrates_legacy_db_and_upsert_preserves_level(tmp_path):
    import sqlite3
    db = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE shim_sessions (session_id TEXT PRIMARY KEY, intents_json TEXT, turn_count INTEGER, "
                 "last_inject_turn INTEGER, ts REAL)")
    conn.execute("INSERT INTO shim_sessions VALUES ('old', '[\"create_plan\"]', 3, 1, 1.0)")
    conn.commit(); conn.close()
    assert prompt_shim._session_ponytail("old", db_path=db) == "full"  # migrated, default applied to old rows
    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(shim_sessions)")}
    assert "ponytail_level" in cols
    assert prompt_shim._session_ponytail("old", "ultra", db_path=db) == "ultra"
    # Session dedup updates must not reset the stored level.
    prompt_shim._session_should_inject("old", ["create_plan"], 25, db_path=db)
    prompt_shim._session_should_inject("old", ["create_prompt"], 25, db_path=db)
    assert prompt_shim._session_ponytail("old", db_path=db) == "ultra"
    # Reopening an already-migrated DB is a no-op.
    prompt_shim._session_open(db).close()


def test_session_ponytail_fails_open_on_sqlite_error(tmp_path):
    bad = tmp_path / "not-a-dir" / "x.sqlite3"
    (tmp_path / "not-a-dir").write_text("file blocks the directory")
    assert prompt_shim._session_ponytail("s", db_path=bad) == "full"
    assert prompt_shim._session_ponytail("s", "lite", db_path=bad) == "lite"
    out = _handle("/ponytail lite", "s", bad)
    assert "Ponytail" in _ctx(out)


def _hint_rules():
    rules = copy.deepcopy(prompt_shim.load_rules())
    rules["intents"]["create_plan"]["skill_hints"] = ["writing-plans", "brainstorming", "writing-plans"]
    rules["intents"]["create_prompt"]["skill_hints"] = ["brainstorming", "prompt-craft"]
    return rules


def test_skill_hints_rendered_as_single_deduped_ordered_line():
    rules = _hint_rules()
    res = prompt_shim.evaluate("create a plan and write a prompt for the agent", rules=rules, offline=True, mode_override="off")
    assert {"create_plan", "create_prompt"} <= set(res["intents"])
    lines = [l for l in res["text"].splitlines() if l.startswith("Relevant skills:")]
    assert len(lines) == 1
    names = [n.strip() for n in lines[0].split(":", 1)[1].split(",")]
    assert len(names) == len(set(names))
    assert set(names) == {"writing-plans", "brainstorming", "prompt-craft"}
    # Order follows the matched intents' order, first occurrence wins.
    expected = prompt_shim.dedupe_hints(h for i in res["intents"] for h in rules["intents"][i].get("skill_hints", []))
    assert names == expected
    assert res["skill_hints"] == names
    assert "..." not in res["text"] and "SKILL.md" not in res["text"]
    assert res["tokens"] == tokens.count(res["text"]) <= rules["max_injected_tokens"]


def test_skill_hints_count_toward_token_budget_and_need_practices():
    rules = _hint_rules()
    p = [dict(rules["practices"]["ponytail_default"], id="ponytail_default")]
    bare = prompt_shim.render_injection(["create_plan"], p, 10**6)
    hinted = prompt_shim.render_injection(["create_plan"], p, 10**6, skill_hints=["writing-plans", "brainstorming"])
    assert "Relevant skills: writing-plans, brainstorming" in hinted.splitlines()
    assert sum(l.startswith("Relevant skills") for l in hinted.splitlines()) == 1
    assert tokens.count(hinted) > tokens.count(bare)
    # Budget too small for practice + hints: the practice is dropped whole, never the hints line mid-way.
    tight = prompt_shim.render_injection(["create_plan"], p, tokens.count(hinted) - 1, skill_hints=["writing-plans", "brainstorming"])
    assert tight == "" or tokens.count(tight) <= tokens.count(hinted) - 1
    assert "..." not in tight
    # No practices -> no injection, hints alone never render.
    assert prompt_shim.render_injection(["create_plan"], [], 10**6, skill_hints=["writing-plans"]) == ""
    assert "Relevant skills" not in prompt_shim.render_injection(["create_plan"], p, 10**6, skill_hints=[])


def test_skill_hints_absent_without_matching_intent_and_load_rules_validates(tmp_path):
    rules = _hint_rules()
    res = prompt_shim.evaluate(PLAIN, rules=rules, offline=True, mode_override="off")
    assert res["skill_hints"] == [] and "Relevant skills" not in res["text"]
    src = yaml.safe_load((ROOT / "harness" / "prompt_practices.yaml").read_text())
    src["intents"]["create_plan"]["skill_hints"] = ["writing-plans", "writing-plans", " brainstorming "]
    good = tmp_path / "good.yaml"
    good.write_text(yaml.safe_dump(src))
    assert prompt_shim.load_rules(good)["intents"]["create_plan"]["skill_hints"] == ["writing-plans", "brainstorming"]
    src["intents"]["create_plan"]["skill_hints"] = "writing-plans"
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump(src))
    with pytest.raises(ValueError):
        prompt_shim.load_rules(bad)


def test_no_ellipsis_in_any_rendered_output_across_levels_and_intents():
    rules = _hint_rules()
    for lvl in prompt_shim.PONYTAIL_LEVELS:
        for iid in [None, *rules["intents"]]:
            text = "plain question about ports" if iid is None else f"{iid} " + " ".join(
                rules["intents"][iid].get("examples", [])[:1] or [iid])
            res = prompt_shim.evaluate(text, rules=rules, offline=True, mode_override="off", ponytail_level=lvl,
                                       cwd="/home/user/dev/wsl_t3")
            assert "..." not in res["text"], (lvl, iid)


# ── Phase 2 + 3B: new practices, new intents, skill_hints, spot-checks ──

NEW_PRACTICES = ["repro_first", "tests_not_gamed", "grill_first", "docs_before_api",
                 "fresh_context_review", "pr_evidence", "ui_real_browser"]

# Matt Pocock skills that must be reachable through some intent's skill_hints.
HINTED_SKILLS = {
    "diagnosing-bugs", "tdd", "grill-me", "grill-with-docs", "implement", "implement-spec", "prototype",
    "to-spec", "to-tickets", "wayfinder", "to-questionnaire", "grilling", "code-review", "pr",
    "improve-codebase-architecture", "codebase-design", "domain-modeling", "triage", "research",
    "handoff", "retro", "teach", "wait-what", "ask-matt", "writing-for-agents", "wizard",
    "setup-matt-pocock-skills", "git-guardrails-claude-code", "setup-pre-commit",
}


def test_new_practices_exist_and_within_budget():
    rules = prompt_shim.load_rules()
    for pid in NEW_PRACTICES:
        p = rules["practices"][pid]
        assert 0 < tokens.count(p["instruction"]) <= PRACTICE_MAX, pid
        assert p["title"] and p["priority"] > 0, pid


def test_skill_hints_cover_all_matt_pocock_skills():
    rules = prompt_shim.load_rules()
    hinted = {s for v in rules["intents"].values() for s in v.get("skill_hints", [])}
    assert HINTED_SKILLS <= hinted, sorted(HINTED_SKILLS - hinted)


def test_intent_skill_hint_wiring():
    rules = prompt_shim.load_rules()
    want = {
        "fix_bug": ["independent-code-review", "diagnosing-bugs", "tdd"],
        "build_feature": ["independent-code-review", "grill-me", "grill-with-docs", "tdd", "implement", "implement-spec", "prototype"],
        "create_plan": ["grill-me", "to-spec", "to-tickets", "wayfinder", "to-questionnaire", "grilling"],
        "review_and_fix": ["independent-code-review", "code-review"],
        "ship_git": ["independent-code-review", "pr"],
        "ui_change": ["prototype"],
        "refactor_arch": ["improve-codebase-architecture", "codebase-design", "domain-modeling"],
        "triage_issues": ["triage", "research"],
        "session_handoff": ["handoff", "retro"],
        "explain_or_learn": ["teach", "wait-what", "ask-matt"],
        "author_agent_docs": ["writing-for-agents"],
        "ops_wizard": ["wizard", "setup-matt-pocock-skills", "git-guardrails-claude-code", "setup-pre-commit"],
    }
    for iid, hints in want.items():
        assert rules["intents"][iid]["skill_hints"] == hints, iid
    assert rules["intents"]["ui_change"]["practices"] == ["ui_real_browser"]
    assert "delusional_amplifier" in rules["intents"]["build_feature"]["practices"]


@pytest.mark.parametrize("text,intent", [
    ("add dark mode to the settings page", "build_feature"),
    ("let users export CSV", "build_feature"),
    ("support webhook retries", "build_feature"),
    ("create a dashboard", "build_feature"),
    ("check that the shim is working", "ship_claim"),
    ("make sure the export works", "ship_claim"),
    ("confirm the deploy works", "ship_claim"),
    ("is it actually working?", "ship_claim"),
    ("it should be working as expected", "ship_claim"),
    ("make the navbar responsive on mobile", "ui_change"),
    ("refactor the auth module to decouple it from the session store", "refactor_arch"),
    ("triage the open issues", "triage_issues"),
    ("hand this off to a new session", "session_handoff"),
    ("teach me how closures work", "explain_or_learn"),
    ("write an AGENTS.md for this repo", "author_agent_docs"),
    ("set up pre-commit hooks", "ops_wizard"),
])
def test_new_and_widened_intents_match(text, intent):
    assert intent in _match(text), text


@pytest.mark.parametrize("text,intents", [
    ("just explain what this function does", {"build_feature", "ship_git"}),
    ("explain how the router works", {"build_feature", "ship_git", "fix_bug"}),
    ("don't add dark mode", {"build_feature", "ui_change"}),
    ("no need to commit yet", {"ship_git"}),
])
def test_negative_prompts_do_not_fire_intents(text, intents):
    assert not (intents & set(_match(text))), text


def test_build_feature_attaches_delusional_amplifier_and_ponytail():
    rules = prompt_shim.load_rules()
    res = prompt_shim.evaluate("add dark mode to the settings page", rules=rules, offline=True, mode_override="off")
    assert "build_feature" in res["intents"]
    assert {"ponytail_default", "delusional_amplifier"} <= set(res["active_practices"])
    assert "Relevant skills:" in res["text"]


def test_ship_claim_spot_check_offline():
    rules = prompt_shim.load_rules()
    res = prompt_shim.evaluate(
        "Please now check that the shim is working and the improvements are actually working as expected",
        rules=rules, offline=True, mode_override="off")
    assert "ship_claim" in res["intents"]
    assert "prove_it_works" in res["active_practices"]


def test_budget_invariants_single_and_pair_within_cap():
    rules = prompt_shim.load_rules()
    b = shim_review.budget(rules)
    assert b["over_40_practices"] == []
    assert b["worst_single_tokens"] <= b["cap"] and b["worst_pair_tokens"] <= b["cap"]
    assert b["over_cap_intents"] == [] and b["over_cap_pairs"] == []
    assert b["dropped_pairs"] == {} and b["per_intent_dropped"] == {}
    assert b["ellipsis"] == []


# ── Review fixes: directive anchoring, hints without practices, ponytail opt-outs ──

@pytest.mark.parametrize("prompt", [
    "How do I leave normal mode in vim?",
    "Why does normal mode matter in vim?",
    "Can you stop ponytail?",
    "I like the /ponytail lite flag, see the docs",
    "The docs say to use normal mode for editing.",
])
def test_detect_ponytail_control_ignores_prose_mentions_and_questions(prompt):
    assert prompt_shim.detect_ponytail_control(prompt) is None


def test_ponytail_control_question_after_directive_keeps_level():
    assert prompt_shim.detect_ponytail_control("/ponytail lite\nHow do I leave normal mode in vim?") == "lite"


@pytest.mark.parametrize("prompt,expected", [
    ("normal mode", "off"), ("stop ponytail.", "off"), ("Please stop ponytail", "off"),
    ("ok.\nnormal mode please", "off"), ("/ponytail off", "off"),
])
def test_detect_ponytail_control_standalone_directives(prompt, expected):
    assert prompt_shim.detect_ponytail_control(prompt) == expected


def test_triage_intent_renders_hints_without_packed_practices():
    res = prompt_shim.evaluate("triage the open github issues by priority", offline=True, mode_override="off",
                               ponytail_level="off")
    assert "triage_issues" in res["intents"] and res["active_practices"] == []
    assert res["skill_hints"] and "Relevant skills:" in res["text"]
    assert res["matched"] is True and res["text"] != ""
    assert res["tokens"] <= prompt_shim.load_rules()["max_injected_tokens"]


def test_hint_only_block_counts_toward_budget():
    rules = copy.deepcopy(prompt_shim.load_rules())
    prompt = "triage the open github issues by priority"
    rules["practices"]["ponytail_default"]["enabled"] = False
    ok = prompt_shim.evaluate(prompt, rules=rules, offline=True, mode_override="off")
    assert ok["matched"]
    rules["max_injected_tokens"] = ok["tokens"] - 1
    over = prompt_shim.evaluate(prompt, rules=rules, offline=True, mode_override="off")
    assert over["text"] == "" and over["matched"] is False


@pytest.mark.parametrize("prompt", [
    "no ponytail, just answer what does this regex do?",
    "what does this regex do? skip ponytail",
    "without ponytail, what port does it use?",
    "don't use ponytail here: what port does it use?",
])
def test_ponytail_default_respects_per_prompt_opt_out(prompt):
    rules = prompt_shim.load_rules()
    res = prompt_shim.evaluate(prompt, rules=rules, offline=True, mode_override="off")
    assert "ponytail_default" not in res["active_practices"]
    assert "ponytail_default" in res["suppressed_practices"]


def test_ponytail_opt_out_does_not_fire_on_plain_mentions():
    rules = prompt_shim.load_rules()
    res = prompt_shim.evaluate("what port does the ponytail service listen on", rules=rules, offline=True,
                               mode_override="off")
    assert "ponytail_default" in res["active_practices"]


def test_skill_hints_drop_uninstalled_skills(tmp_path, monkeypatch):
    """Hints naming skills that are not installed would send the agent after names it cannot invoke."""
    monkeypatch.delenv("WSL_T3_SHIM_ALL_HINTS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agents/skills/brainstorming").mkdir(parents=True)
    (tmp_path / ".claude/skills/prompt-craft").mkdir(parents=True)
    rules = _hint_rules()
    res = prompt_shim.evaluate("create a plan and write a prompt for the agent", rules=rules, offline=True, mode_override="off")
    assert res["skill_hints"] == ["brainstorming", "prompt-craft"]
    assert "writing-plans" not in res["text"]


def test_skill_hints_fail_open_when_no_skill_dirs(tmp_path, monkeypatch):
    monkeypatch.delenv("WSL_T3_SHIM_ALL_HINTS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # no skill dirs at all -> cannot tell, keep every hint
    res = prompt_shim.evaluate("create a plan and write a prompt for the agent", rules=_hint_rules(), offline=True, mode_override="off")
    assert set(res["skill_hints"]) == {"writing-plans", "brainstorming", "prompt-craft"}


def test_skill_hints_count_hermes_productivity_skills_as_installed(tmp_path, monkeypatch):
    # config.yaml lists ~/.hermes/skills/productivity as a skill host; a skill installed only there is installed.
    monkeypatch.delenv("WSL_T3_SHIM_ALL_HINTS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agents/skills/brainstorming").mkdir(parents=True)
    (tmp_path / ".hermes/skills/productivity/prompt-craft").mkdir(parents=True)
    res = prompt_shim.evaluate("create a plan and write a prompt for the agent", rules=_hint_rules(), offline=True, mode_override="off")
    assert res["skill_hints"] == ["brainstorming", "prompt-craft"]


def test_silent_gap_does_not_credit_other_host_for_same_prompt(tmp_path):
    # A turn logged by one host must not mark an identical prompt on a different host as delivered.
    import hashlib
    prompt = "Create a plan for auth"
    sha = hashlib.sha1(prompt.encode("utf-8", "replace")).hexdigest()[:12]
    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    (codex_dir / "rollout-abc.jsonl").write_text(json.dumps({"message": {"role": "user", "content": prompt}}) + "\n")
    projects = tmp_path / "claude_proj"
    projects.mkdir()
    rows = [{"ts": 1000.0, "host": "claude", "session_id": "other-claude-session", "turn_sha": sha,
             "source": "yaml", "intents": ["create_plan"], "practices": [], "tokens": 100}]
    gaps = shim_review.silent_hook_gaps({}, rows, prompt_shim.load_rules(), since_ts=0.0, projects_dir=projects,
                                        sources=[{"host": "codex", "glob": str(codex_dir / "*.jsonl")}])
    assert gaps["hosts"]["codex"]["expected"] == 1
    assert gaps["hosts"]["codex"]["logged"] == 0
    assert gaps["hosts"]["codex"]["missing"] == 1


def test_independent_review_routing_and_opt_out():
    rules = prompt_shim.load_rules()
    for intent in ('build_feature', 'fix_bug', 'review_and_fix', 'ship_claim', 'ship_git'):
        assert 'independent-code-review' in rules['intents'][intent]['skill_hints']
    for text in ('Review and fix this feature; no agents',
                 'Review and fix this feature; skip independent review',
                 'Is this ready to ship? Do not spawn agents'):
        result = prompt_shim.evaluate(text, rules=rules, offline=True)
        assert 'fresh_context_review' not in result['active_practices']
    assert 'fresh_context_review' in prompt_shim.evaluate(
        'Is this ready to ship?', rules=rules, offline=True)['active_practices']
    assert 'fresh_context_review' not in prompt_shim.evaluate(
        'Explain this code', rules=rules, offline=True)['active_practices']


def test_independent_review_skill_token_budget():
    from pathlib import Path
    skill = Path(__file__).resolve().parents[1] / 'skills/independent-code-review/SKILL.md'
    assert tokens.count(skill.read_text()) <= 800
