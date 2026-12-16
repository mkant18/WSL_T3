"""Real gateway transport plus explicit, separately invoked live semantic gate."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from wsl_t3 import prompt_shim, tokens
from test_skillroute_multiselect import StubJev

ROOT = Path(__file__).resolve().parents[1]
ROWS = [json.loads(line) for line in (ROOT / "fixtures/integration_journey/routes.jsonl").read_text().splitlines()]
SKILL = ROOT / "skills/integration-journey/SKILL.md"


def gateway(tmp_path, prompt, live=False, stub_url=None):
    meta = yaml.safe_load(SKILL.read_text().split("---", 2)[1])
    rows = []
    if live:
        catalog = Path.home() / ".agents/skill-index.json"
        assert catalog.exists(), "BLOCKED: live catalog missing"
        rows = [r for r in json.loads(catalog.read_text())["skills"] if r["name"] != meta["name"]]
    rows.append({"name": meta["name"], "description": meta["description"], "path": str(SKILL), "scope": "user"})
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"skills": rows}))
    env = {k: v for k, v in os.environ.items() if not k.startswith("SKILLROUTE_")}
    env.update(SKILLROUTE_CACHE_TTL="0", SKILLROUTE_CACHE_PATH=str(tmp_path / "cache.sqlite3"),
               SKILLROUTE_SCOPE="journey-acceptance", PYTHONDONTWRITEBYTECODE="1")
    if stub_url:
        env.update(JEV_ENDPOINT=stub_url, JEV_API_KEY="test")
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "journey-test"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "skill_route", "arguments": {"task": prompt, "top_k": 3}}},
    ]
    out = subprocess.run([sys.executable, str(ROOT / "vendor/skillroute/skills_gateway.py"), "--index", str(index)],
                         input="".join(json.dumps(m) + "\n" for m in messages), env=env,
                         capture_output=True, text=True, timeout=90)
    assert out.returncode == 0, out.stderr
    responses = [json.loads(line) for line in out.stdout.splitlines()]
    payload = next(r for r in responses if r.get("id") == 2)["result"]["structuredContent"]
    return payload


def test_skill_budget():
    assert tokens.count(SKILL.read_text()) <= 1500


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r["text"][:50])
def test_tier_delivery_hint_matches_labeled_intent(row):
    rules = prompt_shim.load_rules(ROOT / "harness/prompt_practices.yaml")
    matched = prompt_shim.match_deterministic(row["text"], rules)
    assert ("integration_delivery" in matched) == row["required"]
    result = prompt_shim.evaluate(row["text"], rules=rules, offline=True)
    assert result["tokens"] <= 350


def test_real_gateway_protocol_selects_candidate_with_stubbed_ranker(tmp_path):
    # Deliberately only wiring: does NOT establish classifier quality.
    stub = StubJev({"integration-journey": .95})
    try:
        p = gateway(tmp_path, ROWS[0]["text"], stub_url=stub.url)
        assert p["needs_skill"] and not p["degraded"]
        assert "integration-journey" in [s["name"] for s in p["skills"]]
    finally:
        stub.stop()


def test_live_skill_route(tmp_path):
    if os.environ.get("WSL_T3_JOURNEY_LIVE_ROUTE") != "1":
        pytest.skip("explicit live semantic release gate; offline gate does not claim this proof")
    mismatches = []
    for i, row in enumerate(ROWS):
        dest = tmp_path / str(i)
        dest.mkdir()
        # The first two canonical acceptance prompts are sent verbatim. For
        # terse delivery paraphrases, include the actual shim requirement (no
        # skill name) that the host injects alongside the original user task.
        # This tests the planned hook/prompt-shim composition, not name priming.
        task = row["text"]
        if i >= 2:
            rules = prompt_shim.load_rules(ROOT / "harness/prompt_practices.yaml")
            result = prompt_shim.evaluate(task, rules=rules, offline=True)
            if "integration_delivery" in result["intents"]:
                task += "\nDelivery requirement: " + rules["practices"]["lauren_tan_verification"]["instruction"]
        p = gateway(dest, task, live=True)
        print(json.dumps({"prompt": row["text"], "routing_task": task, "response": p}))
        assert not p.get("degraded"), "BLOCKED: live router unavailable (not semantic acceptance)"
        selected = "integration-journey" in [s["name"] for s in p["skills"]]
        if selected != row["required"]:
            mismatches.append(row["text"])
        if row["required"] and selected:
            print(row["tier"] + " skill_route selected integration-journey")
    assert not mismatches, f"semantic routing mismatches: {mismatches}"


def test_prose_whitespace_normalization_preserves_delivery_and_fences():
    rules = prompt_shim.load_rules(ROOT / "harness/prompt_practices.yaml")
    assert "integration_delivery" in prompt_shim.match_deterministic("Open\t  a   PR for the feature", rules)
    assert "integration_delivery" not in prompt_shim.match_deterministic("Example:\n```\nOpen a PR\n```", rules)
    # Newline-sensitive excludes still apply after normalization.
    assert "integration_delivery" not in prompt_shim.match_deterministic("  Quoted example: deploy checkout publicly", rules)
