#!/usr/bin/env bash
# Read-only end-to-end check of the whole web stack. Run after a WSL restart (post_merge_setup does not need it). Exit 0 only if every line is OK.
cd "$(dirname "$0")/.."
FAIL=0
chk() { local n="$1"; shift; if out=$("$@" 2>&1); then printf '  OK    %s\n' "$n"; else printf '  FAIL  %s  %s\n' "$n" "$(echo "$out" | tail -1 | cut -c1-120)"; FAIL=1; fi; }
echo "web stack check ($(date +%T))"
chk "docker group active in this shell"        bash -c 'id -nG | tr " " "\n" | grep -qx docker'
chk "docker usable without sudo"               docker info
chk "docker.service enabled"                   bash -c '[ "$(systemctl is-enabled docker.service)" = enabled ]'
chk "docker.service active"                    bash -c '[ "$(systemctl is-active docker.service)" = active ]'
chk "pinned sharp-search image cached"         bash -c 'docker image inspect "${SHARP_SEARCH_IMAGE:-ghcr.io/belluxx/sharp-search-mcp:1.2.1}"'
chk "Task Scheduler: WSL_T3 Docker Boot"       bash -c 'powershell.exe -NoProfile -Command "Get-ScheduledTask -TaskName \"WSL_T3 Docker Boot\"" | grep -q "WSL_T3 Docker Boot"'
chk "MCP 'web' registered + connected"         bash -c 'claude mcp list 2>&1 | grep -E "^web:" | grep -q Connected'
chk "web gateway schema <= 180 tokens + fetch gate" uv run --quiet python -m wsl_t3.fetchbench fixtures/blocked_urls.txt --mcp "$HOME/.local/bin/web-gateway-mcp" --max-schema-tokens 180
chk "fallback hook merged into settings"       python3 scripts/merge_hook.py harness/hooks/web-fallback.json --dry-run
chk "fallback hook fires on a blocked WebFetch" bash -c 'echo "{\"tool_name\":\"WebFetch\",\"hook_event_name\":\"PostToolUse\",\"tool_response\":\"403\"}" | python3 "$HOME/.local/bin/web_fallback.py" | grep -q mcp__web__fetch'
[ "$FAIL" = 0 ] && echo "ALL OK" || echo "SOME CHECKS FAILED"
exit "$FAIL"
