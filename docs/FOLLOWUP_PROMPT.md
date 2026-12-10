# Follow-up session prompt: multi-item ingest + practice write-ups

Context: WSL_T3 (this repo) ingests Instagram Reels/carousels/other URLs with zero LLM tokens, then judges with one <=3,000-token prompt and writes to Notion via `nsb`. Read README.md, config.yaml, src/wsl_t3/{extract,cli,judge,notion,stage}.py first. Invariants stay: re-ingest = 0 tokens and <500 ms, read-only on user projects/harness, writes only to staged/, state/ and Notion, verify.sh must pass.

## Goal
Upgrade the harness, aggressively and without timidity, around two observed failures.

### 1. One reel = many items (3 to 10)
Today one reel produces ONE verdict and ONE Notion note, with the other items buried in the body. Instead:
- Treat every distinct item (tool, repo, skill, MCP, plugin, CLI, convention, workflow practice, config change) as its own record: its own dedupe key (repo/URL/normalised name), its own GitHub enrichment, its own verdict, its own Notion note linked back to the source reel.
- Keep the reel as a parent record listing its children.
- Budget: <=3,000 input tokens TOTAL per reel, not per item. Design a batched judge prompt that scores all items in one call (shared system+manifest, compact per-item rows, JSON array out), and a per-item fallback for items already judged (0 tokens, reuse by item key).
- Items already known from another reel cost 0 tokens and just add a "seen again in <reel>" link.
- Do not drop unresolved items (e.g. named headings OCR'd from carousels): keep them as items with status "needs resolution".

### 2. Practices with no named tool are signal, not noise
The user sent the reel for a reason. Never skip these.
- Extract the practice itself as an item (title + 1-2 sentence description from the transcript/slides).
- For every such item write a short NSB note: why it should NOT be integrated (with evidence from the manifest, e.g. already covered by an installed skill), or HOW it could be integrated (a CLAUDE.md rule, hook, skill, slash command, workflow change, config tweak).
- Where integration is plausible, stage a draft in staged/ (draft SKILL.md, CLAUDE.md snippet or hook config) for approval. Never write outside staged/.
- Verdict "Skip" is allowed only with a written reason; heuristic skips for "no named tool" are removed.

## Deliverables
1. Schema/store changes (items table, reel->items parent links), migration-safe.
2. Extractor change to emit practices as first-class items.
3. Batched judge + budget guard + tests proving <=3,000 tokens for a 10-item reel.
4. Notion adapter: one note per item + parent reel note; practice notes with a "Why / How to integrate" section.
5. Re-ingest of the 8 existing reels (see state/) to prove it; duplicate-proof stays 0 tokens.
6. Update verify.sh with a multi-item gate and a practice-note gate; keep ALL GATES PASSED.

## Notes
- Heuristic judge over-scores (TokenEconomizer = 90). Prefer setting ANTHROPIC_API_KEY for the real LLM judge; otherwise calibrate the heuristic.
- nsb writes need NSB_TRUST=full; the Project property is a relation (needs a Notion ID), so projects are tags.
- Instagram cookies: `wsl-t3 cookies --login` then `wsl-t3 cookies`.
- Report honestly if any gate or number cannot be met.
