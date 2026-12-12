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

from wsl_t3 import prompt_shim, tokens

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
