"""Budget + fixture-privacy gates for the prompt shim (shim-expansion).

Copy to tests/ together with fixtures/shim_corpus.jsonl -> fixtures/shim_corpus/shim_corpus.jsonl.
"""
import json
import re
from pathlib import Path

import pytest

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
