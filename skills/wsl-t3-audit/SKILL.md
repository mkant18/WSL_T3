---
name: wsl-t3-audit
description: Use for `/wsl-t3-audit`, weekly harness audit, telemetry audit, or harness health. Builds a <=4k-token audit packet, stages fixes, evaluates merged patches.
---

# wsl-t3-audit

1. Run `wsl-t3 audit --prepare` (or `uv run` in `~/dev/wsl_t3`).
2. Reply with ONLY a JSON array of fixes:
   - `hook`: `{"hooks": {...}}`; simple local commands only (no network, eval, base64, rm -rf, `$(...)`, outside-repo paths)
   - `skill`: `SKILL.md` <=400 tokens, frontmatter `name:` = `slug`, plus `description:`
   - `instruction`: <=3 lines, <=150 tokens, MUST set `prune_target`
   - `cluster_id`: `id` from `candidates`; copy `fingerprint` verbatim.
   - Protect `WIN` anchors. DEGRADED/ROLLED_BACK fingerprint in `patch_history`: escalate (`instruction -> skill -> hook`) or omit; a failed `hook` is always skipped.
3. `echo '<json>' | wsl-t3 audit-finalize - --billed <total>` (`total` from packet; 0 if unknown; `--dry-run`/`--no-notion` if asked). Invalid proposals go to `rejected`.
4. SHIM REVIEW findings: never put `prompt_practices.yaml` edits in the array (outside `apply`). Draft a candidate YAML in `staged/`, gate it with `wsl-t3 shim review --candidate <yaml>`, propose as a PR.
5. Report Health Score, Skill ROI, staged paths, rejected, shim findings; next: `wsl-t3 apply <slug>`, `audit-dismiss <id>`, `evaluate <slug>`.
