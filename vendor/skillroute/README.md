# skillroute (vendored snapshot)

Snapshot of the Jev skill router that runs from `~/.agents/tools/` (`skillroute.py` CLI/engine,
`skills_gateway.py` MCP server). Kept here so changes are reviewed and tested.
`test_gateway.py` is the live acceptance script (needs `~/.agents/skill-index.json`);
hermetic pytest coverage is in `tests/test_skillroute_multiselect.py`.

Multi-select: a skill is returned if it scores >= 0.50 and >= `rel_floor` (0.70) of the best
match, capped at `top_k`. `--rel-floor 0` / `rel_floor: 0` restores "everything above 0.50".

Sync after editing: `cp vendor/skillroute/{skillroute,skills_gateway,test_gateway}.py ~/.agents/tools/`

## Project profiles (deterministic, free routing)

`skillroute-profiles.json` (live copy: `~/.agents/skillroute-profiles.json`, override
`SKILLROUTE_PROFILES`) pins skills to keyword rules per project. The project is matched
by name in the resolved scope (`SKILLROUTE_SCOPE`/`CLAUDE_PROJECT_DIR`) or the cwd. A rule
hit answers `source: "profile"`, `cache: "profile"`, 0 requests, $0, no Jev call; rules'
skills are unioned in rule order and capped at the profile's `top_k`. No hit falls through
to cache/Jev. Keywords match case-insensitively at a word start (`animat` hits `animation`).
`--no-cache` and `--eval` bypass profiles. `skill_doctor` reports unresolved pinned names.
Sync: `cp vendor/skillroute/skillroute-profiles.json ~/.agents/skillroute-profiles.json`.

## Adaptive routing (learned per project, mostly free)

