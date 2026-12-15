"""Harness control plane: install/sync Git-tracked assets (skills, instructions, shim, git hook) into agent hosts."""
import copy
import datetime
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import yaml

MATTPOCOCK_URL = "https://github.com/mattpocock/skills"
MATTPOCOCK_SKIP = {"in-progress"}  # upstream category dirs not synced by default
_TRUTHY = {"1", "true", "yes", "on"}

SHIM = '#!/usr/bin/env bash\n# managed by wsl-t3 install\nexec uv run --quiet --project "{root}" wsl-t3 "$@"\n'


def git(root, *a, check=True):
    r = subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)
    if check and r.returncode:
        raise SystemExit(f"git {' '.join(a)}: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def skills(cfg):
    d = cfg["root"] / "skills"
    return sorted(s for s in d.iterdir() if (s / "SKILL.md").is_file()) if d.is_dir() else []


def mattpocock_cache(cfg):
    return cfg["paths"]["state_dir"] / "mattpocock_skills"


def mattpocock_skills(cfg):
    """Cached upstream mattpocock/skills dirs. Repo-managed skills (skills/*) own their names, so a cached skill never shadows one."""
    d = mattpocock_cache(cfg)
    own = {s.name for s in skills(cfg)}
    return sorted(s for s in d.iterdir() if s.is_dir() and (s / "SKILL.md").is_file() and s.name not in own) if d.is_dir() else []


def _mattpocock_find(src, include_in_progress):
    """{skill name: dir} from a checkout laid out as skills/<category>/<name>/SKILL.md (or flat skills/<name>/SKILL.md)."""
    found, root = {}, Path(src) / "skills"
    if root.is_symlink() or not root.is_dir():
        return found
    for cat in sorted(root.iterdir()):
        if cat.is_symlink() or not cat.is_dir() or cat.name.startswith(".") or (cat.name in MATTPOCOCK_SKIP and not include_in_progress):
            continue
        for d in [cat] if _is_real_file(cat / "SKILL.md") else sorted(cat.iterdir()):
            if d.is_symlink() or not d.is_dir() or not _is_real_file(d / "SKILL.md"):
                continue
            if re.fullmatch(r"[a-z0-9][a-z0-9._-]*", d.name):
                found.setdefault(d.name, d)
    return found


def _is_real_file(p):
    """True only for a regular file that is not a symlink (symlinks may point outside the upstream checkout)."""
    return not p.is_symlink() and p.is_file()


def _skip_symlinks(directory, names):
    """copytree ignore hook: drop every symlink so nothing outside the checkout is read or linked."""
    return [n for n in names if n == ".git" or os.path.islink(os.path.join(directory, n))]


def fetch_mattpocock(cfg, url=None, include_in_progress=False, timeout=60):
    """Refresh state/mattpocock_skills from upstream (shallow clone). Returns (names, error): on any failure the cache is left untouched."""
    url = url or os.environ.get("WSL_T3_MATTPOCOCK_URL") or MATTPOCOCK_URL
    cache = mattpocock_cache(cfg)
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".mattpocock.", dir=cache.parent))
    try:
        r = subprocess.run(["git", "clone", "--depth", "1", "--quiet", url, str(tmp / "src")], capture_output=True, text=True,
                           timeout=timeout, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        if r.returncode:
            msg = (r.stderr or r.stdout).strip().splitlines()
            return None, msg[-1] if msg else "git clone failed"
        found = _mattpocock_find(tmp / "src", include_in_progress)
        if not found:
            return None, "no skills found upstream"
        new = tmp / "new"
        for name, d in found.items():
            shutil.copytree(d, new / name, ignore=_skip_symlinks)
        (new / ".source.json").write_text(json.dumps({"url": url, "include_in_progress": include_in_progress, "skills": sorted(found)}, indent=2) + "\n")
        if cache.exists():
            os.replace(cache, tmp / "old")
        os.replace(new, cache)
        return sorted(found), None
    except (OSError, subprocess.SubprocessError) as e:
        return None, str(e)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def sync_mattpocock(cfg, force=False):
    """Opt-in third-party skills step of `wsl-t3 sync` (WSL_T3_MATTPOCOCK_SYNC=1, or force=True). Never raises and never needs the
    network: offline/unreachable falls back to the existing cache, and without the opt-in nothing is attempted (verify.sh stays hermetic).
    Cached skills are linked by install() like repo skills, except names the repo already manages."""
    if not (force or os.environ.get("WSL_T3_MATTPOCOCK_SYNC", "").lower() in _TRUTHY):
        return []
    incl = os.environ.get("WSL_T3_MATTPOCOCK_IN_PROGRESS", "").lower() in _TRUTHY
    names, err = fetch_mattpocock(cfg, include_in_progress=incl)
    if names is not None:
        shadowed = sorted(set(names) & {s.name for s in skills(cfg)})
        return [f"mattpocock/skills: cached {len(names)} skills" + (f" (repo-managed wins: {', '.join(shadowed)})" if shadowed else "")]
    have = mattpocock_skills(cfg)
    return [f"warning: mattpocock/skills fetch skipped ({err}); " + (f"using cache ({len(have)} skills)" if have else "no cache")]


def instructions(cfg):
    d = cfg["root"] / "harness" / "instructions"
    return sorted(d.glob("*.md")) if d.is_dir() else []


def hook_snippets(cfg):
    d = cfg["root"] / "harness" / "hooks"
    return sorted(d.glob("*.json")) if d.is_dir() else []


def codex_hook_snippets(cfg):
    d = cfg["root"] / "harness" / "hooks" / "codex"
    return sorted(d.glob("*.json")) if d.is_dir() else []


def antigravity_hook_snippets(cfg):
    d = cfg["root"] / "harness" / "hooks" / "antigravity"
    return sorted(d.glob("*.json")) if d.is_dir() else []


def hermes_hook_snippets(cfg):
    d = cfg["root"] / "harness" / "hooks" / "hermes"
    return sorted(d.glob("*.yaml")) if d.is_dir() else []


def pi_extensions(cfg):
    d = cfg["root"] / "harness" / "extensions" / "pi"
    return sorted(d.glob("*.mjs")) if d.is_dir() else []


def _warn(msg):
    print("warning: " + msg, file=sys.stderr)


def write_json_atomic(path, data):
    """Write JSON through symlinks (to the real target) via temp file + rename, keeping the target's mode."""
    real = Path(os.path.realpath(path))
    real.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=real.parent, prefix=real.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data, indent=2) + "\n")
        os.chmod(tmp, stat.S_IMODE(real.stat().st_mode) if real.exists() else 0o644)
        os.replace(tmp, real)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def write_yaml_atomic(path, data):
    """Write YAML through symlinks (to the real target) via temp file + rename, keeping the target's mode."""
    real = Path(os.path.realpath(path))
    real.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=real.parent, prefix=real.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
        os.chmod(tmp, stat.S_IMODE(real.stat().st_mode) if real.exists() else 0o644)
        os.replace(tmp, real)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def write_text_atomic(path, text):
    """Write plain text (e.g. TOML) through symlinks via temp file + rename, keeping the target's mode."""
    real = Path(os.path.realpath(path))
    real.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=real.parent, prefix=real.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, stat.S_IMODE(real.stat().st_mode) if real.exists() else 0o644)
        os.replace(tmp, real)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _hook_cmds(group):
    hs = group.get("hooks") if isinstance(group, dict) else None
    return [h.get("command") for h in hs if isinstance(h, dict)] if isinstance(hs, list) else []


