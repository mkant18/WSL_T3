import hashlib
import json
import tomllib
from pathlib import Path

import yaml

from wsl_t3 import doctor, harness, prompt_shim, shim_review


# ---- Pillar 2: Harness-managed 5-host MCP sync & doctor ----

def test_mcp_mergers_preserve_user_entries_and_support_rollback():
    svrs = {
        "context7": {"id": "context7", "command": "npx", "args": ["-y", "@upstash/context7-mcp"], "env": {}, "hosts": list(harness.MCP_HOSTS)},
        "wsl-t3-memory": {"id": "wsl-t3-memory", "command": "/repo/.venv/bin/python", "args": ["-I", "-m", "wsl_t3.memory_mcp"], "env": {"FOO": "bar"}, "hosts": list(harness.MCP_HOSTS)},
    }

    # JSON (Claude): keeps existing user `skills-gateway` and user-owned `context7`, manages `wsl-t3-memory`
    managed_j = {}
    existing_j = {"mcpServers": {"skills-gateway": {"command": "python3", "args": ["sg.py"]}, "context7": {"command": "custom"}}}
    merged_j = harness.merge_json_mcp(existing_j, svrs, "claude", managed=managed_j)
    assert merged_j["mcpServers"]["skills-gateway"]["command"] == "python3"
    assert merged_j["mcpServers"]["context7"]["command"] == "custom"  # user-owned not overwritten
    assert merged_j["mcpServers"]["wsl-t3-memory"]["type"] == "stdio"
    assert managed_j["servers"] == ["wsl-t3-memory"]
    # Idempotency
    assert harness.merge_json_mcp(merged_j, svrs, "claude", managed=dict(managed_j)) == merged_j
    # Rollback: removing wsl-t3-memory cleans it up while leaving user entries untouched
    rolled_j = harness.merge_json_mcp(merged_j, {"context7": svrs["context7"]}, "claude", managed=managed_j)
    assert "wsl-t3-memory" not in rolled_j["mcpServers"] and "context7" in rolled_j["mcpServers"] and "skills-gateway" in rolled_j["mcpServers"]

    # YAML (Hermes)
    managed_y = {}
    existing_y = {"mcp_servers": {"nsb": {"command": "doppler", "args": ["run", "--", "nsb-mcp"]}}}
    merged_y = harness.merge_yaml_mcp(existing_y, svrs, "hermes", managed=managed_y)
    assert set(merged_y["mcp_servers"]) == {"nsb", "context7", "wsl-t3-memory"}
    assert managed_y["servers"] == ["context7", "wsl-t3-memory"]

    # TOML (Codex): preserves comments + user-owned context7 url, manages wsl-t3-memory, validates with tomllib
    existing_t = (
        "# user comment\n"
        "[mcp_servers.context7]\n"
        'url = "https://mcp.context7.com/mcp"\n'
    )
    managed_t = {}
    merged_t = harness.merge_toml_mcp(existing_t, svrs, "codex", managed=managed_t)
    assert "# user comment" in merged_t
    parsed = tomllib.loads(merged_t)
    assert parsed["mcp_servers"]["context7"]["url"] == "https://mcp.context7.com/mcp"
    assert parsed["mcp_servers"]["wsl-t3-memory"]["command"] == "/repo/.venv/bin/python"
    assert parsed["mcp_servers"]["wsl-t3-memory"]["env"]["FOO"] == "bar"
    assert managed_t["servers"] == ["wsl-t3-memory"]
    # Idempotent
    assert harness.merge_toml_mcp(merged_t, svrs, "codex", managed=dict(managed_t)) == merged_t
    # Rollback removes only managed block
    rolled_t = harness.merge_toml_mcp(merged_t, {}, "codex", managed=managed_t)
    parsed_r = tomllib.loads(rolled_t)
    assert "wsl-t3-memory" not in parsed_r["mcp_servers"] and "context7" in parsed_r["mcp_servers"]


def test_doppler_wrapper_in_load_mcp_servers(cfg, tmp_path):
    f = tmp_path / "mcp.yaml"
    f.write_text(yaml.safe_dump({
        "version": 1,
        "servers": {
            "sec": {
                "enabled": True,
                "command": "my-mcp",
                "args": ["--serve"],
                "doppler": {"project": "my-proj", "config": "dev"},
                "hosts": ["claude"],
            }
        }
    }))
    cfg["paths"]["mcp_servers"] = f
    loaded = harness.load_mcp_servers(cfg)
    assert loaded["sec"]["command"] == "doppler"
    assert loaded["sec"]["args"] == ["run", "-p", "my-proj", "-c", "dev", "--", "my-mcp", "--serve"]


