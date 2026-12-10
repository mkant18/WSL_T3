# Plan: Docker + sharp-search, lightweight

**Axis:** weight. The timid version is "install Docker Desktop, leave it running, always-on MCP". The delusional version: **zero idle footprint, zero new always-on tokens, one command to adopt, one command to undo.**

**Invariants:** (1) idle cost = 0 MB / 0 processes / 0 tokens until a fetch is needed; (2) `scripts/verify.sh` stays green, no new Python deps in the harness; (3) fully reversible (`claude mcp remove sharp-search`, `sudo apt remove docker-ce`).

**Gate (only printed output counts):**
```
uv run python -m wsl_t3.fetchbench fixtures/blocked_urls.txt --mcp "scripts/sharp-search-mcp"
```
must print `gain>=3 ... PASS`. If it prints FAIL, the tool is not adopted and nothing below ships.

## Measured results (2026-12-10, fixtures/blocked_urls.txt, 20 URLs)
| fetcher | pages | median |
|---|--:|--:|
| plain HTTP baseline | 7/20 | 0.11 s |
| **Tier 0** native `scripts/sharp-fetch-mcp` (no Docker, no Deno challenge) | **16/20** | 0.35 s |
| Tier 2 Docker `scripts/sharp-search-mcp` (search+fetch) | 16/20 | 0.42 s |

Both PASS the gate (gain 9 >= 3). **Default = Tier 0** (fetch is the whole win; zero Docker). Docker (Tier 1/2) is installed with socket activation (`docker.service` disabled, `docker.socket` enabled; verified daemon starts on first `docker info`) and is kept only for the `search` tool.
Registration is deferred until this branch is merged (the launcher path must exist on `main`): `claude mcp add -s user sharp-fetch -- ~/dev/wsl_t3/scripts/sharp-fetch-mcp`.

## Tiers (use the first that works)
**Tier 0, no Docker at all (try first, 30 min).** `fetch.py` is 399 lines needing only `curl_cffi` + `lxml` (+ an optional compiled Deno `challenge` binary for JS bot checks). Fetch is the part that beat the built-in tool; search needs SearXNG and can stay on built-in WebSearch. Run `fetch.py` natively from a throwaway `uv` env under `state/` and bench it. Pass => no Docker, no daemon, ~50 MB, done. Fail on JS-challenge pages => Tier 1.

**Tier 1, native Docker Engine in WSL (systemd already on).**
1. `curl -fsSL https://get.docker.com | sudo sh && sudo usermod -aG docker $USER`, then `wsl --shutdown` and reopen.
2. Idle engine is ~100 MB; set `sudo systemctl disable docker` + socket activation (`docker.socket` stays enabled) so the daemon only starts when something touches the socket: idle ~0.
3. Why not Docker Desktop: runs a Windows VM, needs the Windows app open, integration toggled per distro.

**Tier 2, the MCP entry.** `scripts/sharp-search-mcp` (this PR): pinned image tag (no per-start `--pull=always` network round trip), pulls once on first use, hardened flags (`--read-only --cap-drop ALL --memory 512m`), container lives only for the session's stdio pipe. Register globally once with `claude mcp add -s user sharp-search -- ~/dev/wsl_t3/scripts/sharp-search-mcp`.

## Harness integration (token-cheap)
- **0 always-on instruction lines.** Tool schema is 974 chars (~250 tokens) only if registered; to avoid even that, register it project-scoped or enable per session.
- Routing rule lives in the on-demand skill/MCP description, not CLAUDE.md: "use sharp-search `fetch` when WebFetch returns a block/empty page".
- `wsl-t3 doctor` gains a check: docker present, daemon reachable, image cached (follow-up).

## Rollout order
1. Docker unblocked by you (Tier 1 command above) or Tier 0 trial by me.
2. Run the gate. 3. PASS => `claude mcp add`. FAIL => close this plan, record the numbers.