def _snippet_groups(path, warn):
    """{event: [valid group,...]} from a snippet file, or None when the file is unusable. Malformed groups are skipped."""
    name = Path(path).name
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        warn(f"skipping hook snippet {name}: {e}")
        return None
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        warn(f"skipping hook snippet {name}: no 'hooks' object")
        return None
    out = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            warn(f"skipping hook snippet {name}: {event} is not a list")
            continue
        good = [g for g in groups if isinstance(g, dict) and isinstance(g.get("hooks", []), list)]
        if len(good) != len(groups):
            warn(f"hook snippet {name}: skipped malformed group(s) under {event}")
        out[event] = good
    return out


def _legacy_telemetry_sync_re(root):
    """Regex for known historical wsl-t3 telemetry-sync hook commands (pre-manifest installs, before background admission).
    Only these exact shapes are treated as legacy wsl-t3 entries; anything else is a user hook and is never removed."""
    py = re.escape(f"{root}/.venv/bin/python")
    return re.compile(rf'^(?:\[ -x "{py}" \] && )?(?:python3|"{py}") (?:-I )?-m wsl_t3\.cli log sync(?: --quiet)?(?: \|\| true)?$')


def _drop_legacy_telemetry(hooks, event, root, warn):
    """Remove known old-form wsl-t3 telemetry-sync entries from one event so the current snippet does not duplicate them.
    Used only when the manifest has no entry for the snippet (legacy install); other hooks are never touched."""
    groups = hooks.get(event)
    if not isinstance(groups, list):
        return
    pat = _legacy_telemetry_sync_re(root)
    kept = []
    for g in groups:
        if isinstance(g, dict) and isinstance(g.get("hooks"), list):
            hs = [h for h in g["hooks"] if not (isinstance(h, dict) and isinstance(h.get("command"), str) and pat.match(h["command"]))]
            if len(hs) != len(g["hooks"]):
                warn(f"migrating legacy wsl-t3 telemetry hook in {event} to the current snippet")
                if not hs:
                    continue
                g = {**g, "hooks": hs}
        kept.append(g)
    if kept:
        hooks[event] = kept
    else:
        del hooks[event]