def test_doctor_mcp_multi_host_and_t3_builtin(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".pi" / "agent").mkdir(parents=True)
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"context7": {"command": "npx"}}}))
    # Missing on pi -> warns naming pi
    ok, detail = doctor._context7_check()
    assert not ok and "pi" in detail and "wsl-t3 sync" in detail
    # Add on pi -> ok across both hosts
    (tmp_path / ".pi" / "agent" / "mcp.json").write_text(json.dumps({"mcpServers": {"context7": {"command": "npx"}}}))
    ok2, detail2 = doctor._context7_check()
    assert ok2 and "~/.claude.json" in detail2 and "~/.pi/agent/mcp.json" in detail2
    # T3 builtin recognized when .t3 + env present
    (tmp_path / ".t3").mkdir()
    monkeypatch.setenv("T3_CODE_SESSION", "1")
    ok3, detail3 = doctor._context7_check()
    assert ok3 and "t3-builtin" in detail3


# ---- Pillar 4: Shim element coverage, silent-gap detection & behavioral adherence ----

def test_shim_coverage_audit_passes_live_rules():
    rules = prompt_shim.load_rules()
    res = shim_review.coverage_audit(rules)
    assert res["ok"], res
    assert res["enabled_intents"] >= 10 and res["enabled_practices"] >= 10
    assert not res["missing_corpus_pos"] and not res["missing_corpus_neg"]
    assert not res["orphan_practices"] and not res["cwd_failures"]
    assert not res["ponytail_failures"] and not res["host_adapter_failures"]


def test_silent_hook_gaps_and_behavioral_adherence(cfg, tmp_path):
    rules = prompt_shim.load_rules()
    proj = tmp_path / "claude_proj" / "myproj"
    proj.mkdir(parents=True)

    p1 = "Integrate with the Stripe SDK to handle webhooks"
    p2 = "Fix this failing test in auth.py"
    p3 = "Create a plan to refactor the billing service"
    sha = lambda s: hashlib.sha1(s.encode()).hexdigest()[:12]

    # Session 1 (s1): logged p1 (with context7 call -> adheres to docs_before_api) and p2 (Edit BEFORE Bash -> violates repro_first!)
    s1 = proj / "s1.jsonl"
    s1.write_text("\n".join(json.dumps(x) for x in [
        {"type": "user", "message": {"role": "user", "content": p1}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "mcp__context7__query-docs", "input": {}},
            {"type": "text", "text": "Active practices: Docs Before API, Ponytail\nDone."},
        ]}},
        {"type": "user", "message": {"role": "user", "content": p2}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "Edit", "input": {}},
            {"type": "tool_use", "name": "Bash", "input": {}},
            {"type": "text", "text": "Fixed it."},
        ]}},
        {"type": "user", "message": {"role": "user", "content": p3}},
        {"type": "assistant", "message": {"role": "assistant", "content": "Here is the plan."}},
    ]) + "\n")

    # Only p1 and p2 are logged in shim_inject.jsonl; p3 is a silent gap!
    rows = [
        {"ts": 1000.0, "host": "claude", "session_id": "s1", "turn_sha": sha(p1), "source": "yaml",
         "intents": ["use_library_api"], "practices": ["docs_before_api", "ponytail_default"], "tokens": 120},
        {"ts": 1001.0, "host": "claude", "session_id": "s1", "turn_sha": sha(p2), "source": "yaml",
         "intents": ["fix_bug"], "practices": ["repro_first", "prove_it_works"], "tokens": 140},
    ]

    gaps = shim_review.silent_hook_gaps(cfg, rows, rules, since_ts=0.0, projects_dir=tmp_path / "claude_proj", sources=[])
    assert gaps["hosts"]["claude"]["expected"] == 3
    assert gaps["hosts"]["claude"]["logged"] == 2
    assert gaps["hosts"]["claude"]["missing"] == 1

    util = shim_review.element_utilization_and_adherence(cfg, rows, rules, projects_dir=tmp_path / "claude_proj", sources=[])
    assert util["adherence"]["docs_before_api"] == {"checked": 1, "adhered": 1, "rate": 1.0}
    assert util["adherence"]["repro_first"] == {"checked": 1, "adhered": 0, "rate": 0.0}
    assert util["adherence"]["prove_it_works"] == {"checked": 1, "adhered": 1, "rate": 1.0}


def test_doctor_context7_follows_yaml_disabled_flag(cfg, tmp_path, monkeypatch):
    # A context7 declaration disabled in harness/mcp_servers.yaml is not managed, so doctor must not warn about it.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("WSL_T3_DISABLE_CLAUDE_CLI", "1")
    mcp_file = tmp_path / "mcp_servers.yaml"
    mcp_file.write_text(yaml.safe_dump({"version": 1, "servers": {"context7": {"enabled": False, "command": "npx", "args": []}}}))
    cfg["paths"]["mcp_servers"] = mcp_file
    rows = doctor.checks(cfg, offline=True)
    assert not [r for r in rows if r[0] == "mcp context7"], rows


