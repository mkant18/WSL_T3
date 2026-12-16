"""wsl-t3 doctor: verifies local deps, env, Notion connectivity, harness symlinks."""
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import time
import tomllib
from pathlib import Path

import yaml

from . import harness, judge, profiles, prompt_shim, telemetry, tokens
from .store import Store

CONTEXT_MODE_PIN = "714a05e"


def _which(c):
    return shutil.which(c)


def _run(cmd, t=25):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=t)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as e:
        return 99, str(e)


# ---- context-mode pilot plugin (offline: local files only) ----

def _cm_bundle_dir() -> Path:
    # Same resolution as scripts/context-mode-mcp and the hook wrapper.
    env = os.environ.get("CONTEXT_MODE_BUNDLE_DIR")
    return Path(env) if env else Path.home() / ".local/share/wsl_t3/plugins/context-mode" / CONTEXT_MODE_PIN


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _cm_lock_pairs(lock: dict) -> list:
    """(relpath, sha256) from lock["bundle_hashes"]: either {path: sha} or [{"path": ..., "sha256": ...}]."""
    bh = lock.get("bundle_hashes") or {}
    if isinstance(bh, dict):
        return [(str(k), str(v).lower()) for k, v in bh.items()]
    if isinstance(bh, list):
        return [(str(e["path"]), str(e["sha256"]).lower()) for e in bh
                if isinstance(e, dict) and "path" in e and "sha256" in e]
    return []


def _cm_sha256sums(path: Path) -> list:
    """(relpath, sha256) from a sha256sum-format file: '<hex>  <relpath>' per line."""
    pairs = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise ValueError(f"bad SHA256SUMS line: {line[:60]}")
        pairs.append((parts[1].strip().lstrip("*"), parts[0].lower()))
    return pairs


def _cm_drift(bundle: Path, pairs: list) -> list:
    root = bundle.resolve()
    drift = []
    for rel, want in pairs:
        try:
            p = (bundle / rel).resolve()
            p.relative_to(root)
        except (ValueError, OSError, RuntimeError):
            drift.append(f"{rel} outside bundle")
            continue
        if not p.is_file():
            drift.append(f"{rel} missing")
        elif _sha256(p) != want:
            drift.append(f"{rel} hash drift")
    return drift


def _cm_unmanaged_dupes(base: Path, max_depth: int = 6, max_hits: int = 5) -> list:
    """Directories named context-mode under ~/.claude/plugins (the managed bundle lives outside it)."""
    hits = []
    if not base.is_dir():
        return hits
    base_len = len(base.parts)
    for dp, dns, _ in os.walk(base):
        depth = len(Path(dp).parts) - base_len
        for d in dns:
            if d == "context-mode":
                hits.append(os.path.join(dp, d))
        dns[:] = [d for d in dns if d != "context-mode" and depth < max_depth]
        if len(hits) >= max_hits:
            break
    return hits


def _context_mode_check(cfg):
    """Returns (status, detail); status is 'ok', 'warn' or 'fail'."""
    lock_path = cfg["root"] / "harness/plugins/context-mode.lock.json"
    lock = {}
    if lock_path.exists():
        try:
            lock = json.loads(lock_path.read_text())
            if not isinstance(lock, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError) as e:
            return "fail", f"lock unreadable: {str(e)[:100]}"

    problems = []
    dupes = _cm_unmanaged_dupes(Path.home() / ".claude/plugins")
    if dupes:
        problems.append(f"unmanaged context-mode duplicate(s): {', '.join(dupes[:3])}")

    bundle = _cm_bundle_dir()
    if not bundle.is_dir():
        if problems:
            return "fail", "; ".join(problems)[:200]
        return "warn", f"{CONTEXT_MODE_PIN} not materialized ({bundle})"

    pairs = _cm_lock_pairs(lock)
    sums = bundle / "SHA256SUMS"
    try:
        if sums.is_file():
            pairs += _cm_sha256sums(sums)
    except (OSError, ValueError) as e:
        problems.append(f"SHA256SUMS unreadable: {str(e)[:80]}")
    pairs = list(dict.fromkeys(pairs))  # same file may be listed by both sources
    if not pairs:
        problems.append("no SHA256SUMS or lock bundle_hashes to verify against")
    else:
        drift = _cm_drift(bundle, pairs)
        if drift:
            problems.append(f"{len(drift)} bundle file(s) drifted: {', '.join(drift[:3])}")

    if problems:
        return "fail", "; ".join(problems)[:200]
    return "ok", f"{CONTEXT_MODE_PIN} verified ({len(pairs)} hashes), no unmanaged duplicates"