def merge_hooks(existing_cfg, snippet_paths, root, managed=None, warn=None):
    """Idempotently merge hook snippet JSON files into an existing Claude settings dict.
    managed (optional dict, updated in place): {snippet file name: [[event, command], ...]} of hooks wsl-t3 itself added.
    Managed hooks no longer wanted (snippet deleted/rolled back, or {root} moved) are removed; other hooks are never touched.
    On installs with no manifest entry for a snippet, known legacy wsl-t3 telemetry-sync commands are migrated away first.
    Raises ValueError when existing_cfg is not a settings object."""
    warn = warn or _warn
    if existing_cfg and not isinstance(existing_cfg, dict):
        raise ValueError("settings root is not a JSON object")
    cfg = copy.deepcopy(existing_cfg) if existing_cfg else {}
    hooks = cfg.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("settings 'hooks' is not a JSON object")
    prev = {n: {tuple(x) for x in v} for n, v in (managed or {}).items()}
    new, desired, plan = {}, set(), []
    for path in snippet_paths:
        name = Path(path).name
        snip = _snippet_groups(path, warn)
        if snip is None:  # unusable file: keep whatever it installed before
            new[name] = set(prev.get(name, ()))
            desired |= new[name]
            continue
        for event, groups in snip.items():
            for g in groups:
                g_copy = copy.deepcopy(g)
                for h in g_copy.get("hooks", []):
                    if isinstance(h, dict) and isinstance(h.get("command"), str):
                        h["command"] = h["command"].replace("{root}", str(root))
                plan.append((name, event, g_copy))
                desired |= {(event, c) for c in _hook_cmds(g_copy) if isinstance(c, str)}
    stale = {e for es in prev.values() for e in es} - desired
    for event, cmd in stale:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        kept = []
        for g in groups:
            if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                hs = [h for h in g["hooks"] if not (isinstance(h, dict) and h.get("command") == cmd)]
                if len(hs) != len(g["hooks"]):
                    if not hs:
                        continue
                    g = {**g, "hooks": hs}
            kept.append(g)
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    for name, event, g_copy in plan:
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            warn(f"settings hooks.{event} is not a list; skipped")
            continue
        if name not in prev:  # legacy install (no manifest entry): migrate known old-form telemetry hooks before adding the new one
            _drop_legacy_telemetry(hooks, event, root, warn)
            groups = hooks.setdefault(event, [])
        have = {c for g in groups for c in _hook_cmds(g)}
        cmds = [c for c in _hook_cmds(g_copy)]
        mine = new.setdefault(name, set())
        if cmds and all(c in have for c in cmds):
            # already present: adopt only what we installed before; a user hook may share the command string
            mine |= {(event, c) for c in cmds if isinstance(c, str) and (event, c) in prev.get(name, ())}
            continue
        groups.append(g_copy)
        mine |= {(event, c) for c in cmds if isinstance(c, str)}
    if managed is not None:
        managed.clear()
        managed.update({n: sorted([e, c] for e, c in v) for n, v in new.items() if v})
    return cfg


def _replace_root(obj, root):
    if isinstance(obj, str):
        return obj.replace("{root}", str(root))
    if isinstance(obj, list):
        return [_replace_root(x, root) for x in obj]
    if isinstance(obj, dict):
        return {k: _replace_root(v, root) for k, v in obj.items()}
    return obj


def merge_antigravity_hooks(existing_cfg, snippet_paths, root, managed=None, warn=None):
    """Idempotently merge Antigravity hooks.json named hook blocks.
    managed (optional dict, updated in place): {snippet_name: [hook_key, ...]}.
    Removes stale managed keys when a snippet is deleted; leaves all user hooks untouched."""
    warn = warn or _warn
    if existing_cfg and not isinstance(existing_cfg, dict):
        raise ValueError("antigravity hooks root is not a JSON object")
    cfg = copy.deepcopy(existing_cfg) if existing_cfg else {}
    prev = {n: set(v) for n, v in (managed or {}).items() if isinstance(v, list)}
    new, desired, plan = {}, set(), []
    for path in snippet_paths:
        name = Path(path).name
        try:
            data = json.loads(Path(path).read_text())
        except (OSError, ValueError) as e:
            warn(f"skipping antigravity hook snippet {name}: {e}")
            new[name] = set(prev.get(name, ()))
            desired |= new[name]
            continue
        if not isinstance(data, dict):
            warn(f"skipping antigravity hook snippet {name}: root is not a JSON object")
            new[name] = set(prev.get(name, ()))
            desired |= new[name]
            continue
        for hook_key, spec in data.items():
            if not isinstance(spec, dict):
                continue
            plan.append((name, hook_key, _replace_root(copy.deepcopy(spec), root)))
            desired.add(hook_key)
    stale = {k for ks in prev.values() for k in ks} - desired
    for k in stale:
        cfg.pop(k, None)
    for name, hook_key, spec in plan:
        cfg[hook_key] = spec
        new.setdefault(name, set()).add(hook_key)
    if managed is not None:
        managed.clear()
        managed.update({n: sorted(v) for n, v in new.items() if v})
    return cfg


def merge_hermes_hooks(existing_cfg, snippet_paths, root, managed=None, warn=None):
    """Idempotently merge Hermes config.yaml `hooks:` event lists.
    managed (optional dict, updated in place): {snippet_name: [[event, command], ...]}."""
    warn = warn or _warn
    if existing_cfg and not isinstance(existing_cfg, dict):
        raise ValueError("hermes config root is not a YAML mapping")
    cfg = copy.deepcopy(existing_cfg) if existing_cfg else {}
    hooks = cfg.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("hermes config 'hooks' is not a YAML mapping")
    prev = {n: {tuple(x) for x in v} for n, v in (managed or {}).items() if isinstance(v, list)}
    new, desired, plan = {}, set(), []
    for path in snippet_paths:
        name = Path(path).name
        try:
            data = yaml.safe_load(Path(path).read_text())
        except (OSError, yaml.YAMLError) as e:
            warn(f"skipping hermes hook snippet {name}: {e}")
            new[name] = set(prev.get(name, ()))
            desired |= new[name]
            continue
        hblock = data.get("hooks") if isinstance(data, dict) else None
        if not isinstance(hblock, dict):
            warn(f"skipping hermes hook snippet {name}: no 'hooks' mapping")
            new[name] = set(prev.get(name, ()))
            desired |= new[name]
            continue
        for event, entries in hblock.items():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("command"), str):
                    continue
                ecopy = _replace_root(copy.deepcopy(entry), root)
                plan.append((name, event, ecopy))
                desired.add((event, ecopy["command"]))
    stale = {e for es in prev.values() for e in es} - desired
    for event, cmd in stale:
        entries = hooks.get(event)
        if not isinstance(entries, list):
            continue
        kept = [e for e in entries if not (isinstance(e, dict) and e.get("command") == cmd)]
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    for name, event, ecopy in plan:
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            warn(f"hermes config hooks.{event} is not a list; skipped")
            continue
        cmd = ecopy["command"]
        have = {e.get("command") for e in entries if isinstance(e, dict)}
        mine = new.setdefault(name, set())
        if cmd in have:
            if (event, cmd) in prev.get(name, ()):
                mine.add((event, cmd))
            continue
        entries.append(ecopy)
        mine.add((event, cmd))
    if managed is not None:
        managed.clear()
        managed.update({n: sorted([e, c] for e, c in v) for n, v in new.items() if v})
    return cfg


