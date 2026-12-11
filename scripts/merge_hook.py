#!/usr/bin/env python3
"""Idempotently merge a hook snippet ({"hooks": {Event: [group,...]}}) into ~/.claude/settings.json. Backs up first; never removes anything.
Reuses wsl_t3.harness.merge_hooks (same dedupe, malformed-snippet skipping, atomic write-through-symlink).
usage: merge_hook.py <snippet.json> [--settings PATH] [--root PATH] [--dry-run]. Prints 'added N' / 'already present'."""
import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from wsl_t3.harness import merge_hooks, write_json_atomic  # noqa: E402

ap = argparse.ArgumentParser(description="Idempotently merge a hook snippet into Claude settings.json.")
ap.add_argument("snippet", help="Path to hook snippet JSON file")
ap.add_argument("--settings", default=None, help="Target settings.json path (default: ~/.claude/settings.json)")
ap.add_argument("--root", default=None, help="Repo root for {root} expansion (default: repo root)")
ap.add_argument("--dry-run", action="store_true", help="Report changes without writing")
ns = ap.parse_args()

sp = Path(ns.settings).expanduser() if ns.settings else Path.home() / ".claude/settings.json"
root = Path(ns.root).expanduser() if ns.root else Path(__file__).resolve().parents[1]
real = Path(os.path.realpath(sp))


def count(c):
    return sum(len(g) for g in c.get("hooks", {}).values() if isinstance(g, list))


try:
    cfg = json.loads(real.read_text()) if real.exists() else {}
    merged = merge_hooks(cfg, [ns.snippet], root)
except (OSError, ValueError) as e:
    sys.exit(f"merge_hook: cannot merge into {sp}: {e}; file left untouched")
added = count(merged) - count(cfg)

if added and not ns.dry_run:
    if real.exists():
        shutil.copy2(real, real.with_name(f"{real.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}"))
    write_json_atomic(sp, merged)

print(f"{'would add' if ns.dry_run else 'added'} {added} hook group(s)" if added else "already present")
