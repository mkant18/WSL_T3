"""Unit and integration tests for the Prompt Best-Practices Shim and multi-host installer."""
import io
import json
import os
import shutil
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest
import yaml

from wsl_t3 import config, harness, prompt_shim


class _FakeResp:
    def __init__(self, payload: dict):
        self._bytes = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._bytes

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _isolated_rules(tmp_path: Path) -> Path:
    dst = tmp_path / "prompt_practices.yaml"
    shutil.copy2(prompt_shim.DEFAULT_RULES_PATH, dst)
    return dst


def test_layer0_trivial_and_global_opt_out():
    rules = prompt_shim.load_rules()
    for msg in ("", "   ", "ok", "thanks!", "go ahead", "looks good", "yes please"):
        res = prompt_shim.evaluate(msg, rules=rules, offline=True)
        assert not res["matched"] and res["source"] == "trivial" and res["tokens"] == 0

    res = prompt_shim.evaluate("Create a prompt for reviewing PRs --no-shim", rules=rules, offline=True)
    assert not res["matched"] and res["source"] == "global_opt_out" and res["text"] == ""


def test_layer1_deterministic_intents_and_token_budget():
    rules = prompt_shim.load_rules()

    r_prompt = prompt_shim.evaluate("Create a prompt for triaging GitHub issues", rules=rules, offline=True)
    assert r_prompt["matched"]
    assert r_prompt["source"] == "yaml"
    assert r_prompt["intents"] == ["create_prompt"]
    assert r_prompt["active_practices"] == ["delusional_amplifier", "lauren_tan_verification", "ponytail_default"]
    assert "Active practices: Delusional Amplifier, Lauren Tan Verification, Ponytail" in r_prompt["text"]
    assert r_prompt["tokens"] <= rules["max_injected_tokens"]

    r_plan = prompt_shim.evaluate("/plan migrate our auth layer to OAuth2", rules=rules, offline=True)
    assert r_plan["matched"]
    assert "create_plan" in r_plan["intents"]
    assert set(r_plan["active_practices"]) == {"delusional_amplifier", "plan_invariants_and_gate", "grill_first", "ponytail_default"}
    assert r_plan["tokens"] <= rules["max_injected_tokens"]

    r_skill = prompt_shim.evaluate("Which skill should I use for auditing Postgres?", rules=rules, offline=True)
    assert r_skill["matched"]
    assert r_skill["intents"] == ["use_skills"]
    assert r_skill["active_practices"] == ["skill_router_discipline", "ponytail_default"]

    # Exclude pattern prevents false positive on "prompt shim": no intent, only the always_on practice fires
    r_excl = prompt_shim.evaluate("Rename the prompt shim regex compiler", rules=rules, offline=True)
    assert r_excl["intents"] == [] and r_excl["active_practices"] == ["ponytail_default"]
    # A genuine refactor of the shim is a refactor, never a create_prompt
    r_ref = prompt_shim.evaluate("Refactor the prompt shim regex compiler", rules=rules, offline=True)
    assert r_ref["intents"] == ["refactor_arch"]

    # Non-matching prompt: no intents, ponytail_default still fires (always_on) within budget
    r_ord = prompt_shim.evaluate("What port does the dev server listen on?", rules=rules, offline=True)
    assert r_ord["matched"] and r_ord["intents"] == [] and r_ord["source"] == "always_on"
    assert r_ord["active_practices"] == ["ponytail_default"] and 0 < r_ord["tokens"] <= rules["max_injected_tokens"]
    assert "Matched intents" not in r_ord["text"]

    r_bug = prompt_shim.evaluate("Fix the off-by-one bug in pagination.py line 42", rules=rules, offline=True)
    assert r_bug["matched"] and "fix_bug" in r_bug["intents"]