def _manifest_path(cfg, name="managed_hooks.json"):
    return cfg["paths"]["state_dir"] / name


def _load_managed(cfg, name="managed_hooks.json"):
    try:
        m = json.loads(_manifest_path(cfg, name).read_text())
        return m if isinstance(m, dict) else {}
    except (OSError, ValueError):
        return {}


# ---- Harness-managed MCP servers (issue #43) ----

MCP_HOSTS = ("claude", "codex", "antigravity", "pi", "hermes")
_MCP_MANAGED_LIST_KEY = "servers"


def load_mcp_servers(cfg) -> dict:
    """Load enabled MCP server declarations from harness/mcp_servers.yaml.
    Expands {root} and wraps `doppler: {project, config}` into `doppler run -p <p> -c <c> -- <cmd> <args>`.
    Never reads or writes secret values."""
    p = cfg["paths"].get("mcp_servers") or (cfg["root"] / "harness" / "mcp_servers.yaml")
    if not Path(p).is_file():
        return {}
    try:
        raw = yaml.safe_load(Path(p).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    servers = raw.get("servers") if isinstance(raw, dict) else None
    if not isinstance(servers, dict):
        return {}
    root = cfg["root"]
    out = {}
    for sid, spec in servers.items():
        if not isinstance(spec, dict) or not spec.get("enabled", True):
            continue
        cmd = str(spec.get("command") or "").strip()
        if not cmd:
            continue
        if not isinstance(spec.get("args") or [], list) or not isinstance(spec.get("hosts") or [], list):
            _warn(f"mcp_servers.yaml: server {sid!r} needs list-valued args and hosts; skipped")
            continue
        doppler = spec.get("doppler") if isinstance(spec.get("doppler"), dict) else None
        if spec.get("doppler") is not None and not (doppler and doppler.get("project") and doppler.get("config")):
            # An incomplete doppler block would run the command unwrapped, without its secret: skip the server.
            _warn(f"mcp_servers.yaml: server {sid!r} has a doppler block without project and config; skipped")
            continue
        args = [str(a) for a in (spec.get("args") or [])]
        env = {str(k): str(v) for k, v in (spec.get("env") or {}).items()} if isinstance(spec.get("env"), dict) else {}
        cmd = _replace_root(cmd, root)
        args = _replace_root(args, root)
        env = _replace_root(env, root)
        if doppler:
            args = ["run", "-p", str(doppler["project"]), "-c", str(doppler["config"]), "--", cmd, *args]
            cmd = "doppler"
        hosts = [str(h) for h in (spec.get("hosts") or MCP_HOSTS) if str(h) in MCP_HOSTS]
        out[str(sid)] = {
            "id": str(sid),
            "description": str(spec.get("description") or ""),
            "command": cmd,
            "args": args,
            "env": env,
            "hosts": hosts,
            "t3_builtin": bool(spec.get("t3_builtin", False)),
        }
    return out


def _mcp_entry_for_host(spec: dict, host: str) -> dict:
    entry = {"command": spec["command"], "args": list(spec["args"])}
    if host == "claude":
        entry["type"] = "stdio"
        entry["env"] = dict(spec.get("env") or {})
    elif host == "antigravity":
        entry["env"] = dict(spec.get("env") or {})
    elif host in ("pi", "hermes"):
        if spec.get("env"):
            entry["env"] = dict(spec["env"])
    return entry


def merge_json_mcp(existing_cfg, servers: dict, host: str, managed=None, warn=None):
    """Idempotently merge managed MCP servers into a JSON host config (Claude ~/.claude.json,
    Antigravity ~/.gemini/config/mcp_config.json, Pi ~/.pi/agent/mcp.json).
    Pre-existing user entries not in `managed` are never overwritten; removed managed entries are cleaned up."""
    warn = warn or _warn
    if existing_cfg and not isinstance(existing_cfg, dict):
        raise ValueError(f"{host} MCP config root is not a JSON object")
    cfg = copy.deepcopy(existing_cfg) if existing_cfg else {}
    section = cfg.setdefault("mcpServers", {})
    if not isinstance(section, dict):
        raise ValueError(f"{host} MCP config 'mcpServers' is not a JSON object")
    prev = set((managed or {}).get(_MCP_MANAGED_LIST_KEY, []))
    desired = {sid: spec for sid, spec in servers.items() if host in spec.get("hosts", [])}
    for stale in sorted(prev - set(desired)):
        section.pop(stale, None)
    new_managed = set()
    for sid, spec in desired.items():
        if sid in section and sid not in prev:
            # User-owned entry already present: preserve it without taking ownership.
            continue
        section[sid] = _mcp_entry_for_host(spec, host)
        new_managed.add(sid)
    if managed is not None:
        managed.clear()
        if new_managed:
            managed[_MCP_MANAGED_LIST_KEY] = sorted(new_managed)
    return cfg


def merge_yaml_mcp(existing_cfg, servers: dict, host: str = "hermes", managed=None, warn=None):
    """Idempotently merge managed MCP servers into Hermes ~/.hermes/config.yaml (`mcp_servers:`)."""
    warn = warn or _warn
    if existing_cfg and not isinstance(existing_cfg, dict):
        raise ValueError("hermes config root is not a YAML mapping")
    cfg = copy.deepcopy(existing_cfg) if existing_cfg else {}
    section = cfg.setdefault("mcp_servers", {})
    if not isinstance(section, dict):
        raise ValueError("hermes config 'mcp_servers' is not a YAML mapping")
    prev = set((managed or {}).get(_MCP_MANAGED_LIST_KEY, []))
    desired = {sid: spec for sid, spec in servers.items() if host in spec.get("hosts", [])}
    for stale in sorted(prev - set(desired)):
        section.pop(stale, None)
    new_managed = set()
    for sid, spec in desired.items():
        if sid in section and sid not in prev:
            continue
        section[sid] = _mcp_entry_for_host(spec, host)
        new_managed.add(sid)
    if managed is not None:
        managed.clear()
        if new_managed:
            managed[_MCP_MANAGED_LIST_KEY] = sorted(new_managed)
    return cfg


def _toml_key(k: str) -> str:
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k)


