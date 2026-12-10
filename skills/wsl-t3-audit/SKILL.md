---
name: wsl-t3-audit
description: Use for `/wsl-t3-audit`, weekly harness audit, telemetry audit, or harness health. Syncs telemetry, builds a <=4k-token audit packet, stages fixes, and evaluates merged patches.
---

# wsl-t3-audit

1. Run `wsl-t3 audit --prepare` (fallback: `cd ~/dev/wsl_t3 && uv run wsl-t3 audit --prepare`).
   - Returns `<=4,000` tokens (`system`, `user`, `total`, `health`, `candidates`, `anchors`, `patch_history`).
2. Reply with ONLY a JSON array of fixes using the lever hierarchy (first that works):
   - `hook` (0 tokens): Claude settings JSON `{"hooks": {...}}`
   - `skill` (on-demand): `SKILL.md` `<=400` tokens with `name:` and `description:` frontmatter
   - `instruction` (always-loaded): `<=3` non-empty lines, `<=150` tokens, MUST name `prune_target`
   - Protect `WIN` anchors. If `patch_history` shows `DEGRADED`/`ROLLED_BACK` for a fingerprint, escalate lever (`instruction -> skill -> hook`) or skip.
3. Pipe JSON into finalize:
   `echo '<json>' | wsl-t3 audit-finalize - --billed <total>` (add `--dry-run` or `--no-notion` if asked).
4. Report Health Score, top Skill ROI, staged paths (`staged/<date>-audit-<slug>/`), rejected items, and next commands: `wsl-t3 apply <slug>`, `wsl-t3 audit-dismiss <id>`, `wsl-t3 evaluate <slug>`.
