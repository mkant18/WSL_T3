# Batching tool calls
- Several HTTP calls or a big JSON response: one Bash loop of `curl ... | jq` printing only the distilled result (same tokens as Code Mode, local IP; pass creds as `$ENV_VAR`, never inline).
- Local files/shell: `ctx_batch_execute`/`ctx_execute` where loaded, else one combined Bash command.
- `mcp__codemode__code` only for Cloudflare-edge egress: just `http_request`, 1 MB cap, shared IPs (GitHub 403s them), no local access.
- Web page: `mcp__web__fetch`. Single call: call the tool directly.