def _render_toml_mcp_block(sid: str, spec: dict) -> str:
    tk = _toml_key(sid)
    lines = [
        f"# BEGIN wsl-t3 managed mcp_servers.{sid}",
        f"[mcp_servers.{tk}]",
        f"command = {json.dumps(spec['command'])}",
        f"args = [{', '.join(json.dumps(a) for a in spec['args'])}]",
    ]
    env = spec.get("env") or {}
    if env:
        lines.append(f"[mcp_servers.{tk}.env]")
        for ek, ev in sorted(env.items()):
            lines.append(f"{_toml_key(ek)} = {json.dumps(str(ev))}")
    lines.append(f"# END wsl-t3 managed mcp_servers.{sid}")
    return "\n".join(lines) + "\n"


def _strip_toml_managed_block(text: str, sid: str) -> str:
    pat = re.compile(
        rf"\n?# BEGIN wsl-t3 managed mcp_servers\.{re.escape(sid)}\n.*?# END wsl-t3 managed mcp_servers\.{re.escape(sid)}\n?",
        re.S,
    )
    out = pat.sub("\n", text)
    # Fallback when the END marker was hand-deleted: drop the BEGIN marker and the table(s) it opened, i.e. the
    # server's own [mcp_servers.<id>] / [mcp_servers.<id>.env] headers and their key = value lines. Scanning stops
    # at the first comment, blank line, or any other table header, so user content after the block survives.
    begin = f"# BEGIN wsl-t3 managed mcp_servers.{sid}"
    own_hdr = re.compile(rf"\[mcp_servers\.{re.escape(_toml_key(sid))}(?:\.env)?\]")
    lines = out.split("\n")
    kept: list[str] = []
    i = 0
    while i < len(lines):
        if lines[i].strip() == begin and i + 1 < len(lines) and own_hdr.fullmatch(lines[i + 1].strip()):
            j = i + 1
            while j < len(lines):
                s = lines[j].strip()
                if own_hdr.fullmatch(s) or (s and not s.startswith(("[", "#")) and "=" in s):
                    j += 1
                    continue
                break
            i = j
            continue
        kept.append(lines[i])
        i += 1
    return "\n".join(kept)


def merge_toml_mcp(existing_text: str, servers: dict, host: str = "codex", managed=None, warn=None) -> str:
    """Zero-dep surgical TOML merger for Codex ~/.codex/config.toml `[mcp_servers.<id>]`.
    Preserves all user tables and comments, never clobbers pre-existing user servers, and validates round-trip with tomllib."""
    warn = warn or _warn
    parsed = tomllib.loads(existing_text) if existing_text.strip() else {}
    existing_mcp = parsed.get("mcp_servers") if isinstance(parsed.get("mcp_servers"), dict) else {}
    prev = set((managed or {}).get(_MCP_MANAGED_LIST_KEY, []))
    desired = {sid: spec for sid, spec in servers.items() if host in spec.get("hosts", [])}
    out = existing_text
    for sid in sorted(prev | set(desired)):
        if sid in prev:
            out = _strip_toml_managed_block(out, sid)
    new_managed = set()
    blocks = []
    for sid, spec in sorted(desired.items()):
        if sid in existing_mcp and sid not in prev:
            continue  # user-owned entry already present in config.toml
        blocks.append(_render_toml_mcp_block(sid, spec))
        new_managed.add(sid)
    out = out.rstrip("\n")
    if blocks:
        out = (out + "\n\n" if out else "") + "\n".join(b.rstrip("\n") for b in blocks) + "\n"
    elif out:
        out = out + "\n"
    # Hard invariant: never return unparseable TOML.
    tomllib.loads(out)
    if managed is not None:
        managed.clear()
        if new_managed:
            managed[_MCP_MANAGED_LIST_KEY] = sorted(new_managed)
    return out


