# Batching tool calls
- Several HTTP calls or a big JSON response: one Bash loop of `curl ... | jq` printing only the distilled result (same tokens as Code Mode, local creds/IP).
- `mcp__codemode__code` only when the call must egress from Cloudflare's edge. It has just `http_request`, a 1 MB cap, shared IPs (GitHub 403s them), no local access.
- Web page: `mcp__web__fetch`. Single call: call the tool directly.
