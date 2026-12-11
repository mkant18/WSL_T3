#!/usr/bin/env python3
"""Idempotently merge a hook snippet ({"hooks": {Event: [group,...]}}) into ~/.claude/settings.json. Backs up first; never removes anything.
Reuses wsl_t3.harness.merge_hooks (same dedupe, atomic write-through-symlink).
Fail-closed: an unreadable/unparseable snippet, or one whose groups are all skipped, exits non-zero with a
stderr message — it must never look like 'already present' (callers treat exit status as the check).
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


def fail(msg):
    print(f"merge_hook: {msg}", file=sys.stderr)
    sys.exit(1)


# Pre-validate the snippet: merge_hooks skips unusable files/groups with a warning, which would make a
# broken snippet indistinguishable from the idempotent 'already present' case.
try:
    snip_data = json.loads(Path(ns.snippet).read_text())
except (OSError, ValueError) as e:
    fail(f"cannot read/parse snippet {ns.snippet}: {e}")
snip_hooks = snip_data.get("hooks") if isinstance(snip_data, dict) else None
if not isinstance(snip_hooks, dict) or not snip_hooks:
    fail(f"snippet {ns.snippet} has no 'hooks' object")
if not any(
    isinstance(groups, list)
    and any(isinstance(g, dict) and isinstance(g.get("hooks"), list) for g in groups)
    for groups in snip_hooks.values()
):
    fail(f"snippet {ns.snippet} contains no usable hook groups (all skipped)")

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
