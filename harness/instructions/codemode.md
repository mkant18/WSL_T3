# Batching tool calls (Code Mode)
- Several remote API/HTTP calls, or a big JSON response to filter: write ONE `mcp__codemode__code` script. It calls `codemode.*` tools, loops, filters and aggregates in JS, and returns only the distilled result. Don't chain sequential calls.
- Local files/shell: codemode runs on Cloudflare and cannot see this disk. Use `ctx_batch_execute`/`ctx_execute` (context-mode) where loaded, else one combined Bash command.
- Reading a web page: `mcp__web__fetch`. A single call: call the tool directly.