def test_per_practice_contradiction_opt_out():
    rules = prompt_shim.load_rules()

    # Contradict delusional only -> Lauren Tan Verification still injected!
    r1 = prompt_shim.evaluate(
        "Design a prompt for summarizing legal briefs, but I don't want it to be delusional",
        rules=rules,
        offline=True,
    )
    assert r1["matched"]
    assert r1["suppressed_practices"] == ["delusional_amplifier"]
    assert r1["active_practices"] == ["lauren_tan_verification", "ponytail_default"]
    assert "Delusional Amplifier" not in r1["text"]
    assert "Lauren Tan Verification" in r1["text"]

    # Contradict verification only -> Delusional Amplifier still injected!
    r2 = prompt_shim.evaluate(
        "Write a prompt for brainstorming names without verification",
        rules=rules,
        offline=True,
    )
    assert r2["matched"]
    assert r2["suppressed_practices"] == ["lauren_tan_verification"]
    assert r2["active_practices"] == ["delusional_amplifier", "ponytail_default"]
    assert "Lauren Tan Verification" not in r2["text"]
    assert "Delusional Amplifier" in r2["text"]

    # Contradict both intent practices -> only the always_on practice remains
    r3 = prompt_shim.evaluate(
        "Write a prompt, not delusional and without verification",
        rules=rules,
        offline=True,
    )
    assert r3["matched"] and r3["active_practices"] == ["ponytail_default"]
    assert "Delusional" not in r3["text"] and "Lauren" not in r3["text"]
    assert set(r3["suppressed_practices"]) == {"delusional_amplifier", "lauren_tan_verification"}


def test_layer2_jev_fallback_cache_and_contradiction(monkeypatch, tmp_path):
    rpath = _isolated_rules(tmp_path)
    cache_file = tmp_path / "shim-cache.sqlite3"
    monkeypatch.setenv("WSL_T3_SHIM_CACHE_PATH", str(cache_file))
    monkeypatch.setenv("JEV_API_KEY", "sk-test-jev")
    monkeypatch.delenv("WSL_T3_SHIM_OFFLINE", raising=False)
    monkeypatch.delenv("SKILLROUTE_OFFLINE", raising=False)

    calls = []

    def fake_urlopen(req, timeout=1.0):
        calls.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp({
            "answers": {
                "create_prompt": {"type": "noul", "noul": 0.88},
                "create_plan": {"type": "noul", "noul": 0.10},
                "use_skills": {"type": "noul", "noul": 0.05},
            },
            "usage": {"cost_details": {"upstream_inference_cost": 0.00002}},
        })

    monkeypatch.setattr(prompt_shim.urllib.request, "urlopen", fake_urlopen)
    rules = prompt_shim.load_rules(rpath)

    # 1. Layer 1 hits -> fallback mode skips Jev (0 HTTP calls)
    r_l1 = prompt_shim.evaluate("Create a prompt for code review", rules=rules)
    assert r_l1["source"] == "yaml" and len(calls) == 0

    # 2. Natural-language phrasing misses Layer 1 -> fallback calls Jev!
    nl_prompt = "Help me word instructions for a background coding agent that triages alerts"
    r_l2 = prompt_shim.evaluate(nl_prompt, rules=rules)
    assert len(calls) == 1
    assert r_l2["matched"] and r_l2["source"] == "jev"
    assert r_l2["intents"] == ["create_prompt"]
    assert r_l2["active_practices"] == ["delusional_amplifier", "lauren_tan_verification", "ponytail_default"]
    assert r_l2["jev"]["cache"] == "miss"

    # 3. Repeat prompt hits L2 SQLite cache (still 1 HTTP call total)
    r_cached = prompt_shim.evaluate(nl_prompt, rules=rules)
    assert len(calls) == 1
    assert r_cached["jev"]["cache"] == "hit"
    assert r_cached["active_practices"] == ["delusional_amplifier", "lauren_tan_verification", "ponytail_default"]

    # 4. Contradiction still strips practice on Jev-matched prompt
    nl_no_delus = "Help me word instructions for a background agent, don't make it delusional"
    r_opt = prompt_shim.evaluate(nl_no_delus, rules=rules)
    assert len(calls) == 2
    assert r_opt["active_practices"] == ["lauren_tan_verification", "ponytail_default"]
    assert r_opt["suppressed_practices"] == ["delusional_amplifier"]

    # 5. Editing YAML changes rules hash -> auto-invalidates cache for original prompt
    prompt_shim.set_enabled("use_skills", False, path=rpath)
    rules2 = prompt_shim.load_rules(rpath)
    assert rules2["hash"] != rules["hash"]
    r_reval = prompt_shim.evaluate(nl_prompt, rules=rules2)
    assert len(calls) == 3 and r_reval["jev"]["cache"] == "miss"


