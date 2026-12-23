"""Third-party host plugins: harness/plugins.yaml -> each host's native plugin manager.

Explicit `wsl-t3 plugins` only (network + third-party code), never part of install/sync. codex pins via `--ref <sha>`;
antigravity has no pin flag, so the pinned commit is fetched into a temp dir and installed from there. claude is print-only."""
import json
import re
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

import yaml

HOSTS = ("claude", "codex", "antigravity")
BIN = {"claude": "claude", "codex": "codex", "antigravity": "agy"}
_SHA = re.compile(r"[0-9a-f]{40}")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def load(cfg):
    """{name: {repo, ref, hosts: {host: id}}} from harness/plugins.yaml; malformed entries raise ValueError (a pin must never be silently dropped)."""
    p = Path(cfg["root"]) / "harness" / "plugins.yaml"
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) if p.is_file() else {}
    out = {}
    for name, spec in ((raw or {}).get("plugins") or {}).items():
        if not isinstance(spec, dict) or not _REPO.fullmatch(str(spec.get("repo", ""))) or not _SHA.fullmatch(str(spec.get("ref", ""))):
            raise ValueError(f"plugins.yaml: {name!r} needs repo owner/name and a 40-hex commit ref")
        hosts = {h: str(spec[h]) for h in HOSTS if spec.get(h)}
        out[str(name)] = {"repo": spec["repo"], "ref": spec["ref"], "hosts": hosts, "note": str(spec.get("note", ""))}
    return out


def _installed(cfg, host, ident, run):
    if host == "codex":
        path = Path(cfg["paths"]["codex_config"])
        try:
            return ident in (tomllib.loads(path.read_text()).get("plugins") or {})
        except (OSError, tomllib.TOMLDecodeError):
            return False
    if host == "antigravity":
        r = run(["agy", "plugin", "list", "--json"], capture_output=True, text=True, timeout=60)
        try:
            return r.returncode == 0 and any(p.get("name") == ident for p in json.loads(r.stdout))
        except (ValueError, AttributeError):
            return False
    return False  # claude is not inspected


def _commands(host, spec, ident, dest=None):
    repo, ref = spec["repo"], spec["ref"]
    if host == "claude":
        return [["claude", "plugin", "marketplace", "add", repo], ["claude", "plugin", "install", ident]]
    if host == "codex":
        return [["codex", "plugin", "marketplace", "add", repo, "--ref", ref], ["codex", "plugin", "add", ident]]
    return [["agy", "plugin", "install", dest or f"<{repo}@{ref[:7]}>"]]


def _pinned_checkout(spec, dest, run):
    url = f"https://github.com/{spec['repo']}.git"
    for argv in (["git", "init", "-q", dest], ["git", "-C", dest, "fetch", "-q", "--depth", "1", url, spec["ref"]],
                 ["git", "-C", dest, "checkout", "-q", "FETCH_HEAD"]):
        r = run(argv, capture_output=True, text=True, timeout=180)
        if r.returncode:
            raise RuntimeError(((r.stderr or r.stdout).strip().splitlines() or ["git failed"])[-1])
    shutil.rmtree(Path(dest) / ".git", ignore_errors=True)


def run_plugins(cfg, apply=False, only=None, host=None, run=subprocess.run, which=shutil.which):
    """One result line per (plugin, host). apply=False never changes anything (status / dry-run); claude lines are always print-only."""
    lines, plugins = [], load(cfg)
    if only and only not in plugins:
        raise ValueError(f"unknown plugin {only!r}; known: {', '.join(plugins)}")
    for name, spec in plugins.items():
        if only and name != only:
            continue
        for h in (x for x in HOSTS if not host or x == host):
            ident = spec["hosts"].get(h)
            tag = f"{name:<20} {h:<12}"
            if not ident:
                lines.append(f"{tag} n/a (no plugin route)")
            elif h == "claude":
                lines.append(f"{tag} manual: " + " && ".join(" ".join(c) for c in _commands(h, spec, ident)))
            elif not which(BIN[h]):
                lines.append(f"{tag} skipped ({BIN[h]} not installed)")
            elif _installed(cfg, h, ident, run):
                lines.append(f"{tag} installed")
            elif not apply:
                lines.append(f"{tag} missing: " + " && ".join(" ".join(c) for c in _commands(h, spec, ident)))
            else:
                try:
                    with tempfile.TemporaryDirectory(prefix="wsl-t3-plugin-") as tmp:
                        dest = str(Path(tmp) / name)
                        if h == "antigravity":
                            _pinned_checkout(spec, dest, run)
                        for argv in _commands(h, spec, ident, dest):
                            r = run(argv, capture_output=True, text=True, timeout=300)
                            if r.returncode:
                                raise RuntimeError(((r.stderr or r.stdout).strip().splitlines() or ["failed"])[-1])
                    lines.append(f"{tag} installed now")
                except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                    lines.append(f"{tag} FAILED: {e}")
    return lines
