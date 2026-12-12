# Shim practice patches: shipping plan

Scope: three edits to `harness/prompt_practices.yaml`, plus the replay fixture and tests that guard them. Source evidence is in `staged/2026-12-12-shim-expansion/REPORT.md` (local, gitignored).

| # | Commit | Change | Evidence |
|---|---|---|---|
| 1 | router `{task}` | `skill_router_discipline` names the `task` argument (50 -> 39 tokens) | 14 `skill_route` invalid-argument errors in 14 sessions |
| 2 | trim delusional | `delusional_amplifier` 54 -> 40 tokens | invariant: <= 40 tokens per practice |
| 3 | trim lauren | `lauren_tan_verification` 66 -> 36 tokens | same |
| + | guard | `fixtures/shim_corpus/shim_corpus.jsonl` (326 anonymised rows) and `tests/test_prompt_shim_expansion.py` | keeps 1-3 from regressing |

## Invariants
1. Each practice instruction <= 40 tokens; worst-case injection <= 250 tokens (tests enforce both).
2. No new runtime dependency. No regex/intent changes, so match behaviour is unchanged.
3. Fixture holds no emails, URLs, paths, 3+ digit runs, or token prefixes (tests enforce).

## Blast radius and reversibility
- Live harness: `~/.claude` symlinks point at this repo's `main`, so merging changes every host's injected text on the next prompt. Prompt wording only; no hook or code path changes.
- `harness/prompt_practices.yaml` is outside `wsl-t3 apply`'s boundary, so this ships as a feature-branch PR.
- Revert: `git revert <commit>` per practice (each commit is independent), or `wsl-t3 shim disable <practice>` for an instant, uncommitted off-switch.

## Steps
1. **Branch gate (pre-merge).** `bash scripts/verify.sh` exits 0; CI green on the PR.
2. **Wording spot-check (pre-merge).** `wsl-t3 shim test --offline --mode off "make a plan to speed up the build"` prints the trimmed text and `Active practices` line.
3. **Merge order:** #36 (shim review + injection log) first so the observation clock starts, then this PR. Use merge commits (repo convention), then `wsl-t3 sync` so symlinks and caches refresh.
4. **Smoke (post-merge).** `wsl-t3 shim list --json` shows all four practices enabled; a fresh session's first reply begins with the `Active practices:` line.
5. **Observe (2 weeks).** Needs the shim-review PR (#36) merged first, so the hook starts writing `$STATE/shim_inject.jsonl`; weekly `/wsl-t3-audit` then carries a SHIM REVIEW block (`wsl-t3 shim review`):
   - Per-practice friction/100 and win/100, injected vs not (reported only with >= 5 sessions per side).
   - Budget lint stays clean (no practice > 40 tokens).
   - `skill_route` invalid-argument errors (14 in 14 sessions before) are not in the review; re-count them manually from transcripts at the 2-week mark and expect ~0.
6. **Rollback triggers.** Any of: the review emits an `effect` finding for a practice (friction/100 up >= 2 or win/100 down >= 2, >= 5 sessions per side); `skill_route` invalid-argument errors still occur after 2 weeks; a user report that a trimmed practice stopped being followed. Action: revert the matching commit.

## Gate
```
bash scripts/verify.sh            # exit 0, "ALL GATES PASSED"
uv run pytest -q tests/test_prompt_shim_expansion.py tests/test_prompt_shim.py
```
Expected: both pass; `git diff origin/main --stat` shows only `harness/prompt_practices.yaml`, the fixture, two test files, and this doc.
