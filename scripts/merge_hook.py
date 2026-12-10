#!/usr/bin/env python3
"""Idempotently merge a hook snippet ({"hooks": {Event: [group,...]}}) into ~/.claude/settings.json. Backs up first; never removes anything.
usage: merge_hook.py <snippet.json> [--settings PATH] [--dry-run]. Prints 'added N' / 'already present'."""
import json
import shutil
import sys
import time
from pathlib import Path

args = [a for a in sys.argv[1:] if not a.startswith("--")]
dry = "--dry-run" in sys.argv
sp = Path(sys.argv[sys.argv.index("--settings") + 1]) if "--settings" in sys.argv else Path.home() / ".claude/settings.json"
if "--settings" in sys.argv:
    args = [a for a in args if a != str(sp)]
snippet = json.loads(Path(args[0]).read_text())["hooks"]
cfg = json.loads(sp.read_text())
hooks = cfg.setdefault("hooks", {})
added = 0
for event, groups in snippet.items():
    have = {h.get("command") for g in hooks.get(event, []) for h in g.get("hooks", [])}
    for g in groups:
        if all(h.get("command") in have for h in g.get("hooks", [])):
            continue
        hooks.setdefault(event, []).append(g)
        added += 1
if added and not dry:
    shutil.copy(sp, sp.with_name(f"{sp.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}"))
    sp.write_text(json.dumps(cfg, indent=2) + "\n")
print(f"{'would add' if dry else 'added'} {added} hook group(s)" if added else "already present")
