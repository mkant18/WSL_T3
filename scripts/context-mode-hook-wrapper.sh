#!/usr/bin/env bash
# context-mode hook wrapper for the wsl_t3 pinned pilot (v2.2.14, bundle 714a05e).
# Pure bash until the allowlist passes: node is spawned only inside the two pilot repos.

# Kill switch.
[ "${CONTEXT_MODE_DISABLED:-0}" = "1" ] && exit 0

# 2-repo allowlist.
case "${CLAUDE_PROJECT_DIR:-$PWD}" in
  "$HOME/dev/quantify"|"$HOME/dev/quantify/"*|"$HOME/dev/jev-charging-support-germany"|"$HOME/dev/jev-charging-support-germany/"*) ;;
  *) exit 0 ;;
esac

INPUT="$(cat)"

# Pinned pilot policy: WebFetch is never intercepted (web-fallback.json + mcp__web__fetch handle it).
WF_RE='"tool_name"[[:space:]]*:[[:space:]]*"WebFetch"'
if [[ "$INPUT" =~ $WF_RE ]]; then
  exit 0
fi

# Pinned pilot policy: ctx_upgrade is never allowed to run (deny before hook.mjs is reached).
TOOL_RE='"tool_name"[[:space:]]*:[[:space:]]*"[^"]*ctx_upgrade'
EVT_RE='"hook_event_name"[[:space:]]*:[[:space:]]*"PreToolUse"'
if [[ "$INPUT" =~ $TOOL_RE && "$INPUT" =~ $EVT_RE ]]; then
  printf '%s\n' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"ctx_upgrade is blocked by wsl-t3 pinned pilot policy"}}'
  exit 0
fi

BUNDLE="${CONTEXT_MODE_BUNDLE_DIR:-$HOME/.local/share/wsl_t3/plugins/context-mode/714a05e}"
# Bundle not materialized yet: nothing to run, so do not break every tool call.
[ -f "$BUNDLE/hook.mjs" ] || exit 0

CONTEXT_MODE_DATA_DIR="${CONTEXT_MODE_DATA_DIR:-$HOME/.local/state/wsl_t3/context-mode-pilot}"
if [ ! -d "$CONTEXT_MODE_DATA_DIR" ]; then
  mkdir -p -m 700 "$CONTEXT_MODE_DATA_DIR" 2>/dev/null
fi
export CONTEXT_MODE_DATA_DIR
export CONTEXT_MODE_REQUIRE_SECURITY=1

exec node "$BUNDLE/hook.mjs" --agent claude-code <<<"$INPUT"
