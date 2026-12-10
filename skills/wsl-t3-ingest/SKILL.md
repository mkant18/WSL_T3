---
name: wsl-t3-ingest
description: Use when the user pastes an Instagram Reel/post URL (instagram.com/reel/...) or asks to ingest, evaluate or save a Reel. Runs the deterministic wsl-t3 pipeline (download, transcribe, extract repos/skills/MCPs, dedupe) and returns a verdict (Upgrade Harness / Apply to Project / Park / Skip) plus any staged proposal.
---

# wsl-t3-ingest

Never download, transcribe, or read repos yourself; the CLI does it at zero LLM tokens.

1. Run: `wsl-t3 ingest <url> --prepare` (from `~/dev/wsl_t3`: `uv run wsl-t3 ...`).
   - Output `cached: true` or a final verdict => already done; relay it and stop (0 tokens).
   - Output `prepare: true` => a <=3k-token packet (`system`, `user`) is returned.
2. Answer the packet's instructions yourself: reply with ONLY the verdict JSON. Do not read other files.
3. Run: `echo '<json>' | wsl-t3 finalize <reel> - --billed <packet total>` (add `--dry-run` if the user asked for no Notion write).
4. Report in <=4 lines: verdict, fit, target, staged path, Notion status.

Rules
- Staged artifacts live in `~/dev/wsl_t3/staged/`. Never copy them into live projects or the harness without explicit user approval.
- If the user wants no LLM at all: `wsl-t3 ingest <url> --backend heuristic` (one command, 0 tokens).
- `wsl-t3 doctor` diagnoses any failure (cookies, yt-dlp, Notion).
