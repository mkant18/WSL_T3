"""Config: config.yaml + optional .env. State/staged dirs overridable via env for tests."""
import copy
import json
import os
from pathlib import Path

ROOT = Path(os.environ.get("WSL_T3_HOME") or Path(__file__).resolve().parents[2])

_TELEMETRY_DEFAULTS = {
    "sources": [
        {"host": "claude", "glob": "~/.claude/projects/**/*.jsonl"},
        {"host": "codex", "glob": "~/.codex/sessions/**/*.jsonl"},
    ],
    "exclude_globs": ["/tmp/*", "*-tmp-*", "*scratch*", "*subagents*", "*verification*"],
    "respect_project_exclude": True,
    "embedder": "auto",
    "fastembed_model": "BAAI/bge-small-en-v1.5",
    "allow_model_download": False,
    "tfidf_threshold": 0.35,
    "fastembed_threshold": 0.72,
    "min_cluster_sessions": 2,
    "audit_max_input_tokens": 4000,
    "audit_interval_days": 7,
    "audit_due_clusters": 3,
    "window_max_tokens": 150,
    "eval_min_turns": 10,
    "eval_health_drop": 5.0,
    "eval_win_drop_ratio": 0.6,
}


def _set_source_glob(sources, host, glob_pat):
    for entry in sources:
        if entry.get("host") == host:
            entry["glob"] = glob_pat
            return
    sources.append({"host": host, "glob": glob_pat})


def _apply_telemetry_defaults_and_env(cfg):
    t = cfg.get("telemetry")
    if t is None:  # bare `telemetry:` in YAML
        t = cfg["telemetry"] = {}
    if not isinstance(t, dict):
        raise SystemExit("config.yaml: 'telemetry' must be a mapping")
    for k, v in _TELEMETRY_DEFAULTS.items():
        if t.get(k) is None:
            t[k] = copy.deepcopy(v)
    if os.environ.get("WSL_T3_TELEMETRY_SOURCES_JSON"):
        try:
            sources = json.loads(os.environ["WSL_T3_TELEMETRY_SOURCES_JSON"])
        except ValueError as e:
            raise SystemExit(f"WSL_T3_TELEMETRY_SOURCES_JSON is not valid JSON: {e}")
        if not isinstance(sources, list) or not all(isinstance(s, dict) for s in sources):
            raise SystemExit("WSL_T3_TELEMETRY_SOURCES_JSON must be a JSON list of {host, glob} objects")
        t["sources"] = sources
    if os.environ.get("WSL_T3_TELEMETRY_CLAUDE_GLOB"):
        _set_source_glob(t["sources"], "claude", os.environ["WSL_T3_TELEMETRY_CLAUDE_GLOB"])
    if os.environ.get("WSL_T3_TELEMETRY_CODEX_GLOB"):
        _set_source_glob(t["sources"], "codex", os.environ["WSL_T3_TELEMETRY_CODEX_GLOB"])
    if "WSL_T3_TELEMETRY_EXCLUDE_GLOBS" in os.environ:
        t["exclude_globs"] = [g for g in os.environ["WSL_T3_TELEMETRY_EXCLUDE_GLOBS"].split(":") if g]
    if "WSL_T3_TELEMETRY_RESPECT_PROJECT_EXCLUDE" in os.environ:
        t["respect_project_exclude"] = os.environ["WSL_T3_TELEMETRY_RESPECT_PROJECT_EXCLUDE"].lower() not in (
            "0", "false", "no", ""
        )


_SKILLOPT_DEFAULTS = {
    "edit_budget_skill": 3,
    "edit_budget_shim": 2,
    "edit_budget_telemetry": 2,
    "max_skill_tokens": 400,
    "min_skill_sessions": 3,
    "tie_breaker": "shorter",
    "require_no_regression": True,
    "provenance_marker": "[wsl-t3:opt:v1]",
    "meta_skill_path": "state/skillopt/meta_skill.md",
    "candidates_dir": "state/candidates",
    "sleep_max_input_tokens": 4000,
    "slow_update_interval_days": 7,
    "file_degraded_issue": True,
}


def _apply_skillopt_defaults(cfg):
    so = cfg.get("skillopt")
    if so is None:
        so = cfg["skillopt"] = {}
    if not isinstance(so, dict):
        raise SystemExit("config.yaml: 'skillopt' must be a mapping")
    for k, v in _SKILLOPT_DEFAULTS.items():
        if so.get(k) is None:
            so[k] = copy.deepcopy(v)


def _load_env():
    f = ROOT / ".env"
    if f.exists():
        for line in f.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def load():
    import yaml
    _load_env()
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    p = cfg["paths"]
    for k, default in (
        ("codex_hooks", "~/.codex/hooks.json"),
        ("codex_config", "~/.codex/config.toml"),
        ("antigravity_hooks", "~/.gemini/config/hooks.json"),
        ("antigravity_mcp", "~/.gemini/config/mcp_config.json"),
        ("pi_extensions_dir", "~/.pi/agent/extensions"),
        ("pi_mcp", "~/.pi/agent/mcp.json"),
        ("hermes_config", "~/.hermes/config.yaml"),
        ("mcp_servers", "harness/mcp_servers.yaml"),
        ("prompt_practices", "harness/prompt_practices.yaml"),
        ("telemetry_rules", "harness/telemetry_rules.yaml"),
    ):
        p.setdefault(k, default)
    for k, v in list(p.items()):
        if k == "skill_hosts" or isinstance(v, list):
            p[k] = [Path(x).expanduser() for x in v]
        else:
            q = Path(v).expanduser()
            p[k] = q if q.is_absolute() else ROOT / q
    if os.environ.get("WSL_T3_SHIM_RULES"):
        p["prompt_practices"] = Path(os.environ["WSL_T3_SHIM_RULES"]).expanduser()
    if os.environ.get("WSL_T3_TELEMETRY_RULES"):
        p["telemetry_rules"] = Path(os.environ["WSL_T3_TELEMETRY_RULES"]).expanduser()
    if os.environ.get("WSL_T3_PROJECTS_ROOT"):
        p["projects_root"] = Path(os.environ["WSL_T3_PROJECTS_ROOT"])
    if os.environ.get("WSL_T3_STATE_DIR"):
        p["state_dir"] = Path(os.environ["WSL_T3_STATE_DIR"])
    if os.environ.get("WSL_T3_STAGED_DIR"):
        p["staged_dir"] = Path(os.environ["WSL_T3_STAGED_DIR"])
    if os.environ.get("WSL_T3_COOKIES_BROWSER") is not None:
        cfg["acquire"]["cookies_browser"] = os.environ["WSL_T3_COOKIES_BROWSER"]
    _apply_telemetry_defaults_and_env(cfg)
    _apply_skillopt_defaults(cfg)
    p["state_dir"].mkdir(parents=True, exist_ok=True)
    cfg["root"] = ROOT
    return cfg
