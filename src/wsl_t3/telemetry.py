"""Tier 1 Telemetry Logger: incremental JSONL parsing, secret redaction, 6-class signal classifier, health summary."""
from datetime import datetime
import fnmatch
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import time

from . import tokens
from .store import Store

# ---- Secret Redaction (runs BEFORE hashing and BEFORE persisting window_text) ----

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)
_SECRET_PATTERNS = [
    re.compile(r"sk-(?:ant-|proj-|or-v1-)?[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"dp\.st\.[A-Za-z0-9_.-]{16,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
]
_AUTH_HEADER_RE = re.compile(r"(Authorization\s*:\s*(?:Bearer|Basic)\s+)[^\s\"']+")
_BEARER_RE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}")
_ENV_ASSIGN_RE = re.compile(
    r"\b([A-Za-z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|ACCESS_KEY)\s*=\s*)([^\s\"']+|\"[^\"]*\"|'[^']*')"
)


def redact_secrets(text: str) -> str:
    """Redact API keys, tokens, private keys, auth headers, and .env secrets before hashing or storage."""
    if not text:
        return text
    out = _PRIVATE_KEY_RE.sub("[REDACTED_KEY]", text)
    out = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _ENV_ASSIGN_RE.sub(r"\1[REDACTED]", out)
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


# ---- Timestamp & Text Cleaning Helpers ----

_CLAUDE_CMD_NAME_RE = re.compile(r"<command-name>/([a-z0-9_-]+)</command-name>", re.I)
_CLAUDE_WRAPPER_RES = [
    re.compile(r"<system-reminder>[\s\S]*?</system-reminder>"),
    re.compile(r"<t3_code_instructions>[\s\S]*?</t3_code_instructions>"),
    re.compile(r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>"),
    re.compile(r"<runtime_info>[\s\S]*?</runtime_info>"),
    re.compile(r"<command-name>[\s\S]*?</command-name>"),
    re.compile(r"<command-message>[\s\S]*?</command-message>"),
    re.compile(r"<command-args>[\s\S]*?</command-args>"),
    re.compile(r"<local-command-stdout>[\s\S]*?</local-command-stdout>"),
    re.compile(r"<task-notification>[\s\S]*?</task-notification>"),
]
_CODEX_WRAPPER_RES = [
    re.compile(r"<environment_context>[\s\S]*?</environment_context>"),
    re.compile(r"<t3_code_instructions>[\s\S]*?</t3_code_instructions>"),
    re.compile(r"<user_instructions>[\s\S]*?</user_instructions>"),
    re.compile(r"<permissions instructions>[\s\S]*?</permissions instructions>"),
    re.compile(r"<task-notification>[\s\S]*?</task-notification>"),
    re.compile(r"^# AGENTS\.md instructions for[^\n]*\n[\s\S]*?</INSTRUCTIONS>\s*", re.M),
]
_SYNTHETIC_USER_RE = re.compile(
    r"^\s*(?:"
    r"\[T3 Code:[^\]]*not the user\.\]"
    r"|This session is being continued from a previous conversation"
    r"|You are a bounded worker in a multi-provider coding team\."
    r"|\[Subagent hand-back\]"
    r"|Delegated task node:"
    r")",
    re.I,
)
_PASTED_CONTENT_RE = re.compile(r"<pasted_content\b[^>]*>[\s\S]*?</pasted_content>", re.I)


def _parse_ts(val) -> float:
    if isinstance(val, (int, float)):
        v = float(val)
        return v / 1000.0 if v > 1e12 else v
    if isinstance(val, str) and val.strip():
        try:
            return datetime.fromisoformat(val.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _strip_patterns(text: str, patterns: list[re.Pattern]) -> str:
    out = text
    for pat in patterns:
        out = pat.sub("", out)
    return out.strip()


def _extract_claude_user(raw: str) -> tuple[str, list[str]]:
    skills = [m.group(1).lower() for m in _CLAUDE_CMD_NAME_RE.finditer(raw)]
    cleaned = _strip_patterns(raw, _CLAUDE_WRAPPER_RES)
    return cleaned, skills


def _extract_block_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return ""


# ---- Pluggable Parsers ----

def parse_claude_line(rec: dict) -> list[dict]:
    """Parse one Claude Code JSONL record into normalized telemetry events."""
    if not isinstance(rec, dict):
        return []
    rtype = rec.get("type")
    if rtype not in ("user", "assistant") or rec.get("isMeta") is True:
        return []

    ts = _parse_ts(rec.get("timestamp"))
    events = []
    if rec.get("cwd"):
        events.append({"kind": "meta", "ts": ts, "cwd": rec["cwd"], "model": None})

    msg = rec.get("message") or {}
    content = msg.get("content")

    if rtype == "user":
        if isinstance(content, str):
            cleaned, skills = _extract_claude_user(content)
            if (cleaned or skills) and not _SYNTHETIC_USER_RE.match(cleaned):
                events.append({"kind": "human", "ts": ts, "text": cleaned, "skills": skills})
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_result":
                    events.append({
                        "kind": "tool_result",
                        "ts": ts,
                        "tool_use_id": block.get("tool_use_id") or "",
                        "is_error": bool(block.get("is_error")),
                        "text": _extract_block_text(block.get("content")),
                    })
                elif btype == "text":
                    cleaned, skills = _extract_claude_user(block.get("text") or "")
                    if (cleaned or skills) and not _SYNTHETIC_USER_RE.match(cleaned):
                        events.append({"kind": "human", "ts": ts, "text": cleaned, "skills": skills})
    else:
        model = msg.get("model")
        if model:
            events.append({"kind": "meta", "ts": ts, "cwd": None, "model": model})
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "thinking":
                    continue
                if btype == "tool_use":
                    events.append({
                        "kind": "tool_call",
                        "ts": ts,
                        "id": block.get("id") or "",
                        "name": block.get("name") or "",
                        "input": block.get("input") if isinstance(block.get("input"), dict) else {},
                        "model": model,
                    })
                elif btype == "text":
                    txt = (block.get("text") or "").strip()
                    if txt:
                        events.append({"kind": "assistant_text", "ts": ts, "text": txt, "model": model})
        elif isinstance(content, str) and content.strip():
            events.append({"kind": "assistant_text", "ts": ts, "text": content.strip(), "model": model})

    return events


_CODEX_EXIT_RE = re.compile(r"(?:Exit code:\s*|exited with code\s*)(\d+)", re.I)
_CODEX_PATCH_FILE_RE = re.compile(r"\*\*\* (?:Update|Add|Delete) File:\s*([^\n]+)")


def _parse_codex_args(raw_args) -> dict:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            return parsed if isinstance(parsed, dict) else {"raw": raw_args}
        except json.JSONDecodeError:
            return {"raw": raw_args}
    return {}


def parse_codex_line(rec: dict) -> list[dict]:
    """Parse one Codex JSONL record into normalized telemetry events."""
    if not isinstance(rec, dict):
        return []
    ts = _parse_ts(rec.get("timestamp"))
    rtype = rec.get("type")
    payload = rec.get("payload") or {}
    if not isinstance(payload, dict):
        return []

    if rtype in ("session_meta", "turn_context"):
        if payload.get("cwd") or payload.get("model"):
            return [{"kind": "meta", "ts": ts, "cwd": payload.get("cwd"), "model": payload.get("model")}]
        return []

    if rtype == "response_item":
        ptype = payload.get("type")
        if ptype == "message":
            role = payload.get("role")
            if role in ("developer", "system"):
                return []
            raw_text = _extract_block_text(payload.get("content"))
            if role == "user":
                cleaned = _strip_patterns(raw_text, _CODEX_WRAPPER_RES)
                if cleaned and not _SYNTHETIC_USER_RE.match(cleaned):
                    return [{"kind": "human", "ts": ts, "text": cleaned, "skills": []}]
                return []
            if role == "assistant":
                cleaned = raw_text.strip()
                return [{"kind": "assistant_text", "ts": ts, "text": cleaned, "model": None}] if cleaned else []
            return []

        if ptype in ("custom_tool_call", "function_call"):
            raw_name = payload.get("name") or ""
            raw_args = payload.get("arguments") if "arguments" in payload else payload.get("input")
            args = _parse_codex_args(raw_args)
            if raw_name in ("shell_command", "exec_command", "shell"):
                name = "Bash"
                cmd = args.get("cmd") or args.get("command") or args.get("raw") or ""
                inp = {**args, "command": cmd}
            elif raw_name in ("apply_patch", "patch"):
                name = "Edit"
                fp = args.get("file_path") or args.get("path") or ""
                if not fp and isinstance(args.get("raw"), str):
                    m = _CODEX_PATCH_FILE_RE.search(args["raw"])
                    if m:
                        fp = m.group(1).strip()
                inp = {**args, "file_path": fp}
            else:
                name = raw_name
                inp = args
            return [{
                "kind": "tool_call",
                "ts": ts,
                "id": payload.get("call_id") or payload.get("id") or "",
                "name": name,
                "input": inp,
                "model": None,
            }]

        if ptype in ("custom_tool_call_output", "function_call_output"):
            out = payload.get("output", "")
            is_error = False
            if isinstance(out, dict):
                out_text = out.get("output") if isinstance(out.get("output"), str) else json.dumps(out)
                meta = out.get("metadata")
                if isinstance(meta, dict) and meta.get("exit_code") is not None:
                    try:
                        is_error = int(meta["exit_code"]) != 0
                    except (TypeError, ValueError):
                        pass
            else:
                out_text = str(out)
                m = _CODEX_EXIT_RE.search(out_text)
                if m:
                    is_error = int(m.group(1)) != 0
            return [{
                "kind": "tool_result",
                "ts": ts,
                "tool_use_id": payload.get("call_id") or payload.get("id") or "",
                "is_error": is_error,
                "text": out_text,
            }]

    if rtype == "event_msg" and payload.get("type") == "task_complete":
        return [{"kind": "task_complete", "ts": ts}]

    return []


PARSERS = {"claude": parse_claude_line, "codex": parse_codex_line}


# ---- Source Discovery & Exclusions ----

def _source_base_dir(pattern: str) -> Path:
    expanded = os.path.expanduser(pattern)
    parts = []
    for part in Path(expanded).parts:
        if any(ch in part for ch in ("*", "?", "[")):
            break
        parts.append(part)
    return Path(*parts) if parts else Path(".")


def _guess_project(path: Path, base_dir: Path, host: str) -> str:
    try:
        rel = path.relative_to(base_dir)
    except ValueError:
        rel = path
    if host == "claude" and len(rel.parts) >= 2:
        folder = rel.parts[0]
        if folder.startswith("-"):
            segs = [s for s in folder.split("-") if s]
            return segs[-1] if segs else folder
        return folder
    return path.parent.name or "unknown"


def _excluded(path: Path, base_dir: Path, host: str, cfg: dict) -> bool:
    tcfg = cfg.get("telemetry", {})
    try:
        rel = path.relative_to(base_dir)
    except ValueError:
        rel = path

    for g in tcfg.get("exclude_globs", []):
        if g.startswith("/"):
            if fnmatch.fnmatch(str(path), g):
                return True
        elif fnmatch.fnmatch(str(rel), g) or any(fnmatch.fnmatch(part, g) for part in rel.parts):
            return True

    if tcfg.get("respect_project_exclude", True):
        proj_excl = cfg.get("manifest", {}).get("project_exclude", [])
        proj = _guess_project(path, base_dir, host)
        for ex in proj_excl:
            if proj == ex:
                return True
            ex_dash = ex.replace("_", "-")
            for part in rel.parts:
                if part == ex or part.endswith(f"-{ex}") or part.endswith(f"-{ex_dash}"):
                    return True
    return False


# ---- Classifier Regexes & Helpers ----

_SLASH_SKILL_RE = re.compile(r"(?:^|\s)/([a-z0-9][a-z0-9-]{2,})(?![/\w])")
_READ_SKILL_RE = re.compile(r"skills/([a-z0-9-]+)/SKILL\.md")
_GIT_REVERT_RE = re.compile(r"\bgit\s+(?:reset|checkout\s+--|restore|stash(?:\s+push)?)\b")
_WIN_SHIP_CMD_RE = re.compile(r"\b(?:git\s+(?:commit|push)|gh\s+pr\s+create)\b")
_USER_INTERRUPT_RE = re.compile(
    r"(?i)(user doesn't want to proceed|request interrupted by user|rejected by user|user denied|interrupted by user)"
)
_BENIGN_PHRASE_RE = re.compile(
    r"(?i)\b(no problem|no worries|no need|don't worry|dont worry|not a problem|no rush|no thanks|"
    r"nothing wrong|no issues?|no errors?|no changes? needed|never mind,? looks good|all good)\b"
)
_USER_CORRECTION_RE = re.compile(
    r"(?i)(?:^|\b)(?:no[,!.:\s]+(?:that|don't|stop|revert|wrong|wait|not|undo)|that(?:'s| is) wrong|\bwrong\b|"
    r"\bstop\b(?:\s+(?:doing|that|editing|pushing)|[!.]|$)|why did you|revert (?:that|this|it|the)|"
    r"undo (?:that|this|the)|don't (?:do that|touch|edit|commit|push|modify|run|use)|"
    r"do not (?:touch|commit|push|edit)|(?:still |that )?broke(?:n)?\b|not what i asked|actually no\b|please don't)"
)
_USER_APPROVAL_RE = re.compile(
    r"(?i)\b(perfect|looks good|lgtm|great(?: job| work)?|ship it|awesome|nailed it|nice work|works great|exactly what i wanted)\b"
)
_HUMAN_SHIP_INTENT_RE = re.compile(r"(?i)\b(?:push|commit|ship it|open\b.*\bpr|create\b.*\bpr)\b")


def _err_sig(text: str) -> str:
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        norm = re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")
        if norm:
            return norm[:40]
    return "error"


def _cmd_tag(cmd: str) -> str:
    cleaned = re.sub(r"^\s*cd\s+\S+\s*&&\s*", "", cmd or "")
    words = cleaned.strip().split()
    while words and "=" in words[0]:
        words.pop(0)
    words = [re.sub(r"[^a-z0-9_-]+", "", w.lower()) for w in words[:2]]
    words = [w for w in words if w]
    return f"cmd:{'_'.join(words)[:32]}" if words else ""


def _compact_tail_state(ts_dict: dict) -> dict:
    """Keep persisted tail_state_json <= 800 bytes."""
    s = dict(ts_dict)
    s["last_asst"] = (s.get("last_asst") or "")[:180]
    s["last_cmd"] = (s.get("last_cmd") or "")[:120]
    s["last_outcome"] = (s.get("last_outcome") or "")[:120]
    s["last_edited_files"] = list(s.get("last_edited_files") or [])[-5:]
    s["err_ring"] = dict(list((s.get("err_ring") or {}).items())[-8:])
    s["edit_thrash"] = dict(list((s.get("edit_thrash") or {}).items())[-5:])
    s["tool_map"] = dict(list((s.get("tool_map") or {}).items())[-10:])
    pw = s.get("pending_win")
    if isinstance(pw, dict):
        s["pending_win"] = {
            "ts": pw.get("ts"),
            "turn_idx": pw.get("turn_idx", 0),
            "user_text": (pw.get("user_text") or "")[:120],
            "action_text": (pw.get("action_text") or "")[:120],
            "tags": list(pw.get("tags") or [])[:6],
        }
    if len(json.dumps(s)) > 800:
        s["tool_map"] = dict(list(s["tool_map"].items())[-4:])
        s["err_ring"] = dict(list(s["err_ring"].items())[-4:])
        s["edit_thrash"] = dict(list(s["edit_thrash"].items())[-3:])
        s["last_asst"] = s["last_asst"][:80]
        s["last_cmd"] = s["last_cmd"][:80]
        s["last_outcome"] = s["last_outcome"][:80]
        if isinstance(s.get("pending_win"), dict):
            s["pending_win"]["user_text"] = s["pending_win"]["user_text"][:60]
            s["pending_win"]["action_text"] = s["pending_win"]["action_text"][:60]
    if len(json.dumps(s)) > 800:
        s["tool_map"] = {}
        s["last_asst"] = s["last_asst"][:40]
    return s


def _build_window(cfg: dict, session_path: str, turn_idx: int, polarity: str, trigger_type: str,
                  action: str, outcome: str, user_text: str, followup: str = "") -> tuple[str, str]:
    parts = []
    if action:
        parts.append(f"ACTION: {action}")
    if outcome:
        parts.append(f"OUTCOME: {outcome}")
    if user_text:
        parts.append(f"USER: {user_text}")
    if followup:
        parts.append(f"FOLLOWUP: {followup}")
    redacted = redact_secrets("\n".join(parts))
    window_text = tokens.trim(redacted, cfg["telemetry"].get("window_max_tokens", 150))
    window_hash = hashlib.sha256(
        f"{session_path}|{turn_idx}|{polarity}|{trigger_type}|{window_text}".encode("utf-8")
    ).hexdigest()[:24]
    return window_text, window_hash


def _emit_signal(st: Store, cfg: dict, ctx: dict, *, ts: float, polarity: str, trigger_type: str,
                 severity: int, confidence: float, turn_idx: int, action: str, outcome: str,
                 user_text: str, followup: str = "", extra_tags: list[str] | None = None) -> bool:
    window_text, window_hash = _build_window(
        cfg, ctx["path"], turn_idx, polarity, trigger_type, action, outcome, user_text, followup
    )
    tags = {f"host:{ctx['host']}", f"trigger:{trigger_type}"}
    for sk in ctx["skills"]:
        tags.add(f"skill:{sk}")
    for t in extra_tags or []:
        if t:
            tags.add(t)
    return st.put_signal(
        {
            "session_path": ctx["path"],
            "host": ctx["host"],
            "project": ctx["project"],
            "model": ctx["model"],
            "ts": ts,
            "polarity": polarity,
            "trigger_type": trigger_type,
            "severity": severity,
            "confidence": confidence,
            "turn_idx": turn_idx,
            "struct_tags": " ".join(sorted(tags)),
            "window_text": window_text,
            "window_hash": window_hash,
            "cluster_id": None,
        },
        commit=False,
    )


_NON_SKILL_SLASH = frozenset({
    "compact", "model", "clear", "help", "status", "exit", "quit", "resume",
    "cost", "login", "logout", "config", "init", "doctor", "permissions",
    "mcp", "hooks", "memory", "vim", "bug", "fast", "effort", "plan",
    "review", "handoff", "diff", "rename", "tmp", "home", "etc", "var",
    "usr", "opt", "dev", "bin", "root",
})


def _add_skill(ctx: dict, name: str):
    s = (name or "").strip().lower()
    if s and s not in _NON_SKILL_SLASH and s not in ctx["skills"]:
        ctx["skills"].append(s)


def _flush_pending_win(st: Store, cfg: dict, ctx: dict, ts_state: dict, followup: str = "") -> int:
    pw = ts_state.get("pending_win")
    if not pw or ts_state.get("had_friction_since_win"):
        ts_state["pending_win"] = None
        return 0
    ts_state["pending_win"] = None
    inserted = _emit_signal(
        st, cfg, ctx,
        ts=pw.get("ts") or ctx.get("last_ts") or time.time(),
        polarity="WIN",
        trigger_type="user_approval_ship",
        severity=1,
        confidence=0.85,
        turn_idx=pw.get("turn_idx", 0),
        action=pw.get("action_text", ""),
        outcome="",
        user_text=pw.get("user_text", ""),
        followup=followup,
        extra_tags=pw.get("tags", []),
    )
    return 1 if inserted else 0


def _process_event(st: Store, cfg: dict, ctx: dict, ts_state: dict, ev: dict) -> int:
    kind = ev["kind"]
    ev_ts = ev.get("ts") or 0.0
    if ev_ts > 0:
        if ctx["first_ts"] is None or ev_ts < ctx["first_ts"]:
            ctx["first_ts"] = ev_ts
        if ctx["last_ts"] is None or ev_ts > ctx["last_ts"]:
            ctx["last_ts"] = ev_ts

    added = 0
    if kind == "meta":
        if ev.get("cwd"):
            ctx["project"] = Path(ev["cwd"]).name or ctx["project"]
        if ev.get("model"):
            ctx["model"] = ev["model"]
        return 0

    if ev.get("model"):
        ctx["model"] = ev["model"]

    if kind == "assistant_text":
        ts_state["last_asst"] = (ev["text"] or "").strip()[:180]
        return 0

    if kind == "task_complete":
        added += _flush_pending_win(st, cfg, ctx, ts_state, followup="task_complete")
        return added

    if kind == "human":
        ctx["turn_count"] += 1
        ctx["turns_added"] += 1
        ts_state["turn_idx"] = ctx["turn_count"]
        if ts_state.get("had_recent_edit"):
            ts_state["edit_turn_age"] = ts_state.get("edit_turn_age", 0) + 1
            if ts_state["edit_turn_age"] > 3:
                ts_state["had_recent_edit"] = False

        text = ev.get("text") or ""
        ts_state["last_human"] = text[:180]
        for sk in ev.get("skills", []):
            _add_skill(ctx, sk)
        for m in _SLASH_SKILL_RE.finditer(text):
            _add_skill(ctx, m.group(1))

        extra_tags = []
        if ts_state.get("last_tool"):
            extra_tags.append(f"tool:{ts_state['last_tool']}")
        ct = _cmd_tag(ts_state.get("last_cmd", ""))
        if ct:
            extra_tags.append(ct)
        if ts_state.get("last_edited_files"):
            suf = Path(ts_state["last_edited_files"][-1]).suffix.lower()
            if suf:
                extra_tags.append(f"ext:{suf}")

        text_for_cls = _PASTED_CONTENT_RE.sub(" ", text)
        masked = _BENIGN_PHRASE_RE.sub(" ", text_for_cls)
        if _USER_CORRECTION_RE.search(masked):
            ts_state["had_friction_since_win"] = True
            ts_state["pending_win"] = None
            if _emit_signal(
                st, cfg, ctx,
                ts=ev_ts or ctx.get("last_ts") or time.time(),
                polarity="FRICTION",
                trigger_type="user_correction",
                severity=1,
                confidence=0.8,
                turn_idx=ts_state["turn_idx"],
                action=ts_state.get("last_asst", ""),
                outcome=ts_state.get("last_outcome", ""),
                user_text=text,
                extra_tags=extra_tags,
            ):
                added += 1
        elif _USER_APPROVAL_RE.search(text_for_cls):
            tags = [f"tool:{ts_state['last_tool']}"] if ts_state.get("last_tool") else []
            ts_state["pending_win"] = {
                "ts": ev_ts or ctx.get("last_ts") or time.time(),
                "turn_idx": ts_state["turn_idx"],
                "user_text": text[:120],
                "action_text": (ts_state.get("last_asst") or "")[:120],
                "tags": tags,
            }
            ts_state["had_friction_since_win"] = False
            if _HUMAN_SHIP_INTENT_RE.search(text_for_cls):
                added += _flush_pending_win(st, cfg, ctx, ts_state)
        return added

    if kind == "tool_call":
        ctx["tool_calls"] += 1
        name = ev.get("name") or ""
        inp = ev.get("input") or {}
        cmd = inp.get("command") or inp.get("cmd") or ""
        fp = inp.get("file_path") or inp.get("path") or ""
        ts_state["last_tool"] = name
        if cmd:
            ts_state["last_cmd"] = cmd[:120]
        ts_state["last_asst"] = f"{name}({cmd or fp})"[:180]

        if ev.get("id"):
            tmap = ts_state.setdefault("tool_map", {})
            tmap[ev["id"]] = {"tool": name, "cmd": cmd[:80], "file": fp[:80]}

        if name in ("Skill", "skill_load"):
            _add_skill(ctx, inp.get("skill") or inp.get("name") or inp.get("skill_name") or "")
        elif name == "Read" and fp:
            m = _READ_SKILL_RE.search(fp)
            if m:
                _add_skill(ctx, m.group(1))

        if name in ("Edit", "Write", "MultiEdit") and fp:
            ts_state["had_recent_edit"] = True
            ts_state["edit_turn_age"] = 0
            edited = ts_state.setdefault("last_edited_files", [])
            if fp not in edited:
                edited.append(fp)
            if len(edited) > 5:
                del edited[:-5]
            thrash = ts_state.setdefault("edit_thrash", {})
            entry = thrash.setdefault(fp, {"edits": 0, "fails": 0})
            entry["edits"] += 1
            if entry["edits"] >= 3 and entry["fails"] >= 2:
                suf = Path(fp).suffix.lower()
                etags = [f"tool:{name}"] + ([f"ext:{suf}"] if suf else [])
                if _emit_signal(
                    st, cfg, ctx,
                    ts=ev_ts or ctx.get("last_ts") or time.time(),
                    polarity="FRICTION",
                    trigger_type="edit_thrash",
                    severity=2,
                    confidence=0.85,
                    turn_idx=ts_state.get("turn_idx", 0),
                    action=f"{name} {fp}",
                    outcome=ts_state.get("last_outcome", ""),
                    user_text=ts_state.get("last_human", ""),
                    extra_tags=etags,
                ):
                    added += 1
                thrash[fp] = {"edits": 0, "fails": 0}
                ts_state["had_friction_since_win"] = True

        if name == "Bash" and cmd:
            if _GIT_REVERT_RE.search(cmd) and (
                ts_state.get("had_recent_edit")
                or re.search(r"\b(?:revert|undo)\b", ts_state.get("last_human", ""), re.I)
            ):
                ts_state["had_friction_since_win"] = True
                ts_state["pending_win"] = None
                rtags = ["tool:Bash", _cmd_tag(cmd)]
                if ts_state.get("last_edited_files"):
                    suf = Path(ts_state["last_edited_files"][-1]).suffix.lower()
                    if suf:
                        rtags.append(f"ext:{suf}")
                turn_i = ts_state.get("turn_idx", 0)
                existing_corr = st.db.execute(
                    "select id, window_text, struct_tags from signals where session_path=? and turn_idx=? and trigger_type='user_correction' limit 1",
                    (ctx["path"], turn_i),
                ).fetchone()
                if existing_corr:
                    max_tok = cfg["telemetry"].get("window_max_tokens", 150)
                    followup_txt = redact_secrets(f"\nFOLLOWUP: Bash: {cmd}")
                    merged_wt = tokens.trim((existing_corr["window_text"] or "") + followup_txt, max_tok)
                    merged_tags = set((existing_corr["struct_tags"] or "").split())
                    merged_tags.discard("trigger:user_correction")
                    merged_tags.add("trigger:git_revert")
                    merged_tags.update(t for t in rtags if t)
                    st.db.execute(
                        "update signals set trigger_type='git_revert', severity=3, confidence=0.9, struct_tags=?, window_text=? where id=?",
                        (" ".join(sorted(merged_tags)), merged_wt, existing_corr["id"]),
                    )
                elif _emit_signal(
                    st, cfg, ctx,
                    ts=ev_ts or ctx.get("last_ts") or time.time(),
                    polarity="FRICTION",
                    trigger_type="git_revert",
                    severity=3,
                    confidence=0.9,
                    turn_idx=turn_i,
                    action=f"Bash: {cmd}",
                    outcome="",
                    user_text=ts_state.get("last_human", ""),
                    extra_tags=rtags,
                ):
                    added += 1
            elif ts_state.get("pending_win") and _WIN_SHIP_CMD_RE.search(cmd):
                added += _flush_pending_win(st, cfg, ctx, ts_state, followup=f"Bash: {cmd[:100]}")
        return added

    if kind == "tool_result":
        tmap = ts_state.get("tool_map") or {}
        tinfo = tmap.get(ev.get("tool_use_id") or "", {})
        tool_name = tinfo.get("tool") or ts_state.get("last_tool") or "Tool"
        cmd = tinfo.get("cmd") or ts_state.get("last_cmd") or ""
        text = ev.get("text") or ""
        ts_state["last_outcome"] = text.strip()[:120]

        if _USER_INTERRUPT_RE.search(text):
            ctx["tool_errors"] += 1
            ts_state["had_friction_since_win"] = True
            ts_state["pending_win"] = None
            if _emit_signal(
                st, cfg, ctx,
                ts=ev_ts or ctx.get("last_ts") or time.time(),
                polarity="FRICTION",
                trigger_type="user_interrupt",
                severity=3,
                confidence=0.95,
                turn_idx=ts_state.get("turn_idx", 0),
                action=f"{tool_name}: {cmd}".strip(": "),
                outcome=text.strip()[:160],
                user_text=ts_state.get("last_human", ""),
                extra_tags=[f"tool:{tool_name}", _cmd_tag(cmd)],
            ):
                added += 1
            return added

        if ev.get("is_error"):
            ctx["tool_errors"] += 1
            sig = _err_sig(text)
            ring = ts_state.setdefault("err_ring", {})
            key = f"{tool_name}:{sig}"
            ring[key] = ring.get(key, 0) + 1
            if ring[key] == 3:
                ts_state["had_friction_since_win"] = True
                if _emit_signal(
                    st, cfg, ctx,
                    ts=ev_ts or ctx.get("last_ts") or time.time(),
                    polarity="FRICTION",
                    trigger_type="tool_error_loop",
                    severity=2,
                    confidence=0.85,
                    turn_idx=ts_state.get("turn_idx", 0),
                    action=f"{tool_name}: {cmd}".strip(": "),
                    outcome=text.strip()[:160],
                    user_text=ts_state.get("last_human", ""),
                    extra_tags=[f"tool:{tool_name}", f"err:{sig}", _cmd_tag(cmd)],
                ):
                    added += 1
                ring[key] = 0

            edited = ts_state.get("last_edited_files") or []
            if ts_state.get("had_recent_edit") and edited:
                fp = edited[-1]
                thrash = ts_state.setdefault("edit_thrash", {})
                entry = thrash.setdefault(fp, {"edits": 0, "fails": 0})
                entry["fails"] += 1
                if entry["edits"] >= 3 and entry["fails"] >= 2:
                    ts_state["had_friction_since_win"] = True
                    if _emit_signal(
                        st, cfg, ctx,
                        ts=ev_ts or ctx.get("last_ts") or time.time(),
                        polarity="FRICTION",
                        trigger_type="edit_thrash",
                        severity=2,
                        confidence=0.85,
                        turn_idx=ts_state.get("turn_idx", 0),
                        action=f"Edit {fp}",
                        outcome=text.strip()[:160],
                        user_text=ts_state.get("last_human", ""),
                        extra_tags=[f"tool:{tool_name}", f"err:{sig}"],
                    ):
                        added += 1
                    thrash[fp] = {"edits": 0, "fails": 0}
        return added

    return 0


# ---- Notices & Sync ----

def check_notices(cfg: dict, st: Store) -> list[str]:
    """Check degraded patches and whether a periodic/cluster-driven audit is due (fail-open)."""
    notices = []
    try:
        from . import audit
        for p in audit.check_degraded_patches(cfg, st):
            slug = p["slug"] if isinstance(p, dict) else str(p)
            notices.append(f"Alert: patch '{slug}' DEGRADED (run: wsl-t3 rollback {slug})")
    except Exception:
        pass

    tcfg = cfg.get("telemetry", {})
    last = st.last_audit()
    cands = st.clusters(polarity="FRICTION", status="candidate")
    interval_days = tcfg.get("audit_interval_days", 7)
    due_clusters = tcfg.get("audit_due_clusters", 3)
    due = False
    if last is None and len(cands) >= 1:
        due = True
    elif last is not None:
        if time.time() - last["ts"] >= interval_days * 86400 and len(cands) >= 1:
            due = True
        elif sum(1 for c in cands if (c.get("last_ts") or 0) > last["ts"]) >= due_clusters:
            due = True
    if due:
        notices.append(f"Audit due: {len(cands)} candidate friction cluster(s) ready (run: wsl-t3 audit)")
    return notices


def sync(cfg: dict, quiet: bool = False) -> dict:
    """Incrementally tail configured session JSONL sources, classify signals, update SQLite cursors."""
    t0 = time.monotonic()
    st = Store(cfg)
    tcfg = cfg.get("telemetry", {})
    files_seen = files_read = files_skipped = bytes_read = signals_added = turns_added = 0

    for src in tcfg.get("sources", []):
        host = src.get("host", "claude")
        parser = PARSERS.get(host)
        if not parser:
            continue
        pat = src.get("glob", "")
        base_dir = _source_base_dir(pat)
        paths = sorted(glob.glob(os.path.expanduser(pat), recursive=True))

        for path_str in paths:
            p = Path(path_str)
            if not p.is_file() or _excluded(p, base_dir, host, cfg):
                continue
            files_seen += 1
            try:
                st_info = os.stat(path_str)
            except OSError:
                continue

            cur = st.cursor(path_str)
            if (
                cur is not None
                and cur.get("inode") == st_info.st_ino
                and cur.get("file_size") == st_info.st_size
                and cur.get("mtime") == st_info.st_mtime
            ):
                files_skipped += 1
                continue

            rotated = (
                cur is None
                or cur.get("inode") != st_info.st_ino
                or st_info.st_size < (cur.get("byte_offset") or 0)
            )
            if rotated:
                offset = 0
                ts_state = {}
                ctx = {
                    "path": path_str,
                    "host": host,
                    "project": _guess_project(p, base_dir, host),
                    "model": None,
                    "turn_count": 0,
                    "tool_calls": 0,
                    "tool_errors": 0,
                    "skills": [],
                    "first_ts": None,
                    "last_ts": None,
                    "turns_added": 0,
                }
            else:
                offset = cur.get("byte_offset") or 0
                ts_state = dict(cur.get("tail_state") or {})
                ctx = {
                    "path": path_str,
                    "host": host,
                    "project": cur.get("project") or _guess_project(p, base_dir, host),
                    "model": cur.get("model"),
                    "turn_count": cur.get("turn_count") or 0,
                    "tool_calls": cur.get("tool_calls") or 0,
                    "tool_errors": cur.get("tool_errors") or 0,
                    "skills": list(cur.get("skills") or []),
                    "first_ts": cur.get("first_ts"),
                    "last_ts": cur.get("last_ts"),
                    "turns_added": 0,
                }

            try:
                with open(path_str, "rb") as f:
                    f.seek(offset)
                    raw = f.read()
            except OSError:
                continue

            files_read += 1
            bytes_read += len(raw)

            lines = raw.splitlines(keepends=True)
            had_incomplete_tail = bool(lines and not lines[-1].endswith(b"\n"))
            complete_lines = lines[:-1] if had_incomplete_tail else lines

            new_offset = offset
            records = []
            for idx, raw_line in enumerate(complete_lines):
                decoded = raw_line.decode("utf-8", errors="replace").strip()
                if not decoded:
                    new_offset += len(raw_line)
                    continue
                try:
                    rec = json.loads(decoded)
                    records.append(rec)
                    new_offset += len(raw_line)
                except json.JSONDecodeError:
                    if idx == len(complete_lines) - 1:
                        had_incomplete_tail = True
                        break
                    new_offset += len(raw_line)

            for rec in records:
                for ev in parser(rec):
                    signals_added += _process_event(st, cfg, ctx, ts_state, ev)

            if not had_incomplete_tail and ts_state.get("pending_win"):
                signals_added += _flush_pending_win(st, cfg, ctx, ts_state, followup="session_eof")

            turns_added += ctx["turns_added"]
            st.put_cursor(
                {
                    "path": path_str,
                    "host": host,
                    "project": ctx["project"],
                    "model": ctx["model"],
                    "inode": st_info.st_ino,
                    "file_size": st_info.st_size,
                    "byte_offset": new_offset,
                    "mtime": st_info.st_mtime,
                    "turn_count": ctx["turn_count"],
                    "tool_calls": ctx["tool_calls"],
                    "tool_errors": ctx["tool_errors"],
                    "skills": ctx["skills"],
                    "tail_state": _compact_tail_state(ts_state),
                    "first_ts": ctx["first_ts"],
                    "last_ts": ctx["last_ts"],
                    "updated_ts": time.time(),
                },
                commit=False,
            )
            st.commit()

    st.commit()
    notices = check_notices(cfg, st)
    if quiet and notices:
        print(notices[0])

    return {
        "files_seen": files_seen,
        "files_read": files_read,
        "files_skipped": files_skipped,
        "bytes_read": bytes_read,
        "signals_added": signals_added,
        "turns_added": turns_added,
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
        "notices": notices,
        "llm_tokens": 0,
    }


# ---- Health Summary & Status ----

def _compute_bucket_stats(cursors: list[dict], signals: list[dict]) -> dict:
    total_turns = sum(c.get("turn_count") or 0 for c in cursors)
    total_tool_calls = sum(c.get("tool_calls") or 0 for c in cursors)
    total_tool_errors = sum(c.get("tool_errors") or 0 for c in cursors)
    friction_sigs = [s for s in signals if s.get("polarity") == "FRICTION"]
    win_sigs = [s for s in signals if s.get("polarity") == "WIN"]
    friction_count = len(friction_sigs)
    win_count = len(win_sigs)
    weighted_friction = sum(s.get("severity") or 1 for s in friction_sigs)

    turns = max(1, total_turns)
    tc = max(1, total_tool_calls)
    friction_per_100 = round(100.0 * weighted_friction / turns, 2)
    raw_friction_per_100 = round(100.0 * friction_count / turns, 2)
    win_per_100 = round(100.0 * win_count / turns, 2)
    tool_error_rate = round(total_tool_errors / tc, 4)
    score = (
        80.0
        + min(20.0, win_per_100 * 1.5)
        - min(75.0, friction_per_100 * 3.0)
        - min(20.0, tool_error_rate * 40.0)
    )
    health_score = round(max(0.0, min(100.0, score)), 1)
    return {
        "sessions": len(cursors),
        "turns": total_turns,
        "tool_calls": total_tool_calls,
        "tool_errors": total_tool_errors,
        "friction_count": friction_count,
        "win_count": win_count,
        "weighted_friction": weighted_friction,
        "friction_per_100": friction_per_100,
        "raw_friction_per_100": raw_friction_per_100,
        "win_per_100": win_per_100,
        "tool_error_rate": tool_error_rate,
        "health_score": health_score,
    }


def health_summary(cfg: dict, st: Store, days: int = 7, since_ts: float | None = None) -> dict:
    """Compute overall, per-project, per-host, and skill ROI health metrics."""
    since = since_ts if since_ts is not None else (0.0 if days <= 0 else time.time() - days * 86400)
    cursors = st.cursors(since_ts=since)
    signals = st.signals(since_ts=since)

    overall = _compute_bucket_stats(cursors, signals)

    by_project = {}
    for proj in sorted({c.get("project") or "unknown" for c in cursors}):
        pc = [c for c in cursors if (c.get("project") or "unknown") == proj]
        ppaths = {c["path"] for c in pc}
        ps = [s for s in signals if s.get("session_path") in ppaths]
        by_project[proj] = _compute_bucket_stats(pc, ps)

    by_host = {}
    for host in sorted({c.get("host") or "unknown" for c in cursors}):
        hc = [c for c in cursors if (c.get("host") or "unknown") == host]
        hpaths = {c["path"] for c in hc}
        hs = [s for s in signals if s.get("session_path") in hpaths]
        by_host[host] = _compute_bucket_stats(hc, hs)

    all_skills = sorted({sk for c in cursors for sk in (c.get("skills") or [])})
    skill_roi = []
    for sk in all_skills:
        wc = [c for c in cursors if sk in (c.get("skills") or [])]
        woc = [c for c in cursors if sk not in (c.get("skills") or [])]
        wpaths = {c["path"] for c in wc}
        ws = [s for s in signals if s.get("session_path") in wpaths]
        wos = [s for s in signals if s.get("session_path") not in wpaths]
        s_with = _compute_bucket_stats(wc, ws)
        s_without = _compute_bucket_stats(woc, wos) if woc else None
        h_with = s_with["health_score"]
        h_without = s_without["health_score"] if s_without is not None else None
        skill_roi.append({
            "skill": sk,
            "sessions": len(wc),
            "turns": s_with["turns"],
            "friction_per_100": s_with["friction_per_100"],
            "health_with": h_with,
            "health_without": h_without,
            "delta": round(h_with - h_without, 1) if h_without is not None else None,
        })

    return {
        **overall,
        "days": days,
        "since_ts": since,
        "by_project": by_project,
        "by_host": by_host,
        "skill_roi": skill_roi,
    }


def status(cfg: dict, days: int = 7) -> dict:
    """Return full telemetry status including health summary, notices, clusters, and last audit."""
    st = Store(cfg)
    summary = health_summary(cfg, st, days=days)
    summary["notices"] = check_notices(cfg, st)
    summary["clusters"] = st.clusters()
    summary["last_audit"] = st.last_audit()
    return summary
