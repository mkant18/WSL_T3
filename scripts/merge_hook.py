#!/usr/bin/env python3
"""Idempotently merge a hook snippet ({"hooks": {Event: [group,...]}}) into ~/.claude/settings.json. Backs up first; never removes anything.
usage: merge_hook.py <snippet.json> [--settings PATH] [--root PATH] [--dry-run]. Prints 'added N' / 'already present'."""
import argparse
import copy
import json
import shutil
import time
from pathlib import Path

ap = argparse.ArgumentParser(description="Idempotently merge a hook snippet into Claude settings.json.")
ap.add_argument("snippet", help="Path to hook snippet JSON file")
ap.add_argument("--settings", default=None, help="Target settings.json path (default: ~/.claude/settings.json)")
ap.add_argument("--root", default=None, help="Repo root for {root} expansion (default: repo root)")
ap.add_argument("--dry-run", action="store_true", help="Report changes without writing")
ns = ap.parse_args()

sp = Path(ns.settings).expanduser() if ns.settings else Path.home() / ".claude/settings.json"
root = Path(ns.root).expanduser() if ns.root else Path(__file__).resolve().parents[1]

snippet = json.loads(Path(ns.snippet).read_text())["hooks"]
cfg = json.loads(sp.read_text()) if sp.exists() else {}
hooks = cfg.setdefault("hooks", {})
added = 0
for event, groups in snippet.items():
    have = {h.get("command") for g in hooks.get(event, []) for h in g.get("hooks", [])}
    for g in groups:
        g_copy = copy.deepcopy(g)
        for h in g_copy.get("hooks", []):
            if isinstance(h.get("command"), str):
                h["command"] = h["command"].replace("{root}", str(root))
        cmds = [h.get("command") for h in g_copy.get("hooks", [])]
        if cmds and all(c in have for c in cmds):
            continue
        hooks.setdefault(event, []).append(g_copy)
        have.update(c for c in cmds if c is not None)
        added += 1

if added and not ns.dry_run:
    if sp.exists():
        shutil.copy(sp, sp.with_name(f"{sp.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}"))
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps(cfg, indent=2) + "\n")

print(f"{'would add' if ns.dry_run else 'added'} {added} hook group(s)" if added else "already present")