_MCP_MERGE_SPECS = {
    "claude_mcp_merge": ("claude", "managed_mcp_claude.json", "json"),
    "codex_mcp_merge": ("codex", "managed_mcp_codex.json", "toml"),
    "antigravity_mcp_merge": ("antigravity", "managed_mcp_antigravity.json", "json"),
    "pi_mcp_merge": ("pi", "managed_mcp_pi.json", "json"),
    "hermes_mcp_merge": ("hermes", "managed_mcp_hermes.json", "yaml"),
}


def _want(cfg):
    """Desired state as (kind, dst, target). Host dirs are only linked into when their parent agent dir exists."""
    p, root = cfg["paths"], cfg["root"]
    ops = []
    for s in skills(cfg):
        canon = p["skill_install_dir"] / s.name  # real dir + symlinked SKILL.md: skillindex's os.walk skips dir symlinks
        ops.append(("canon", canon / "SKILL.md", s / "SKILL.md"))
        ops += [("link", h / s.name, canon) for h in p["skill_hosts"] if h.parent.is_dir()]
    for s in mattpocock_skills(cfg):  # optional third-party cache; repo skills take precedence (filtered above)
        canon = p["skill_install_dir"] / s.name
        ops.append(("canon", canon / "SKILL.md", s / "SKILL.md"))
        ops += [("link", h / s.name, canon) for h in p["skill_hosts"] if h.parent.is_dir()]
    for f in instructions(cfg):
        ops += [("link", h / f.name, f) for h in p["instruction_hosts"] if h.is_dir()]
    ops.append(("import", p["claude_md"], ["@" + f.name for f in instructions(cfg)]))
    snippets = hook_snippets(cfg)
    if (snippets or _load_managed(cfg)) and p["claude_dir"].is_dir():  # no snippets left but a manifest: still clean up managed hooks
        ops.append(("hook_merge", p["claude_dir"] / "settings.json", snippets))
    codex_snips = codex_hook_snippets(cfg)
    codex_dst = p.get("codex_hooks")
    if codex_dst and (codex_snips or _load_managed(cfg, "managed_codex_hooks.json")) and codex_dst.parent.is_dir():
        ops.append(("codex_hook_merge", codex_dst, codex_snips))
    agy_snips = antigravity_hook_snippets(cfg)
    agy_dst = p.get("antigravity_hooks")
    if agy_dst and (agy_snips or _load_managed(cfg, "managed_antigravity_hooks.json")) and agy_dst.parent.is_dir():
        ops.append(("antigravity_hook_merge", agy_dst, agy_snips))
    pi_ext_dir = p.get("pi_extensions_dir")
    if pi_ext_dir and pi_ext_dir.parent.is_dir():
        for ext in pi_extensions(cfg):
            ops.append(("link", pi_ext_dir / ext.name, ext))
    hermes_snips = hermes_hook_snippets(cfg)
    hermes_dst = p.get("hermes_config")
    if hermes_dst and (hermes_snips or _load_managed(cfg, "managed_hermes_hooks.json")) and hermes_dst.parent.is_dir():
        ops.append(("hermes_hook_merge", hermes_dst, hermes_snips))
    mcp_svrs = load_mcp_servers(cfg)
    mcp_targets = [
        ("claude_mcp_merge", p.get("claude_json"), p["claude_dir"].is_dir(), "managed_mcp_claude.json"),
        ("codex_mcp_merge", p.get("codex_config"), bool(p.get("codex_config") and p["codex_config"].parent.is_dir()), "managed_mcp_codex.json"),
        ("antigravity_mcp_merge", p.get("antigravity_mcp"), bool(p.get("antigravity_mcp") and p["antigravity_mcp"].parent.is_dir()), "managed_mcp_antigravity.json"),
        ("pi_mcp_merge", p.get("pi_mcp"), bool(p.get("pi_mcp") and p["pi_mcp"].parent.is_dir()), "managed_mcp_pi.json"),
        ("hermes_mcp_merge", p.get("hermes_config"), bool(p.get("hermes_config") and p["hermes_config"].parent.is_dir()), "managed_mcp_hermes.json"),
    ]
    for kind, dst, host_present, mname in mcp_targets:
        host = _MCP_MERGE_SPECS[kind][0]
        want_for_host = {k: v for k, v in mcp_svrs.items() if host in v.get("hosts", [])}
        if dst and host_present and (want_for_host or _load_managed(cfg, mname)):
            ops.append((kind, dst, mcp_svrs))
    ops.append(("shim", p["shim"], SHIM.format(root=root)))
    ops.append(("hooks", root / ".githooks", ".githooks"))
    return ops