def test_layer2_jev_fail_open_on_error(monkeypatch, tmp_path):
    monkeypatch.setenv("WSL_T3_SHIM_CACHE_PATH", str(tmp_path / "c.sqlite3"))
    monkeypatch.setenv("JEV_API_KEY", "sk-test-jev")
    monkeypatch.delenv("WSL_T3_SHIM_OFFLINE", raising=False)
    monkeypatch.delenv("SKILLROUTE_OFFLINE", raising=False)

    def boom(req, timeout=1.0):
        raise urllib.error.URLError("network down")

    monkeypatch.setattr(prompt_shim.urllib.request, "urlopen", boom)
    rules = prompt_shim.load_rules()

    # Jev fails -> degraded=True, never raises, returns empty gracefully
    res = prompt_shim.evaluate("Help me phrase directions for a bot", rules=rules)
    assert res["intents"] == [] and res["active_practices"] == ["ponytail_default"]  # fail-open: always_on only
    assert res["jev"]["degraded"] is True

    # Augment mode with Layer 1 hit + Jev failure -> Layer 1 still succeeds!
    res2 = prompt_shim.evaluate("Create a prompt for an agent", rules=rules, mode_override="augment")
    assert res2["matched"] and res2["source"] == "yaml"
    assert res2["jev"]["degraded"] is True