# ---- AI stack checks (offline: local files + at most one local `--version` exec) ----

# Skills published in github.com/mattpocock/skills (31 current core+misc + legacy names; counted by directory name).
MATTPOCOCK_SKILLS = frozenset({
    "ask-matt", "code-review", "codebase-design", "diagnosing-bugs", "domain-modeling",
    "git-guardrails-claude-code", "grill-me", "grill-with-docs", "grilling", "handoff",
    "implement", "implement-spec", "improve-codebase-architecture", "migrate-to-shoehorn",
    "pr", "prototype", "research", "retro", "scaffold-exercises", "setup-matt-pocock-skills",
    "setup-pre-commit", "tdd", "teach", "to-questionnaire", "to-spec", "to-tickets",
    "triage", "wait-what", "wayfinder", "wizard", "writing-for-agents",
})
GUARDRAIL_HOOKS = ("guard_destructive", "stop_verify")


def _read_json(path: Path):
    try:
        d = json.loads(path.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _ponytail_check():
    f = Path.home() / ".agents/skills/ponytail/SKILL.md"
    if f.is_file():
        return True, str(f)
    return False, f"missing {f} -> install the ponytail skill into ~/.agents/skills/ponytail"


def _mattpocock_check():
    home = Path.home()
    roots = [home / ".agents/skills", home / ".claude/skills"]
    found = set()
    for root in roots:
        try:
            for d in root.iterdir():
                if d.name in MATTPOCOCK_SKILLS and (d / "SKILL.md").is_file():
                    found.add(d.name)
        except OSError:
            continue
    # Claude plugin marketplace/cache copy of the pack (bounded walk, local only)
    plug = home / ".claude/plugins"
    for sub in ("marketplaces", "cache"):
        base = plug / sub
        if not base.is_dir():
            continue
        base_len = len(base.parts)
        for dp, dns, fns in os.walk(base):
            if len(Path(dp).parts) - base_len > 5:
                dns[:] = []
                continue
            dns[:] = [d for d in dns if d not in (".git", "node_modules")]
            if "SKILL.md" in fns and Path(dp).name in MATTPOCOCK_SKILLS:
                found.add(Path(dp).name)
    if found:
        return True, f"{len(found)} installed ({', '.join(sorted(found)[:6])}{', ...' if len(found) > 6 else ''})"
    return False, "none found -> npx skills@latest add mattpocock/skills"


def _ast_grep_check():
    """`ast-grep` is unambiguous; bare `sg` may be util-linux/shadow `sg`, so it must identify as ast-grep."""
    for name in ("ast-grep", "sg"):
        w = _which(name)
        if not w:
            continue
        try:
            r = subprocess.run([w, "--version"], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
            out = (r.stdout + r.stderr).strip()
        except Exception:
            continue
        if "ast-grep" in out.lower():
            return True, f"{w} ({out.splitlines()[0][:40]})"
    return False, "missing -> npm i -g @ast-grep/cli (or cargo install ast-grep); note util-linux `sg` is not ast-grep"


def _read_yaml(path: Path):
    try:
        d = yaml.safe_load(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, yaml.YAMLError):
        return {}


def _read_toml(path: Path):
    try:
        d = tomllib.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _servers_contain(servers, needle: str) -> bool:
    n = needle.lower()
    return isinstance(servers, dict) and any(
        n in str(k).lower() or n in json.dumps(v).lower() for k, v in servers.items()
    )


def _host_has_mcp(host: str, sid: str, home: Path) -> tuple[bool, bool, str]:
    """Return (host_installed, server_present, label) for one host."""
    if host == "claude":
        installed = (home / ".claude").is_dir() or (home / ".claude.json").is_file()
        st = _read_json(home / ".claude/settings.json")
        if _servers_contain(st.get("mcpServers"), sid) or any(
            sid.lower() in str(k).lower() for k in (st.get("enabledPlugins") or {})
        ):
            return installed, True, "~/.claude/settings.json"
        cj = _read_json(home / ".claude.json")
        projects = cj.get("projects") if isinstance(cj.get("projects"), dict) else {}
        if _servers_contain(cj.get("mcpServers"), sid) or any(
            _servers_contain(pv.get("mcpServers"), sid) for pv in projects.values() if isinstance(pv, dict)
        ):
            return installed, True, "~/.claude.json"
        return installed, False, "~/.claude.json"
    if host == "codex":
        p = home / ".codex/config.toml"
        installed = p.parent.is_dir()
        return installed, _servers_contain(_read_toml(p).get("mcp_servers"), sid), "~/.codex/config.toml"
    if host == "antigravity":
        p = home / ".gemini/config/mcp_config.json"
        installed = p.parent.is_dir()
        return installed, _servers_contain(_read_json(p).get("mcpServers"), sid), "~/.gemini/config/mcp_config.json"
    if host == "pi":
        p = home / ".pi/agent/mcp.json"
        installed = p.parent.is_dir()
        return installed, _servers_contain(_read_json(p).get("mcpServers"), sid), "~/.pi/agent/mcp.json"
    if host == "hermes":
        p = home / ".hermes/config.yaml"
        installed = p.parent.is_dir()
        return installed, _servers_contain(_read_yaml(p).get("mcp_servers"), sid), "~/.hermes/config.yaml"
    return False, False, host


def _t3_injected_active(spec: dict | None = None, home: Path | None = None) -> bool:
    if not (spec or {}).get("t3_builtin"):
        return False
    h = home or Path.home()
    return (h / ".t3").is_dir() and bool(os.environ.get("T3_ACP_MCP_NODE") or os.environ.get("T3_CODE_SESSION"))


def _mcp_server_check(sid: str, spec: dict | None = None):
    """Verify one managed MCP server across all installed hosts (offline).
    Recognizes host-injected servers (e.g. T3 builtin) so doctor never warns falsely."""
    home = Path.home()
    hosts = (spec or {}).get("hosts") or list(harness.MCP_HOSTS)
    present_labels, missing_hosts, installed_count = [], [], 0
    for h in hosts:
        inst, has, label = _host_has_mcp(h, sid, home)
        if inst:
            installed_count += 1
            if has:
                present_labels.append(label)
            else:
                missing_hosts.append(h)
        elif has:
            present_labels.append(label)
    t3_active = _t3_injected_active(spec, home)
    t3_note = " + t3-builtin" if t3_active else ""
    cmd = (spec or {}).get("command")
    cmd_missing = bool(cmd and not (_which(cmd) or Path(cmd).is_file()))
    if not installed_count and not present_labels:
        if t3_active:
            return True, f"provided by T3 builtin ({sid})"
        return False, f"not configured ({sid}) -> run: wsl-t3 sync"
    if missing_hosts:
        if present_labels:
            return False, f"configured in {', '.join(present_labels)}; missing on {', '.join(missing_hosts)}{t3_note} -> run: wsl-t3 sync"
        return False, f"not configured ({sid} missing on {', '.join(missing_hosts)}{t3_note}) -> run: wsl-t3 sync"
    if cmd_missing:
        return False, f"configured in {', '.join(present_labels)} but command `{cmd}` not found on PATH"
    return True, f"configured in {', '.join(present_labels)}{t3_note}"


def _context7_check():
    return _mcp_server_check("context7", {"t3_builtin": True, "hosts": list(harness.MCP_HOSTS)})


def _guardrail_hooks_check():
    hooks = _read_json(Path.home() / ".claude/settings.json").get("hooks")
    blob = json.dumps(hooks).lower() if hooks else ""
    missing = [h for h in GUARDRAIL_HOOKS if h not in blob and h.replace("_", "-") not in blob]
    if not missing:
        return True, "guard_destructive + stop_verify wired in ~/.claude/settings.json"
    return False, f"not wired: {', '.join(missing)} -> run: wsl-t3 sync"


def checks(cfg, offline=False):
    p = cfg["paths"]
    out = []

    def add(name, ok, detail="", warn=False):
        out.append((name, "ok" if ok else ("warn" if warn else "FAIL"), detail))

    add("python", True, os.sys.version.split()[0])
    from . import resources
    try:
        sample = resources.status(cfg)
        detail = f"available={sample['available_bytes']} bytes; observations={sample['availability']}"
        if sample['reasons']:
            detail += "; " + "; ".join(sample['reasons'])
        add("memory pressure", not sample['pressure'] and sample['availability'] == 'ok', detail, warn=True)
        queued = resources.notice(cfg)
        if queued:
            add("optional work", False, queued, warn=True)
    except (OSError, ValueError) as e:
        add("memory pressure", False, str(e), warn=True)
    for c, req in [("yt-dlp", True), ("ffmpeg", True), ("gh", True), ("doppler", True), ("nsb", True), ("git", True)]:
        w = _which(c) or (str(cfg["root"] / ".venv/bin/yt-dlp") if c == "yt-dlp" and (cfg["root"] / ".venv/bin/yt-dlp").exists() else None)
        add(c, bool(w), w or "missing", warn=not req)
    try:
        import faster_whisper  # noqa
        add("faster-whisper", True, "installed")
    except ImportError:
        add("faster-whisper", False, "missing -> uv sync --extra gpu (caption-only until then)", warn=True)
    rc, o = _run(["nvidia-smi", "-L"], 5)
    add("gpu", rc == 0, o.splitlines()[0][:60] if rc == 0 else "no CUDA (whisper runs on CPU)", warn=True)
    add("tokenizer", True, tokens.method())
    cf = cfg["acquire"]["cookies_file"]
    add("instagram cookies", cf.exists() if hasattr(cf, "exists") else bool(cf), str(cf) + ("" if getattr(cf, "exists", lambda: True)() else "  (optional: wsl-t3 cookies --login, then wsl-t3 cookies)"), warn=True)
    try:
        import rapidocr_onnxruntime  # noqa
        add("ocr (carousels)", True, "rapidocr")
    except ImportError:
        add("ocr (carousels)", False, "missing -> uv sync", warn=True)
    try:
        b = judge.resolve(cfg)
        if b["name"] == "claude_cli":
            st = judge.claude_cli_auth_status()
            if st.get("loggedIn"):
                plan = st.get("planTier") or st.get("subscriptionType") or "oauth"
                method = st.get("authMethod") or "claude.ai"
                add("judge backend", True, f"claude_cli:{b['model']} (auth={method}, plan={plan})")
            else:
                add("judge backend", False, f"claude_cli not logged in ({st.get('reason', 'loggedOut')}) -> run: claude auth login", warn=True)
        elif b["name"] in judge.PRESETS:
            add("judge backend", True, f"{b['name']}:{b['model']} via {b['base_url']}")
            if b["key_env"] and not b["key"]:
                add("judge api key", False, f"{b['key_env']} unset -> falls back to heuristic", warn=True)
        else:
            auto = (cfg["llm"].get("backend") or "auto") == "auto"
            add("judge backend", not (auto and b["name"] == "heuristic"),
                f"{b['name']} (0 tokens)" + ("; set OPENROUTER_API_KEY / ANTHROPIC_API_KEY, or log in via `claude auth login`, for LLM verdicts" if auto else ""), warn=True)
    except ValueError as e:
        add("judge backend", False, str(e))
    n, doms, age, stale = profiles.status(cfg)
    add("repo profiles", n > 0 and not stale, f"{n} profiled, domains {doms}, oldest {age}d" + (f", stale: {', '.join(stale[:4])} (run wsl-t3 refresh-index)" if stale else "")
        + ("" if n else " (none: no repo active in the last %dd; run wsl-t3 refresh-index)" % cfg["profiles"]["window_days"]), warn=True)
    for k in ("projects_root", "skill_index", "claude_dir", "t3_dir"):
        add(f"path {k}", p[k].exists(), str(p[k]), warn=(k == "t3_dir"))
    out += harness.status(cfg)
    try:
        cm_status, cm_detail = _context_mode_check(cfg)
    except Exception as e:  # the check itself must not crash doctor
        cm_status, cm_detail = "fail", f"check error: {str(e)[:100]}"
    add("plugin context-mode", cm_status == "ok", cm_detail, warn=(cm_status == "warn"))
    for name, fn in (("skill ponytail", _ponytail_check), ("skills mattpocock", _mattpocock_check),
                     ("cli ast-grep", _ast_grep_check),
                     ("hooks guardrails", _guardrail_hooks_check)):
        try:
            ok, detail = fn()
        except Exception as e:  # a stack check must never crash doctor
            ok, detail = False, f"check error: {str(e)[:100]}"
        add(name, ok, detail, warn=True)
    from . import security_review
    ok, detail = security_review.diagnostics(cfg["root"])
    add("security review", ok, detail, warn=True)
    # Managed MCP servers (context7 included) are checked from harness/mcp_servers.yaml, so a disabled or host-restricted declaration is honored.
    for sid, spec in harness.load_mcp_servers(cfg).items():
        try:
            ok, detail = _mcp_server_check(sid, spec)
        except Exception as e:
            ok, detail = False, f"check error: {str(e)[:100]}"
        add(f"mcp {sid}", ok, detail, warn=True)
    try:
        sh_rules = prompt_shim.load_rules(prompt_shim.rules_path(cfg))
        en_i = sum(1 for i in sh_rules["intents"].values() if i["enabled"])
        en_p = sum(1 for pr in sh_rules["practices"].values() if pr["enabled"])
        jev_key_ok = bool(prompt_shim.jev_api_key())
        cs = prompt_shim.cache_stats()
        add(
            "prompt shim",
            True,
            f"intents={en_i} practices={en_p} jev={sh_rules['jev']['mode']} "
            f"jev_key={'ok' if jev_key_ok else 'missing'} cache_rows={cs['rows']} max_tok={sh_rules['max_injected_tokens']}",
        )
        # Lightweight offline silent-gap warning when shim_inject.jsonl exists in state_dir.
        try:
            from . import shim_review
            if shim_review.inject_log_path(cfg).is_file():
                since = time.time() - 14 * 86400
                srows = shim_review.read_injections(cfg, since_ts=since)
                gaps = shim_review.silent_hook_gaps(cfg, srows, sh_rules, since_ts=since)
                bad_hosts = [
                    f"{h}({hs['logged']}/{hs['expected']})"
                    for h, hs in sorted((gaps.get("hosts") or {}).items())
                    if hs.get("expected", 0) >= shim_review.SILENT_GAP_MIN_EXPECTED and (hs.get("delivery_rate") or 0.0) < 0.5
                ]
                if bad_hosts:
                    add("shim delivery", False, f"silent hook gap on {', '.join(bad_hosts)} -> run: wsl-t3 shim utilization", warn=True)
                elif gaps.get("hosts"):
                    ok_hosts = [f"{h}({hs['logged']}/{hs['expected']})" for h, hs in sorted(gaps["hosts"].items()) if hs.get("expected", 0) > 0]
                    if ok_hosts:
                        add("shim delivery", True, ", ".join(ok_hosts))
        except Exception:
            pass
    except Exception as e:
        add("prompt shim", False, f"invalid rules: {str(e)[:120]}")
    try:
        from . import memory as mem_mod
        mp = mem_mod.db_path()
        if mp.is_file():
            mst = mem_mod.MemoryGraph(mp).stats()
            add("shared memory", True, f"entities={mst['entities']} rels={mst['relations']} obs={mst['observations']} ({mp})")
        else:
            add("shared memory", True, f"ready (no DB yet: {mp})")
    except Exception as e:
        add("shared memory", False, f"db unreadable: {str(e)[:100]}", warn=True)
    want = (cfg.get("telemetry") or {}).get("embedder", "auto")
    have_fe = importlib.util.find_spec("fastembed") is not None  # find_spec: importing loads onnxruntime
    if have_fe:
        add("telemetry embedder", True, f"fastembed (onnx), configured={want}")
    elif want == "fastembed":
        add("telemetry embedder", False, "embedder: fastembed but not installed -> uv sync --extra telemetry (or set embedder: auto|tfidf)", warn=True)
    else:
        add("telemetry embedder", True, "tfidf fallback (optional: uv sync --extra telemetry)")
    db_path = p["state_dir"] / "wsl_t3.db"
    if db_path.exists():
        try:
            st = Store(cfg)
            la = st.last_audit()
            audit_str = f"last_audit={round((time.time() - la['ts']) / 86400, 1)}d" if la else "last_audit=never"
            add("telemetry store", True,
                f"cursors={st.count_cursors()} signals={st.count_signals()} "
                f"candidates={len(st.clusters(status='candidate'))} {audit_str}")
            # surface DEGRADED-patch / audit-due notices here too (cheap variant: stored verdicts only,
            # never re-evaluates, so it stays offline-safe); fail-open like every other doctor check
            try:
                notices = telemetry.check_notices(cfg, st, cheap=True)
            except Exception:
                notices = []
            if notices:
                add("telemetry notices", False, "; ".join(notices)[:160], warn=True)
        except Exception as e:  # locked / corrupt DB must not crash doctor
            add("telemetry store", False, f"db unreadable: {str(e)[:100]}")
    else:
        add("telemetry store", False, "no sessions synced yet -> wsl-t3 log sync", warn=True)
    if not offline:
        rc, o = _run(["gh", "auth", "status"], 15)
        add("gh auth", rc == 0, o.splitlines()[0][:70] if o else "", warn=True)
        rc, o = _run(list(cfg["notion"]["wrapper"]) + ["nsb", "search", "--json", "--limit", "1", "wsl-t3-doctor-probe"], 40)
        add("Notion (nsb read probe)", rc == 0, "read ok" if rc == 0 else o[-120:], warn=True)
    return out