def _snippet_hooks_installed(cfg, dst, tgt):
    """Loose status check: do the settings already carry every snippet hook? A known legacy wsl-t3
    telemetry-sync form counts as installed (the next install migrates it and adopts the hooks into
    the manifest). Used so a fresh/legacy state (hooks installed, no managed_hooks.json) does not
    spuriously warn; install() still uses the strict _ok and performs the migration."""
    try:
        existing = json.loads(dst.read_text()) if dst.is_file() else None
    except (OSError, ValueError):
        return False
    hooks = existing.get("hooks") if isinstance(existing, dict) else None
    have = {c for groups in hooks.values() if isinstance(groups, list)
            for g in groups for c in _hook_cmds(g)} if isinstance(hooks, dict) else set()
    legacy_pat = _legacy_telemetry_sync_re(cfg["root"])
    legacy_ok = any(isinstance(c, str) and legacy_pat.match(c) for c in have)
    for path in tgt:
        for groups in (_snippet_groups(path, lambda m: None) or {}).values():
            for g in groups:
                for c in _hook_cmds(g):
                    c = str(c).replace("{root}", str(cfg["root"]))
                    if c not in have and not (legacy_ok and "log sync" in c):
                        return False
    return True


def _ok(cfg, kind, dst, tgt):
    if kind in ("canon", "link"):
        return dst.is_symlink() and dst.resolve() == tgt.resolve()
    if kind == "import":
        return not tgt or (dst.is_file() and all(l in dst.read_text().splitlines() for l in tgt))
    if kind == "shim":
        return dst.is_file() and dst.read_text() == tgt
    if kind == "hook_merge":
        if not dst.is_file():
            return False
        try:
            existing = json.loads(dst.read_text())
            managed = _load_managed(cfg)
            after = copy.deepcopy(managed)
            return merge_hooks(existing, tgt, cfg["root"], managed=after, warn=lambda m: None) == existing and after == managed
        except (OSError, ValueError):
            return False
    if kind == "codex_hook_merge":
        if not dst.is_file():
            return False
        try:
            existing = json.loads(dst.read_text())
            managed = _load_managed(cfg, "managed_codex_hooks.json")
            after = copy.deepcopy(managed)
            return merge_hooks(existing, tgt, cfg["root"], managed=after, warn=lambda m: None) == existing and after == managed
        except (OSError, ValueError):
            return False
    if kind == "antigravity_hook_merge":
        if not dst.is_file():
            return False
        try:
            existing = json.loads(dst.read_text())
            managed = _load_managed(cfg, "managed_antigravity_hooks.json")
            after = copy.deepcopy(managed)
            return merge_antigravity_hooks(existing, tgt, cfg["root"], managed=after, warn=lambda m: None) == existing and after == managed
        except (OSError, ValueError):
            return False
    if kind == "hermes_hook_merge":
        if not dst.is_file():
            return False
        try:
            existing = yaml.safe_load(dst.read_text()) or {}
            managed = _load_managed(cfg, "managed_hermes_hooks.json")
            after = copy.deepcopy(managed)
            return merge_hermes_hooks(existing, tgt, cfg["root"], managed=after, warn=lambda m: None) == existing and after == managed
        except (OSError, ValueError, yaml.YAMLError):
            return False
    if kind in _MCP_MERGE_SPECS:
        host, mname, fmt = _MCP_MERGE_SPECS[kind]
        if not dst.is_file():
            return False
        try:
            managed = _load_managed(cfg, mname)
            after = copy.deepcopy(managed)
            if fmt == "json":
                existing = json.loads(dst.read_text())
                return merge_json_mcp(existing, tgt, host, managed=after, warn=lambda m: None) == existing and after == managed
            if fmt == "yaml":
                existing = yaml.safe_load(dst.read_text()) or {}
                return merge_yaml_mcp(existing, tgt, host, managed=after, warn=lambda m: None) == existing and after == managed
            existing_txt = dst.read_text(encoding="utf-8")
            return merge_toml_mcp(existing_txt, tgt, host, managed=after, warn=lambda m: None) == existing_txt and after == managed
        except (OSError, ValueError, yaml.YAMLError, tomllib.TOMLDecodeError):
            return False
    return git(cfg["root"], "config", "--get", "core.hooksPath", check=False) == tgt


def status(cfg):
    rows = []
    for k, d, t in _want(cfg):
        ok = _ok(cfg, k, d, t)
        if not ok and k == "hook_merge" and not _load_managed(cfg) and _snippet_hooks_installed(cfg, d, t):
            ok = True  # hooks already present, manifest absent: adoption happens on the next install
        rows.append((f"harness {k} {d.name}", "ok" if ok else "warn",
                     str(d) if k != "hooks" else "core.hooksPath=.githooks"))
    return rows


