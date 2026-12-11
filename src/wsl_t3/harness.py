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
from pathlib import Path

SHIM = '#!/usr/bin/env bash\n# managed by wsl-t3 install\nexec uv run --quiet --project "{root}" wsl-t3 "$@"\n'


def git(root, *a, check=True):
    r = subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)
    if check and r.returncode:
        raise SystemExit(f"git {' '.join(a)}: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def skills(cfg):
    d = cfg["root"] / "skills"
    return sorted(s for s in d.iterdir() if (s / "SKILL.md").is_file()) if d.is_dir() else []


def instructions(cfg):
    d = cfg["root"] / "harness" / "instructions"
    return sorted(d.glob("*.md")) if d.is_dir() else []


def hook_snippets(cfg):
    d = cfg["root"] / "harness" / "hooks"
    return sorted(d.glob("*.json")) if d.is_dir() else []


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
    """Regex for known historical wsl-t3 telemetry-sync hook commands (pre-manifest installs, before the -I hardening).
    Only these exact shapes are treated as legacy wsl-t3 entries; anything else is a user hook and is never removed."""
    py = re.escape(f"{root}/.venv/bin/python")
    return re.compile(rf'^(?:\[ -x "{py}" \] && )?(?:python3|"{py}") -m wsl_t3\.cli log sync(?: --quiet)?(?: \|\| true)?$')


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


def _manifest_path(cfg):
    return cfg["paths"]["state_dir"] / "managed_hooks.json"


def _load_managed(cfg):
    try:
        m = json.loads(_manifest_path(cfg).read_text())
        return m if isinstance(m, dict) else {}
    except (OSError, ValueError):
        return {}


def _want(cfg):
    """Desired state as (kind, dst, target). Host dirs are only linked into when their parent agent dir exists."""
    p, root = cfg["paths"], cfg["root"]
    ops = []
    for s in skills(cfg):
        canon = p["skill_install_dir"] / s.name  # real dir + symlinked SKILL.md: skillindex's os.walk skips dir symlinks
        ops.append(("canon", canon / "SKILL.md", s / "SKILL.md"))
        ops += [("link", h / s.name, canon) for h in p["skill_hosts"] if h.parent.is_dir()]
    for f in instructions(cfg):
        ops += [("link", h / f.name, f) for h in p["instruction_hosts"] if h.is_dir()]
    ops.append(("import", p["claude_md"], ["@" + f.name for f in instructions(cfg)]))
    snippets = hook_snippets(cfg)
    if (snippets or _load_managed(cfg)) and p["claude_dir"].is_dir():  # no snippets left but a manifest: still clean up managed hooks
        ops.append(("hook_merge", p["claude_dir"] / "settings.json", snippets))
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
        elif kind == "hook_merge":
            real, existing, managed = Path(os.path.realpath(dst)), {}, _load_managed(cfg)
            try:
                if real.exists():
                    existing = json.loads(real.read_text())
                merged = merge_hooks(existing, tgt, cfg["root"], managed=managed, warn=lambda m: msgs.append("warning: " + m))
            except (OSError, ValueError) as e:  # never replace a settings file we cannot parse: it holds permissions/env/MCP
                msgs.append(f"warning: {dst} unusable ({e}); hook merge skipped, file left untouched")
                continue
            msgs.append(f"{would}merge hooks {[s.name for s in tgt]} into {dst}")
            if not dry_run:
                if real.exists():
                    backup(real, copy_only=True)
                write_json_atomic(dst, merged)
                write_json_atomic(_manifest_path(cfg), managed)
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
    manifest.ensure(cfg, True)
    print(install(cfg))
    rows = doctor.checks(cfg, offline=True)
    for n, s, dt in rows:
        print(f"{s:>4}  {n:<26} {dt}")
    return 1 if any(s != "ok" for n, s, _ in rows if n.startswith("harness")) else 0
