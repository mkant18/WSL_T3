---
name: wsl-t3-audit
description: Use for `/wsl-t3-audit`, weekly harness audit, telemetry audit, or harness health. Builds a <=4k-token audit packet, stages fixes, evaluates merged patches.
---

# wsl-t3-audit

1. Run `wsl-t3 audit --prepare` (fallback: `cd ~/dev/wsl_t3 && uv run wsl-t3 audit --prepare`). Returns `total`, `candidates`, `patch_history`, etc.
2. Reply with ONLY a JSON array of fixes :
   - `hook`: `{"hooks": {...}}`; local simple commands only (no network, eval, base64, rm -rf, `$(...)`, outside-repo paths)
   - `skill`: `SKILL.md` <=400 tokens, frontmatter `name:` MUST equal `slug`, plus `description:`
   - `instruction`: <=3 lines, <=150 tokens, MUST set `prune_target`
   - `cluster_id`: integer `id` from `candidates`; copy `fingerprint` verbatim as the safe key.
   - Protect `WIN` anchors. Fingerprint DEGRADED/ROLLED_BACK in `patch_history`: escalate (`instruction -> skill -> hook`) or skip by omitting it from the array; a failed `hook` is always skipped.
3. `echo '<json>' | wsl-t3 audit-finalize - --billed <total>` (`--billed` = packet `total`, integer; 0 if unknown; add `--dry-run` or `--no-notion` if asked). Invalid proposals go to `rejected` with a reason; the rest still stage.
4. Report Health Score, Skill ROI, staged paths, rejected items, next: `wsl-t3 apply <slug>`, `wsl-t3 audit-dismiss <id>`, `wsl-t3 evaluate <slug>`.