def install(cfg, dry_run=False):
    """Idempotent. Anything pre-existing that is not already the right link is moved to backup_dir first."""
    ts, msgs, would = datetime.datetime.now().strftime("%Y%m%d-%H%M%S"), [], "would " if dry_run else ""

    def backup(path, copy_only=False):
        b = cfg["paths"]["backup_dir"] / ts / str(path).lstrip("/").replace("/", "__")
        msgs.append(f"{would}back up {path} -> {b}")
        if not dry_run:
            b.parent.mkdir(parents=True, exist_ok=True)
            (shutil.copy2 if copy_only else shutil.move)(str(path), str(b))

    for kind, dst, tgt in _want(cfg):
        if _ok(cfg, kind, dst, tgt):
            msgs.append(f"ok       {dst}")
            continue
        if kind in ("canon", "link"):
            if kind == "canon" and dst.parent.is_symlink():
                backup(dst.parent)
            if dst.is_symlink() or dst.exists():
                backup(dst)
            msgs.append(f"{would}link {dst} -> {tgt}")
            if not dry_run:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.symlink_to(tgt, target_is_directory=tgt.is_dir())
        elif kind == "import":
            if dst.exists():
                backup_src = dst.read_text()
                backup(dst)
                if not dry_run:
                    dst.write_text(backup_src)  # backup() moved it; restore in place, then append
            msgs.append(f"{would}append imports {tgt} to {dst}")
            if not dry_run:
                have = dst.read_text().splitlines() if dst.exists() else []
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text("\n".join(have + [l for l in tgt if l not in have]) + "\n")
        elif kind in ("hook_merge", "codex_hook_merge", "antigravity_hook_merge"):
            manifest_name = {
                "hook_merge": "managed_hooks.json",
                "codex_hook_merge": "managed_codex_hooks.json",
                "antigravity_hook_merge": "managed_antigravity_hooks.json",
            }[kind]
            merger = merge_antigravity_hooks if kind == "antigravity_hook_merge" else merge_hooks
            real, existing, managed = Path(os.path.realpath(dst)), {}, _load_managed(cfg, manifest_name)
            try:
                if real.exists():
                    existing = json.loads(real.read_text())
                merged = merger(existing, tgt, cfg["root"], managed=managed, warn=lambda m: msgs.append("warning: " + m))
            except (OSError, ValueError) as e:  # never replace a settings file we cannot parse
                msgs.append(f"warning: {dst} unusable ({e}); hook merge skipped, file left untouched")
                continue
            msgs.append(f"{would}merge hooks {[s.name for s in tgt]} into {dst}")
            if not dry_run:
                if real.exists():
                    backup(real, copy_only=True)
                write_json_atomic(dst, merged)
                write_json_atomic(_manifest_path(cfg, manifest_name), managed)
        elif kind == "hermes_hook_merge":
            manifest_name = "managed_hermes_hooks.json"
            real, existing, managed = Path(os.path.realpath(dst)), {}, _load_managed(cfg, manifest_name)
            try:
                if real.exists():
                    loaded = yaml.safe_load(real.read_text())
                    existing = loaded if loaded is not None else {}
                merged = merge_hermes_hooks(existing, tgt, cfg["root"], managed=managed, warn=lambda m: msgs.append("warning: " + m))
            except (OSError, ValueError, yaml.YAMLError) as e:
                msgs.append(f"warning: {dst} unusable ({e}); hermes hook merge skipped, file left untouched")
                continue
            msgs.append(f"{would}merge hermes hooks {[s.name for s in tgt]} into {dst}")
            if not dry_run:
                if real.exists():
                    backup(real, copy_only=True)
                write_yaml_atomic(dst, merged)
                write_json_atomic(_manifest_path(cfg, manifest_name), managed)
        elif kind in _MCP_MERGE_SPECS:
            host, manifest_name, fmt = _MCP_MERGE_SPECS[kind]
            real, managed = Path(os.path.realpath(dst)), _load_managed(cfg, manifest_name)
            names = sorted(k for k, v in tgt.items() if host in v.get("hosts", []))
            try:
                if fmt == "json":
                    existing = json.loads(real.read_text()) if real.exists() else {}
                    merged = merge_json_mcp(existing, tgt, host, managed=managed, warn=lambda m: msgs.append("warning: " + m))
                elif fmt == "yaml":
                    loaded = yaml.safe_load(real.read_text()) if real.exists() else {}
                    existing = loaded if loaded is not None else {}
                    merged = merge_yaml_mcp(existing, tgt, host, managed=managed, warn=lambda m: msgs.append("warning: " + m))
                else:
                    existing_txt = real.read_text(encoding="utf-8") if real.exists() else ""
                    merged = merge_toml_mcp(existing_txt, tgt, host, managed=managed, warn=lambda m: msgs.append("warning: " + m))
            except (OSError, ValueError, yaml.YAMLError, tomllib.TOMLDecodeError) as e:
                msgs.append(f"warning: {dst} unusable ({e}); {host} MCP merge skipped, file left untouched")
                continue
            msgs.append(f"{would}merge mcp {names} into {dst}")
            if not dry_run:
                if real.exists():
                    backup(real, copy_only=True)
                if fmt == "json":
                    write_json_atomic(dst, merged)
                elif fmt == "yaml":
                    write_yaml_atomic(dst, merged)
                else:
                    write_text_atomic(dst, merged)
                write_json_atomic(_manifest_path(cfg, manifest_name), managed)
        elif kind == "shim":
            if dst.exists() or dst.is_symlink():
                backup(dst)
            msgs.append(f"{would}write shim {dst}")
            if not dry_run:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(tgt)
                dst.chmod(0o755)
        else:
            msgs.append(f"{would}git config core.hooksPath {tgt}")
            if not dry_run:
                git(cfg["root"], "config", "core.hooksPath", tgt)
    return "\n".join(msgs)


def sync(cfg):
    """Pull main (ff-only), refresh the manifest, re-link new assets, verify. Returns exit code."""
    from . import doctor, manifest
    root = cfg["root"]
    br = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if br != "main":
        raise SystemExit(f"sync runs on main (the live harness); {root} is on '{br}'")
    print(git(root, "pull", "--ff-only") if git(root, "remote") else "no remote: pull skipped")
    for m in sync_mattpocock(cfg):
        print(m)
    manifest.ensure(cfg, True)
    print(install(cfg))
    rows = doctor.checks(cfg, offline=True)
    for n, s, dt in rows:
        print(f"{s:>4}  {n:<26} {dt}")
    return 1 if any(s != "ok" for n, s, _ in rows if n.startswith("harness")) else 0
