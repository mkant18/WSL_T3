"""On-demand skills (grill-me, wayfinder): frontmatter, token budgets, plan-only invariant. Plus fetchbench classifier."""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from wsl_t3 import fetchbench, tokens

ROOT = Path(__file__).resolve().parents[1]
LIMITS = {"grill-me": 400, "wayfinder": 800}


@pytest.mark.parametrize("name", LIMITS)
def test_skill_shape_and_budget(name):
    t = (ROOT / "skills" / name / "SKILL.md").read_text()
    fm = re.match(r"---\nname: (\S+)\ndescription: (.+)\n---\n", t)
    assert fm and fm.group(1) == name, "frontmatter name must equal dir"
    assert re.match(r"Use when", fm.group(2)), "description must be a trigger"
    assert tokens.count(t) <= LIMITS[name]
    assert "mattpocock/skills" in t and "MIT" in t, "attribution required"


def test_wayfinder_is_plan_only_and_grill_me_self_contained():
    w = (ROOT / "skills/wayfinder/SKILL.md").read_text().lower()
    assert "plan, don't do" in w and "never write product code" in w
    g = (ROOT / "skills/grill-me/SKILL.md").read_text()
    assert "Call the Skill tool" not in g, "must not depend on an external skill"


def test_fetchbench_classifier():
    assert fetchbench.ok("x" * 500)
    assert not fetchbench.ok("short")
    assert not fetchbench.ok("Just a moment..." + "x" * 500)
    assert not fetchbench.ok(None)


HOOK = ROOT / "harness/hooks/web_fallback.py"


def _hook(payload):
    r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout else None


def test_web_fallback_hook():
    assert "mcp__web__fetch" in _hook({"tool_name": "WebFetch", "hook_event_name": "PostToolUse", "tool_response": "Request failed with status code 403"})
    assert "mcp__web__search" in _hook({"tool_name": "WebSearch", "hook_event_name": "PostToolUseFailure", "error": "boom"})
    assert _hook({"tool_name": "WebFetch", "hook_event_name": "PostToolUse", "tool_response": "word " * 500}) is None
    assert _hook({"tool_name": "Bash", "tool_response": "403"}) is None
    snippet = json.loads((ROOT / "harness/hooks/web-fallback.json").read_text())
    assert set(snippet["hooks"]) == {"PostToolUse", "PostToolUseFailure"}


def test_web_gateway_schema_is_lean_and_offline():
    """tools/list needs no network and no Docker; two typed tools, <= 180 schema tokens."""
    req = '{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
    r = subprocess.run([str(ROOT / "scripts/web-gateway-mcp")], input=req, capture_output=True, text=True, timeout=120)
    tools = json.loads(r.stdout.splitlines()[0])["result"]["tools"]
    assert [t["name"] for t in tools] == ["fetch", "search"]
    assert tokens.count(json.dumps(tools)) <= 180
