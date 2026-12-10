"""Harness control plane: install/sync Git-tracked assets (skills, instructions, shim, git hook) into agent hosts."""
import copy
import datetime
import json
import shutil
import subprocess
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


def merge_hooks(existing_cfg, snippet_paths, root):
    """Idempotently merge hook snippet JSON files into an existing Claude settings dict."""
    cfg = copy.deepcopy(existing_cfg) if existing_cfg else {}
    hooks = cfg.setdefault("hooks", {})
    root_str = str(root)
    for path in snippet_paths:
        snippet = json.loads(Path(path).read_text()).get("hooks", {})
        for event, groups in snippet.items():
            have = {h.get("command") for g in hooks.get(event, []) for h in g.get("hooks", [])}
            for g in groups:
                g_copy = copy.deepcopy(g)
                for h in g_copy.get("hooks", []):
                    if isinstance(h.get("command"), str):
                        h["command"] = h["command"].replace("{root}", root_str)
                cmds = [h.get("command") for h in g_copy.get("hooks", [])]
                if cmds and all(c in have for c in cmds):
                    continue
                hooks.setdefault(event, []).append(g_copy)
                have.update(c for c in cmds if c is not None)
    return cfg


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
    if snippets and p["claude_dir"].is_dir():
        ops.append(("hook_merge", p["claude_dir"] / "settings.json", snippets))
    ops.append(("shim", p["shim"], SHIM.format(root=root)))
    ops.append(("hooks", root / ".githooks", ".githooks"))
    return ops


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
        except (OSError, json.JSONDecodeError):
            return False
        return merge_hooks(existing, tgt, cfg["root"]) == existing
    return git(cfg["root"], "config", "--get", "core.hooksPath", check=False) == tgt


def status(cfg):
    return [(f"harness {k} {d.name}", "ok" if _ok(cfg, k, d, t) else "warn", str(d) if k != "hooks" else "core.hooksPath=.githooks")
            for k, d, t in _want(cfg)]


def install(cfg, dry_run=False):
    """Idempotent. Anything pre-existing that is not already the right link is moved to backup_dir first."""
    ts, msgs, would = datetime.datetime.now().strftime("%Y%m%d-%H%M%S"), [], "would " if dry_run else ""

    def backup(path):
        b = cfg["paths"]["backup_dir"] / ts / str(path).lstrip("/").replace("/", "__")
        msgs.append(f"{would}back up {path} -> {b}")
        if not dry_run:
            b.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(b))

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
            existing = {}
            if dst.exists() or dst.is_symlink():
                try:
                    existing = json.loads(dst.read_text())
                except (OSError, json.JSONDecodeError):
                    existing = {}
                backup(dst)
            msgs.append(f"{would}merge hooks {[s.name for s in tgt]} into {dst}")
            if not dry_run:
                merged = merge_hooks(existing, tgt, cfg["root"])
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(json.dumps(merged, indent=2) + "\n")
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
