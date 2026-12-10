#!/usr/bin/env python3
"""PostToolUse / PostToolUseFailure hook: when built-in WebFetch/WebSearch fails or comes back empty/blocked, tell the model once that
mcp__web__fetch / mcp__web__search exist. Deterministic, 0 tokens unless it fires, replaces an always-on CLAUDE.md line."""
import json
import re
import sys

BLOCK = re.compile(r"\b(403|429|401|forbidden|captcha|access denied|just a moment|blocked|unable to fetch|failed to fetch|could not (fetch|retrieve)|enable javascript|robot|rate.?limit)\b", re.I)
HINT = {"WebFetch": "WebFetch failed or was blocked. mcp__web__fetch (reads bot-protected pages as Markdown) is available: call it with the same url.",
        "WebSearch": "WebSearch failed or returned little. mcp__web__search (multi-engine web search) is available: call it with the same query."}


def text_of(resp):
    if isinstance(resp, str):
        return resp
    try:
        return json.dumps(resp)
    except Exception:
        return str(resp)


def main():
    try:
        d = json.load(sys.stdin)
    except ValueError:
        return
    tool = d.get("tool_name")
    if tool not in HINT:
        return
    failed = d.get("hook_event_name") == "PostToolUseFailure" or bool(d.get("error"))
    body = text_of(d.get("tool_response", ""))
    if failed or len(body.strip()) < 200 or BLOCK.search(body[:1500]):
        json.dump({"hookSpecificOutput": {"hookEventName": d.get("hook_event_name") or "PostToolUse", "additionalContext": HINT[tool]}}, sys.stdout)


if __name__ == "__main__":
    main()