def test_host_adapters_and_subprocess_cli():
    rules = prompt_shim.load_rules()

    # Claude / Codex
    out_claude = prompt_shim.handle_host_payload(
        "claude",
        json.dumps({"prompt": "Create a prompt for testing", "hook_event_name": "UserPromptSubmit"}),
        rules=rules,
        offline=True,
    )
    assert out_claude["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "Lauren Tan Verification" in out_claude["hookSpecificOutput"]["additionalContext"]

    # Antigravity: invocationNum == 0 injects; invocationNum == 1 is silent no-op
    out_agy0 = prompt_shim.handle_host_payload(
        "antigravity",
        json.dumps({"invocationNum": 0, "lastUserInput": "Create a prompt for testing"}),
        rules=rules,
        offline=True,
    )
    assert "injectSteps" in out_agy0
    assert "Delusional Amplifier" in out_agy0["injectSteps"][0]["systemMessage"]["systemMessage"]

    out_agy1 = prompt_shim.handle_host_payload(
        "antigravity",
        json.dumps({"invocationNum": 1, "lastUserInput": "Create a prompt for testing"}),
        rules=rules,
        offline=True,
    )
    assert out_agy1 == {}

    # Hermes
    out_hermes = prompt_shim.handle_host_payload(
        "hermes",
        json.dumps({"hook_event_name": "pre_llm_call", "extra": {"user_message": "Create a prompt for testing"}}),
        rules=rules,
        offline=True,
    )
    assert "context" in out_hermes and "Lauren Tan Verification" in out_hermes["context"]

    # Pi
    out_pi = prompt_shim.handle_host_payload(
        "pi",
        json.dumps({"prompt": "Create a prompt for testing"}),
        rules=rules,
        offline=True,
    )
    assert out_pi["intents"] == ["create_prompt"]
    assert "Delusional Amplifier" in out_pi["text"]

    # Direct subprocess invocation (`python -I -m wsl_t3.prompt_shim --host claude --offline`)
    r = subprocess.run(
        [sys.executable, "-I", "-m", "wsl_t3.prompt_shim", "--host", "claude", "--offline"],
        input=json.dumps({"prompt": "Design a prompt for PR triage"}),
        capture_output=True,
        text=True,
        check=True,
    )
    parsed = json.loads(r.stdout)
    assert "Lauren Tan Verification" in parsed["hookSpecificOutput"]["additionalContext"]


def test_enable_disable_manipulation(tmp_path):
    rpath = _isolated_rules(tmp_path)
    prompt_shim.set_enabled("delusional_amplifier", False, path=rpath)
    rules = prompt_shim.load_rules(rpath)
    res = prompt_shim.evaluate("Create a prompt for triage", rules=rules, offline=True)
    assert res["active_practices"] == ["lauren_tan_verification", "ponytail_default"]

    prompt_shim.set_enabled("delusional_amplifier", True, path=rpath)
    rules = prompt_shim.load_rules(rpath)
    res2 = prompt_shim.evaluate("Create a prompt for triage", rules=rules, offline=True)
    assert res2["active_practices"] == ["delusional_amplifier", "lauren_tan_verification", "ponytail_default"]
    prompt_shim.set_enabled("ponytail_default", False, path=rpath)
    res3 = prompt_shim.evaluate("What port does the dev server listen on?", rules=prompt_shim.load_rules(rpath), offline=True)
    assert not res3["matched"] and res3["active_practices"] == []


def test_multihost_harness_install_and_preservation(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for rel in (
        ".agents/skills",
        ".claude/skills",
        ".codex/skills",
        ".gemini/config",
        ".pi/agent/skills",
        ".hermes/skills/productivity",
        ".local/bin",
    ):
        (home / rel).mkdir(parents=True, exist_ok=True)

    # Seed existing user hooks in Claude, Codex, Antigravity, and Hermes
    (home / ".claude/settings.json").write_text(json.dumps({
        "hooks": {"SessionStart": [{"matcher": "", "hooks": [{"type": "command", "command": "user-start"}]}]}
    }))
    (home / ".codex/hooks.json").write_text(json.dumps({
        "hooks": {"SessionStart": [{"matcher": "", "hooks": [{"type": "command", "command": "gh-axi"}]}]}
    }))
    (home / ".gemini/config/hooks.json").write_text(json.dumps({
        "user-custom-hook": {"Stop": [{"type": "command", "command": "echo bye"}]}
    }))
    (home / ".hermes/config.yaml").write_text(yaml.safe_dump({
        "model": "claude-sonnet",
        "hooks": {"on_session_start": [{"command": "echo hi", "timeout": 5}]},
    }))

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    cfg = config.load()
    out = harness.install(cfg)
    assert "merge hooks" in out

    # Claude preserves user hook and adds UserPromptSubmit
    claude_cfg = json.loads((home / ".claude/settings.json").read_text())
    assert claude_cfg["hooks"]["SessionStart"][0]["hooks"][0]["command"] == "user-start"
    assert any("prompt_shim --host claude" in h["command"] for g in claude_cfg["hooks"]["UserPromptSubmit"] for h in g["hooks"])

    # Codex preserves gh-axi and adds UserPromptSubmit
    codex_cfg = json.loads((home / ".codex/hooks.json").read_text())
    assert codex_cfg["hooks"]["SessionStart"][0]["hooks"][0]["command"] == "gh-axi"
    assert any("prompt_shim --host codex" in h["command"] for g in codex_cfg["hooks"]["UserPromptSubmit"] for h in g["hooks"])

    # Antigravity preserves user-custom-hook and adds wsl-t3-prompt-shim
    agy_cfg = json.loads((home / ".gemini/config/hooks.json").read_text())
    assert "user-custom-hook" in agy_cfg
    assert "wsl-t3-prompt-shim" in agy_cfg
    assert "prompt_shim --host antigravity" in agy_cfg["wsl-t3-prompt-shim"]["PreInvocation"][0]["command"]

    # Pi extension symlinked
    pi_ext = home / ".pi/agent/extensions/wsl-t3-prompt-shim.mjs"
    assert pi_ext.is_symlink() and pi_ext.resolve().name == "wsl-t3-prompt-shim.mjs"

    # Hermes preserves model + on_session_start and adds pre_llm_call
    hermes_cfg = yaml.safe_load((home / ".hermes/config.yaml").read_text())
    assert hermes_cfg["model"] == "claude-sonnet"
    assert hermes_cfg["hooks"]["on_session_start"][0]["command"] == "echo hi"
    assert any("prompt_shim --host hermes" in e["command"] for e in hermes_cfg["hooks"]["pre_llm_call"])

    # Idempotency: second install reports all ok
    rows = harness.status(cfg)
    assert all(s == "ok" for _, s, _ in rows), rows