def test_load_mcp_servers_rejects_non_list_args_without_crashing(cfg, tmp_path):
    f = tmp_path / "mcp_bad.yaml"
    f.write_text(
        "version: 1\nservers:\n"
        "  bad_num:\n    command: x\n    args: 5\n"
        "  bad_str:\n    command: y\n    args: '-y pkg'\n"
        "  good:\n    command: z\n    args: ['--serve']\n"
    )
    cfg["paths"]["mcp_servers"] = f
    loaded = harness.load_mcp_servers(cfg)
    assert set(loaded) == {"good"}
    assert loaded["good"]["args"] == ["--serve"]


def test_load_mcp_servers_skips_incomplete_doppler_block_with_warning(cfg, tmp_path, capsys):
    f = tmp_path / "mcp_doppler.yaml"
    f.write_text(
        "version: 1\nservers:\n"
        "  no_config:\n    command: a\n    args: ['--x']\n    doppler: {project: p}\n"
        "  no_project:\n    command: b\n    args: ['--y']\n    doppler: {config: dev}\n"
        "  good:\n    command: c\n    args: ['--z']\n"
    )
    cfg["paths"]["mcp_servers"] = f
    loaded = harness.load_mcp_servers(cfg)
    # Never run unwrapped (the wrapped command is what injects the secret): skip instead.
    assert set(loaded) == {"good"}
    assert loaded["good"]["command"] == "c"
    err = capsys.readouterr().err
    assert "'no_config'" in err and "'no_project'" in err and "skipped" in err


def test_codex_merge_self_heals_when_managed_end_marker_was_deleted():
    # Regression: a hand-deleted END marker used to leave the old table behind, so the next merge appended a
    # duplicate [mcp_servers.<id>] header, failed tomllib validation, and warned on every run.
    svrs = {"wsl-t3-memory": {"id": "wsl-t3-memory", "command": "/repo/.venv/bin/python", "args": ["-m", "wsl_t3.memory_mcp"],
                              "env": {"FOO": "bar"}, "hosts": ["codex"]}}
    managed = {}
    merged = harness.merge_toml_mcp('[profiles.work]\nmodel = "x"\n', svrs, "codex", managed=managed)
    broken = merged.replace("# END wsl-t3 managed mcp_servers.wsl-t3-memory\n", "")
    assert "# END" not in broken and "# BEGIN wsl-t3 managed mcp_servers.wsl-t3-memory" in broken
    warnings = []
    healed = harness.merge_toml_mcp(broken, svrs, "codex", managed=managed, warn=warnings.append)
    assert warnings == []
    parsed = tomllib.loads(healed)
    assert parsed["mcp_servers"]["wsl-t3-memory"]["env"]["FOO"] == "bar"
    assert parsed["profiles"]["work"]["model"] == "x"
    assert healed.count("[mcp_servers.wsl-t3-memory]") == 1
    assert healed.count("# BEGIN wsl-t3 managed mcp_servers.wsl-t3-memory") == 1
    # rollback also works on the damaged block and keeps the user's table
    rolled = harness.merge_toml_mcp(broken, {}, "codex", managed=managed)
    parsed_r = tomllib.loads(rolled)
    assert "wsl-t3-memory" not in parsed_r.get("mcp_servers", {})
    assert parsed_r["profiles"]["work"]["model"] == "x"
    assert "wsl-t3 managed" not in rolled


def test_repo_declares_codemode_bridge_with_doppler_held_token(cfg):
    """The real harness/mcp_servers.yaml ships the Cloudflare Code Mode Worker as a stdio bridge:
    token comes from Doppler at launch, never a literal in any host config."""
    cfg["paths"]["mcp_servers"] = cfg["root"] / "harness" / "mcp_servers.yaml"
    s = harness.load_mcp_servers(cfg)["codemode"]
    assert s["command"] == "doppler"
    assert s["args"][:6] == ["run", "-p", "local_runner", "-c", "dev_agent_claude", "--"]
    script = s["args"][-1]
    assert "exec mcp-remote https://codemode-mcp.michaelkantercpc.workers.dev/mcp" in script
    assert "--transport http-only" in script and "$CODEMODE_MCP_TOKEN" in script
    assert "${" not in script  # Claude Code expands ${VAR} at config load (warns, may blank it); sh must do it
    assert not any(len(a) >= 64 and all(c in "0123456789abcdef" for c in a) for a in s["args"])  # no hex token literal
    assert set(s["hosts"]) == set(harness.MCP_HOSTS)
    entry = harness._mcp_entry_for_host(s, "claude")
    assert entry["type"] == "stdio" and entry["command"] == "doppler"


def test_codemode_instruction_routes_tools_and_stays_small():
    from wsl_t3 import tokens
    text = (Path(__file__).resolve().parents[1] / "harness" / "instructions" / "codemode.md").read_text()
    for needle in ("mcp__codemode__code", "ctx_batch_execute", "mcp__web__fetch"):
        assert needle in text
    assert tokens.count(text) <= 150
