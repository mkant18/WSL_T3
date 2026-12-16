#!/usr/bin/env python3
"""Stop hook: before the agent declares done, require verification when tracked source files are modified. Deterministic, stdlib only.
Loop safety: exits 0 at once when stop_hook_active is truthy, and overrides (exit 0) after 3 consecutive blocks in a session
(counter in $WSL_T3_STOP_VERIFY_STATE_DIR, default <tmp>/wsl_t3_stop_verify-<uid>; reset by any clean stop).
Env: WSL_T3_STOP_VERIFY_CMD=<cmd> runs that command (timeout WSL_T3_STOP_VERIFY_TIMEOUT, default 60s) and blocks only if it fails;
set it to ''/0/off/skip to bypass the hook. Unset = block once with a reminder to run the repo's verification.
Opt-in: WSL_T3_JOURNEY_RECEIPT checks fresh journey evidence, even on a clean tree;
WSL_T3_JOURNEY_TIER=tier0 bypasses this additional check (default tier1).
Fail-open: garbage/empty stdin, non-git cwd, no modified source files, or any internal error exits 0."""
import hashlib
import importlib.util
from pathlib import Path
import json
import os
import re
import subprocess
import sys
import tempfile

SRC_EXT = (".py", ".ts", ".tsx", ".js", ".go", ".rs", ".yaml", ".sh")
CAP = 3
BYPASS = {"", "0", "off", "false", "skip", "no"}
HINTS = (("scripts/verify.sh", "bash scripts/verify.sh"), ("pyproject.toml", "pytest -q"), ("package.json", "npm test"),
         ("go.mod", "go test ./..."), ("Cargo.toml", "cargo test"))


def modified_sources(cwd):
    """Tracked source files that differ from HEAD (staged or not); None when cwd is not a usable git work tree."""
    try:
        r = subprocess.run(["git", "-C", cwd, "status", "--porcelain=v1", "-z", "--untracked-files=no"],
                           capture_output=True, text=True, timeout=5)
    except Exception:
        return None
    if r.returncode:
        return None
    ents, files, i = r.stdout.split("\0"), [], 0
    while i < len(ents):
        e = ents[i]
        i += 1
        if len(e) < 4:
            continue
        if e[0] in "RC":  # rename/copy: next entry is the old path
            i += 1
        if e[3:].endswith(SRC_EXT):
            files.append(e[3:])
    return files


def _state_path(data, cwd):
    sid = re.sub(r"[^\w.-]", "_", str(data.get("session_id") or ""))[:80] or hashlib.sha1(cwd.encode()).hexdigest()[:16]
    base = os.environ.get("WSL_T3_STOP_VERIFY_STATE_DIR") or os.path.join(tempfile.gettempdir(), f"wsl_t3_stop_verify-{getattr(os, 'getuid', lambda: 0)()}")
    return os.path.join(base, sid + ".json")


def _load(path):
    try:
        with open(path) as f:
            return int(json.load(f).get("blocks", 0))
    except Exception:
        return 0


def _save(path, n):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump({"blocks": n}, f)
        os.replace(tmp, path)
    except Exception:
        pass


def _hint(cwd):
    for marker, cmd in HINTS:
        if os.path.exists(os.path.join(cwd, marker)):
            return cmd
    return "the repo's test/verify command"


def main():
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else None
    except Exception:
        return 0
    if not isinstance(data, dict) or data.get("stop_hook_active"):  # MUST come first: prevents Stop-hook loops
        return 0
    cmd = os.environ.get("WSL_T3_STOP_VERIFY_CMD")
    if cmd is not None and cmd.strip().lower() in BYPASS:
        return 0
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and data.get("cwd") else os.getcwd()
    if not os.path.isdir(cwd):
        return 0
    state = _state_path(data, cwd)
    receipt = os.environ.get("WSL_T3_JOURNEY_RECEIPT")
    tier = os.environ.get("WSL_T3_JOURNEY_TIER", "tier1")
    if receipt and tier != "tier0":
        # Explicit opt-in: also covers clean committed and untracked changes.
        # Read/validate only; never execute any argv found in the receipt.
        module_path = Path(__file__).resolve().parents[2] / "src/wsl_t3/journey.py"
        spec = importlib.util.spec_from_file_location("wsl_t3_journey_check", module_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        receipt_path = Path(receipt)
        if not receipt_path.is_absolute():
            receipt_path = Path(cwd) / receipt_path
        code, result = mod.check(receipt_path, root=cwd, tier=tier)
        if code == 0 and cmd is None:
            _save(state, 0)
            return 0
        if code != 0:
            n = _load(state)
            if n >= CAP:
                return 0
            _save(state, n + 1)
            print("wsl-t3 stop-verify: journey evidence missing/invalid: " + result.get("error", "blocked")
                  + ". Run wsl-t3 journey check --receipt <path>; fix evidence before claiming verified.", file=sys.stderr)
            return 2
        # Valid journey proof supplements an explicitly configured verification
        # command; retain its existing source-change checks and loop cap.
    files = modified_sources(cwd)
    if not files:
        if os.path.exists(state):
            _save(state, 0)
        return 0
    n = _load(state)
    if n >= CAP:  # override: the agent was reminded enough times this session
        return 0
    shown = ", ".join(files[:5]) + (f" (+{len(files) - 5} more)" if len(files) > 5 else "")
    if cmd is not None:
        try:
            r = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True,
                               timeout=float(os.environ.get("WSL_T3_STOP_VERIFY_TIMEOUT", "60")))
        except Exception:  # timeout / spawn failure: do not trap the agent
            return 0
        if r.returncode == 0:
            _save(state, 0)
            return 0
        tail = "\n".join(((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-15:])[-1500:]
        msg = f"wsl-t3 stop-verify: `{cmd}` failed (exit {r.returncode}) with modified source files ({shown}). Fix it before finishing.\n{tail}"
    else:
        msg = (f"wsl-t3 stop-verify: source files are modified ({shown}) but nothing was verified. Run {_hint(cwd)} now, read the full output, "
               "and report the real result; fix failures before declaring done.")
    _save(state, n + 1)
    print(msg, file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        rc = main()
    except Exception:  # fail-open
        rc = 0
    sys.exit(rc)
