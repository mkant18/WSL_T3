# Execution plan: ship native sharp-fetch as the default (no PR)

Goal: `sharp-fetch` MCP registered and working in Claude Code, Docker running at boot, everything committed + pushed on `feat/grill-wayfinder-sharp-search`. No PR.

Invariants: (1) never commit to main; (2) `scripts/verify.sh` stays green; (3) default MCP adds <=150 schema tokens and <=2500 mean tokens/page; (4) every step idempotent and reversible.

## Steps
1. **Script fit for pre-merge use.** `post_merge_setup.sh` assumes it runs on main after merge. Add `--skip-sync` (no `wsl-t3 sync`; main lacks our files until merge) and make the registered path explicit via the script's own checkout. Registration therefore points at the worktree `~/dev/wsl_t3-wt-grill-wayfinder` for now.
2. **Mitigate the worktree-path fragility.** Registering a worktree path breaks if the worktree is removed. Re-running the script from `~/dev/wsl_t3` after a later merge re-points it (remove-then-add). Record this in the plan doc.
3. **Execute the script** (not dry-run): `--skip-sync --with-search` is NOT used; default = `sharp-fetch` only. Steps it performs: docker enable-at-boot + group, image pre-pull, Task Scheduler entry (UAC prompt, user must accept), `claude mcp add`, gate output.
4. **Verify for real, not by log.** (a) `claude mcp list` shows `sharp-fetch` Connected; (b) `fetchbench` gate prints PASS against the registered command; (c) `schtasks`/`Get-ScheduledTask` shows `WSL_T3 Docker Boot`; (d) `systemctl is-enabled docker.service` = enabled; (e) `scripts/verify.sh` ALL GATES PASSED.
5. **Commit + push** (branch only), including any script fixes found in step 3-4.

## Outcome (executed 2026-12-10)
Opus review applied: gate-before-register, stable `~/.local/bin/sharp-fetch-mcp` symlink (re-run the script from main after a later merge to re-point), `--skip-sync`, pinned+warmed deps (cold start 0.25 s), -32601 errors + integer offset in the shim, RPC timeout in fetchbench, PATH-safe `dk`, refuse `--reboot-wsl` in a Claude session, task script logged and distro-aware. Deliberately NOT taken: dropping `docker.service` enable + the boot task (you asked for Docker at startup); offline replay fixture and `wsl-t3 up/down` (future work).
Gate output: gain=9 pages, mean_tokens=1770, schema_tokens=100: PASS; `claude mcp list`: sharp-fetch Connected.

## Risks to check
- UAC prompt declined/unattended -> task not registered; script must report it, not claim success.
- `claude mcp add` in a nested session may write config the running session doesn't hot-load; needs restart/`/mcp` to appear.
- `set -u` + unset vars, `dk` (sudo -g docker) env/PATH loss for `uv`.
- Docker boot task and the existing `Boot WSL2 T3Code` ordering; 45 s delay assumption.