Per project (T3 worktrees share their main checkout's project), learned only from settled,
non-degraded Jev answers and stored in the answer cache's SQLite file:

1. **Hot set** - a skill Jev selects `SKILLROUTE_PIN_USES` (2) times is pinned; unused for
   `SKILLROUTE_EVICT_DAYS` (7) days it is evicted and its count restarts. Free answers only
   refresh the idle clock; they never count as evidence.
2. **Cascade** - Jev first ranks only the hot set (1 batch + judge, ~2 requests vs ~5); a miss
   escalates to the full catalog. An in-set answer is accepted only if its top match is >= 0.70
   (`CASCADE_ACCEPT`), so a weak in-set hit cannot beat a better skill outside the hot set. Break-even is a ~0.5-0.6 hit rate, so a project whose decayed
   hit rate falls under 0.6 (after 5 warm-up attempts) skips the cascade, probing every 10th turn.
3. **Fuzzy reuse** - a turn >= 0.85 token-cosine (0.70 while over the daily pace) to a past Jev-answered turn (0.90 for "no skill
   needed") reuses that answer: `source: "fuzzy"`, 0 requests. Skills gone from the index = miss.
4. **Shadow audit** - 1 in 10 fuzzy hits is re-checked with full Jev. Agreement means the two
   skill sets overlap >= 0.5 (Jaccard). Disagreement returns the
   fresh answer (`cache: "audit"`) and deletes the stale row; under 90% agreement over the last
   20 audits (min 5) fuzzy reuse pauses for 24 h.

`SKILLROUTE_ADAPTIVE=0` turns it all off; `--no-cache` and `--eval` bypass it; `cache_clear()`
forgets it. `skill_doctor` -> `adaptive` shows per-project hot set, cascade rate, audit agreement.
Profiles (above) remain the cold-start seed and are checked first.

## Monthly budget (hard cap, shared by every Jev caller)

`JEV_MONTHLY_USD` (default **$3.00**) is enforced from a persistent ledger
(`JEV_BUDGET_PATH`, default `~/.agents/cache/jev-budget.sqlite3`) that both skillroute and the
prompt shim write to, per day and per source.

- **Hard cap:** at `cap - $0.01` `ask()` refuses to send anything (`degraded`, `budget: true`).
- **Pacing:** today's spend is held to `(remaining budget) / (days left)`, so unspent days roll
  forward and the cap is never hit early. Over the allowance, routing serves only free tiers:
  profile, exact cache, and fuzzy reuse at a looser similarity (0.70 / 0.80, no audits).
  `JEV_PACING=0` disables pacing; the hard cap stays.
- A request with no reported cost, or one that timed out, is booked at $0.0003 so it never counts
  as free. An unreadable ledger fails closed. `skill_doctor` -> `budget` shows spend by source.

## Order-robust stage 1 (replayed on 20 real turns, $0.05)

Stage-1 scores are per-batch softmaxes, comparable only inside one batch. So:

- **Equal batches over the name-sorted catalog** (393 skills -> 4 x ~98, never a short last batch whose priors inflate).
- **Finalists per batch**: the top 3 of every batch (`PER_BATCH_TOP`), not a global top 8; stage 2 judges the union (<= `FINALISTS_MAX` 20). Final-pick agreement between two catalog layouts rose from 0.77 (global top 8 vs the other layout) to 0.89.
- **Two-sided gate**: some skill applies if the best prior >= 0.40 *or* some batch's `1 - P(none)` >= 0.85 (`GATE_FLOOR`). Either alone misfired on the replay (best prior alone rejected a real turn that peaked at 0.39 in one layout; `1 - P(none)` alone passed "no skill" turns at 0.54-0.80); together 0 errors in both layouts. Only 20 turns, 2 of them negative, so recalibrate from the feedback log.
- **Optional ensemble** (`SKILLROUTE_ENSEMBLE=1`, off by default): a second stage-1 pass with the skills dealt round-robin, run in parallel with the first (same latency), union of finalists, mean gate. About double the stage-1 cost, and only while today's spend is under 70% of the pacing allowance. Off because the replay showed no gain: against a leave-one-out consensus it scored F1 0.75 vs 0.79-0.81 for a single per-batch pass (n=18, so noisy). Turn it on only if the feedback log later shows it helps.
- **Only convincing answers are learned or reused**: a full-catalog pick whose match is under 0.70 is returned but never pinned (checked per pick) into the hot set or stored for fuzzy reuse. Shadow audits count an answer as agreeing at >= 0.5 overlap (Jaccard), not exact equality, because layout noise reshuffles the tail.

## Quality levers (measured on 12 real turns)

- **8 stage-2 finalists** (`FINALISTS`, now used by the hot-set cascade; the full path uses the per-batch union above): stage 1 is a per-batch softmax, so its top 5 miss often; reordering the catalog changed the final picks on 7-9 of 12 turns. F1 against a wide consensus: 5 finalists 0.65, 8 finalists 0.75, 12 finalists 0.75. Cost: about +$0.00004 per call. Longer stage-2 descriptions and similarity-clustered batches did not help.
- **`explicit_only` skills** compete only when the turn names them (`/name`, or the name as a whole word; short names need the slash). About 12% cheaper per call and fewer distractors. `SKILLROUTE_INCLUDE_EXPLICIT=1` restores the old behaviour.
- **Feedback log** (`~/.agents/cache/skillroute-feedback.jsonl`, `SKILLROUTE_FEEDBACK_PATH`, `SKILLROUTE_FEEDBACK=0` to disable): each routed answer and each `skill_load` is recorded; `skill_doctor` reports `feedback.follow_rate`, the share of routes whose picked skill was loaded within 15 minutes. This is the first real quality signal; loads made through the host's own Skill tool are not seen.
- Not worth it (measured): 200 -> 80/40 character descriptions (62%/57% of picks kept), one big batch (API max 255 options, and cost is per token).
- Not worth it (measured, 37 positive real turns): a local-LLM shortlist (qwen 35B-A3B reads the catalog, top 40 plus BM25@20, ~43 options to Jev). Recall of Jev's picks 0.70; F1 against a full Jev run 0.46 vs 0.75 for a reshuffled full Jev run; cost $0.00014 vs $0.00101 per call. As a front tier gated on stage-1 prior >= 0.6 it accepts 46% of turns at F1 0.75, which saves about 30% of Jev spend (about $0.3/month) for 32 GB of RAM, 3-8 s latency (p95 8.5 s, 133 s cold start) and an ollama dependency.
