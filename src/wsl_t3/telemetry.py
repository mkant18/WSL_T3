"""Tier 1 Telemetry Logger: incremental JSONL parsing, secret redaction, 6-class signal classifier, health summary."""
import bisect
from datetime import datetime
import fnmatch
import glob
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sys
import time

from . import tokens
from .store import Store

# ---- Secret Redaction (runs BEFORE hashing and BEFORE persisting window_text) ----

_PK_BEGIN_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_PK_END_RE = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
# Header (and any PEM body lines that follow) without a matching END line, e.g. a truncated paste. Body lines are
# base64 (>=10 chars, optional indent, LF or CRLF) or RFC 1421 headers (Proc-Type / DEK-Info); prose after a bare
# header is never swallowed, and a header with no body is still redacted on its own.
_PRIVATE_KEY_HEADER_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[ \t]*\r?\n"
    r"(?:[ \t]*(?:(?:Proc-Type|DEK-Info):[^\n]*|[A-Za-z0-9+/=]{10,})[ \t]*\r?\n?"
    r"|[ \t]*\r?\n(?=[ \t]*[A-Za-z0-9+/=]{10,}))+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
_SECRET_PATTERNS = [
    re.compile(r"(?<![A-Za-z0-9])sk-(?:ant-|proj-|or-v1-)?[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"dp\.st\.[A-Za-z0-9_.-]{16,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
]
_AUTH_HEADER_RE = re.compile(r"(Authorization\s*:\s*(?:Bearer|Basic)\s+)[^\s\"']+")
_BEARER_RE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}")
_SECRET_KEY_WORDS = r"(?:api[_-]?key|secret|token|password|passwd|private[_-]?key|access[_-]?key)"
_VALUE = r"(\"(?:[^\"\\]|\\.)*\"|'[^']*'|[^\s\"']+)"
# KEY=value, "key": "value", key: value (env files, JSON, YAML); the key name must END in a secret word. Matching
# starts at the secret word itself: any name prefix is left untouched by the substitution anyway, and anchoring on
# the word keeps this linear and leaves no name-length bound for a secret to hide behind.
_ENV_ASSIGN_RE = re.compile(r"(" + _SECRET_KEY_WORDS + r"[\"']?\s*[:=]\s*)" + _VALUE, re.I)
# CLI flags: --token xyz, --password=xyz, --api-key xyz. The flag name must END in a secret word
# (before = or whitespace), so --max-tokens 3000 / --token-count 5 are not redacted. The secret word and its
# separator are found first; _flag_prefix_ok then walks back over the name (see there).
_FLAG_WORD_RE = re.compile(_SECRET_KEY_WORDS + r"(?:=|\s+)", re.I)
_FLAG_VALUE_RE = re.compile(r"\"[^\"]*\"|'[^']*'|[^\s\"']+")
# Backstop: no single redaction pass handles more than this many characters; the tail is dropped (never kept
# unredacted), cut at whitespace so a secret is not split.
_REDACT_MAX_CHARS = 2_000_000


def _redact_private_keys(text: str) -> str:
    """Replace BEGIN..END private-key blocks (first END after each BEGIN, any length) in O(n log n)."""
    if "-----END" not in text:
        return text
    ends = [(m.start(), m.end()) for m in _PK_END_RE.finditer(text)]
    if not ends:
        return text
    end_starts = [e[0] for e in ends]
    out: list[str] = []
    pos = 0
    for m in _PK_BEGIN_RE.finditer(text):
        if m.start() < pos:
            continue
        i = bisect.bisect_left(end_starts, m.end())
        if i == len(ends):
            break  # no END after this BEGIN, so none after any later BEGIN either
        out.append(text[pos:m.start()])
        out.append("[REDACTED_KEY]")
        pos = ends[i][1]
    out.append(text[pos:])
    return "".join(out)


def _flag_prefix_ok(text: str, i: int) -> bool:
    """True when the secret word at text[i] is the end of a `--name` flag: `--` directly before it, or `--` followed
    by name characters ending in `-` or `_`. Walks back over the contiguous [\\w-] run, once per flag."""
    j = i
    while j > 0 and (text[j - 1] == "-" or text[j - 1].isalnum() or text[j - 1] == "_"):
        j -= 1
    run = text[j:i]
    return bool(run) and run[-1] in "-_" and "--" in run


def _redact_flags(text: str) -> str:
    out: list[str] = []
    last = pos = 0
    while True:
        m = _FLAG_WORD_RE.search(text, pos)
        if not m:
            break
        if _flag_prefix_ok(text, m.start()):
            v = _FLAG_VALUE_RE.match(text, m.end())
            if v:
                out.append(text[last:m.end()])
                out.append("[REDACTED]")
                last = pos = v.end()
                continue
        pos = m.end()
    out.append(text[last:])
    return "".join(out)


def redact_secrets(text: str) -> str:
    """Redact API keys, tokens, private keys, auth headers, and .env secrets before hashing or storage."""
    if not text:
        return text
    if len(text) > _REDACT_MAX_CHARS:
        cut = text.rfind("\n", _REDACT_MAX_CHARS - 4096, _REDACT_MAX_CHARS)
        text = text[: cut if cut > 0 else _REDACT_MAX_CHARS] + "\n[TRUNCATED]"
    out = _redact_private_keys(text)
    out = _PRIVATE_KEY_HEADER_RE.sub("[REDACTED_KEY]", out)
    out = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _redact_flags(out)
    out = _ENV_ASSIGN_RE.sub(r"\1[REDACTED]", out)
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


# ---- Timestamp & Text Cleaning Helpers ----

_CLAUDE_CMD_NAME_RE = re.compile(r"<command-name>/([a-z0-9_-]+)</command-name>", re.I)

class _BlockRE:
    """Drop-in for `re.compile(open + r"[\\s\\S]*?" + close)` with `.sub`, in linear time. A lazy open..close regex is
    quadratic when many openers have no closer (each rescans to the end); once one opener finds no closer, no later
    opener can, so the scan stops."""

    def __init__(self, open_pat: str, close_pat: str, flags: int = 0):
        self._open = re.compile(open_pat, flags)
        self._close = re.compile(close_pat, flags)

    def sub(self, repl: str, text: str) -> str:
        out: list[str] = []
        pos = 0
        while True:
            m = self._open.search(text, pos)
            if not m:
                break
            c = self._close.search(text, m.end())
            if not c:
                break
            out.append(text[pos:m.start()])
            out.append(repl)
            pos = c.end()
        out.append(text[pos:])
        return "".join(out)


def _tag_block(name: str) -> _BlockRE:
    return _BlockRE(r"<" + re.escape(name) + r">", r"</" + re.escape(name) + r">")


_CLAUDE_WRAPPER_RES = [
    _tag_block("system-reminder"),
    _tag_block("t3_code_instructions"),
    _tag_block("ADDITIONAL_METADATA"),
    _tag_block("runtime_info"),
    _tag_block("command-name"),
    _tag_block("command-message"),
    _tag_block("command-args"),
    _tag_block("local-command-stdout"),
    _tag_block("task-notification"),
]
_CODEX_WRAPPER_RES = [
    _tag_block("environment_context"),
    _tag_block("t3_code_instructions"),
    _tag_block("user_instructions"),
    _tag_block("permissions instructions"),
    _tag_block("task-notification"),
    _BlockRE(r"^# AGENTS\.md instructions for[^\n]*\n", r"</INSTRUCTIONS>\s*", re.M),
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
_PASTED_CONTENT_RE = _BlockRE(r"<pasted_content\b[^>]{0,200}>", r"</pasted_content>", re.I)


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


def _to_str(v) -> str:
    """Coerce an untrusted JSON value to text (str as-is, block lists joined, else empty)."""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return _extract_block_text(v)
    return ""


_SHELL_NAMES = frozenset({"sh", "bash", "zsh", "dash", "fish", "ksh"})


def _cmd_str(v) -> str:
    """Normalize a shell command (str, argv list, or junk) to a string."""
    if isinstance(v, str):
        return v
    if isinstance(v, (list, tuple)):
        argv = [str(x) for x in v if isinstance(x, (str, int, float))]
        if len(argv) >= 3 and os.path.basename(argv[0]) in _SHELL_NAMES and re.fullmatch(r"-[a-z]*c[a-z]*", argv[1]):
            return argv[-1]
        return " ".join(argv)
    return ""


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
    if isinstance(rec.get("cwd"), str) and rec["cwd"]:
        events.append({"kind": "meta", "ts": ts, "cwd": rec["cwd"], "model": None})

    msg = rec.get("message")
    if not isinstance(msg, dict):
        msg = {}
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
                    cleaned, skills = _extract_claude_user(_to_str(block.get("text")))
                    if (cleaned or skills) and not _SYNTHETIC_USER_RE.match(cleaned):
                        events.append({"kind": "human", "ts": ts, "text": cleaned, "skills": skills})
    else:
        model = msg.get("model") if isinstance(msg.get("model"), str) else None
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
                        "id": _to_str(block.get("id")),
                        "name": _to_str(block.get("name")),
                        "input": block.get("input") if isinstance(block.get("input"), dict) else {},
                        "model": model,
                    })
                elif btype == "text":
                    txt = _to_str(block.get("text")).strip()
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
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
        model = payload.get("model") if isinstance(payload.get("model"), str) else None
        if cwd or model:
            return [{"kind": "meta", "ts": ts, "cwd": cwd, "model": model}]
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
            raw_name = _to_str(payload.get("name"))
            raw_args = payload.get("arguments") if "arguments" in payload else payload.get("input")
            args = _parse_codex_args(raw_args)
            if raw_name in ("shell_command", "exec_command", "shell"):
                name = "Bash"
                cmd = _cmd_str(args.get("cmd") or args.get("command") or args.get("raw"))
                inp = {**args, "command": cmd}
            elif raw_name in ("apply_patch", "patch"):
                name = "Edit"
                fp = _to_str(args.get("file_path") or args.get("path"))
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
                "id": _to_str(payload.get("call_id") or payload.get("id")),
                "name": name,
                "input": inp,
                "model": None,
            }]

        if ptype in ("custom_tool_call_output", "function_call_output"):
            out = payload.get("output", "")
            is_error = False
            if isinstance(out, str) and out.lstrip().startswith("{"):
                try:
                    parsed_out = json.loads(out)
                except json.JSONDecodeError:
                    parsed_out = None
                if isinstance(parsed_out, dict) and isinstance(parsed_out.get("metadata"), dict):
                    out = parsed_out
            if isinstance(out, dict):
                out_text = out.get("output") if isinstance(out.get("output"), str) else json.dumps(out, default=str)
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
                "tool_use_id": _to_str(payload.get("call_id") or payload.get("id")),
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


_HEAD_SCAN_BYTES = 16384


def load_telemetry_rules(cfg: dict) -> dict:
    """Load editable telemetry detector/threshold rules from harness/telemetry_rules.yaml (fail-open)."""
    p = (cfg.get("paths") or {}).get("telemetry_rules")
    if not p:
        return {"thresholds": {}, "detectors": {}}
    path = Path(p)
    if not path.is_file():
        return {"thresholds": {}, "detectors": {}}
    try:
        import yaml
        data = yaml.safe_load(path.read_text()) or {}
        if not isinstance(data, dict):
            return {"thresholds": {}, "detectors": {}}
        return {
            "thresholds": data.get("thresholds") if isinstance(data.get("thresholds"), dict) else {},
            "detectors": data.get("detectors") if isinstance(data.get("detectors"), dict) else {},
        }
    except Exception:
        return {"thresholds": {}, "detectors": {}}


def _provenance_markers(cfg: dict) -> tuple[bytes, ...]:
    markers = []
    so_marker = (cfg.get("skillopt") or {}).get("provenance_marker")
    if isinstance(so_marker, str) and so_marker.strip():
        markers.append(so_marker.strip())
    rules = load_telemetry_rules(cfg)
    for m in (rules.get("detectors") or {}).get("provenance_markers") or []:
        if isinstance(m, str) and m.strip() and m.strip() not in markers:
            markers.append(m.strip())
    if not markers:
        markers = ["[wsl-t3:opt:v1]", "[skillopt-sleep:"]
    return tuple(m.encode("utf-8") for m in markers)


def _has_provenance_marker(path: Path, markers: tuple[bytes, ...]) -> bool:
    """Fast head-scan check for optimizer/replay provenance markers (anti-reingestion)."""
    if not markers:
        return False
    try:
        with open(path, "rb") as f:
            head = f.read(_HEAD_SCAN_BYTES)
    except OSError:
        return False
    return any(m in head for m in markers)


def _first_cwd(path: Path) -> str | None:
    """First cwd recorded near the head of a session file (claude: top-level, codex: payload)."""
    try:
        with open(path, "rb") as f:
            head = f.read(_HEAD_SCAN_BYTES)
    except OSError:
        return None
    for raw in head.split(b"\n")[:-1] if len(head) >= _HEAD_SCAN_BYTES else head.split(b"\n"):
        if b"cwd" not in raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        payload = rec.get("payload")
        cwd = rec.get("cwd") or (payload.get("cwd") if isinstance(payload, dict) else None)
        if isinstance(cwd, str) and cwd:
            return cwd
    return None


def _project_from_cwd(cwd) -> str:
    """Directory name of a cwd; POSIX or Windows (C:\\..., \\\\wsl$\\...) style."""
    if not isinstance(cwd, str) or not cwd.strip():
        return ""
    c = cwd.strip()
    if re.match(r"^[A-Za-z]:[\\/]", c) or c.startswith("\\\\"):
        return PureWindowsPath(c).name
    return PurePosixPath(c).name


def _strip_home_prefix(folder: str) -> str:
    """Drop the mangled home-dir prefix from a Claude project folder like -home-micha-dev-wsl-t3."""
    home = re.sub(r"[^A-Za-z0-9]", "-", str(Path.home()))
    if folder == home:
        return "home"
    if folder.startswith(home + "-"):
        return folder[len(home) + 1:]
    return folder.lstrip("-")


def _guess_project(path: Path, base_dir: Path, host: str) -> str:
    """Project name: the session's first cwd when recorded, else the (home-stripped) folder name.

    Mangled folder names are lossy ('-' stands for '/', '.', '_' and real dashes), so they are
    never split on '-'.
    """
    cwd_name = _project_from_cwd(_first_cwd(path))
    if cwd_name:
        return cwd_name
    try:
        rel = path.relative_to(base_dir)
    except ValueError:
        rel = path
    if host == "claude" and len(rel.parts) >= 2:
        folder = rel.parts[0]
        return _strip_home_prefix(folder) if folder.startswith("-") else folder
    return path.parent.name or "unknown"


def _glob_excluded(path: Path, base_dir: Path, cfg: dict) -> bool:
    """Cheap path-shape exclusion (no file I/O): telemetry.exclude_globs against the path or its relative parts."""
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
    return False


def _project_excluded(path: Path, base_dir: Path, host: str, cfg: dict, project: str | None = None) -> bool:
    """manifest.project_exclude check. `project` (e.g. recorded on a sync cursor) avoids opening the file;
    None infers it by reading the session head (only for new/changed files)."""
    if not cfg.get("telemetry", {}).get("respect_project_exclude", True):
        return False
    proj_excl = cfg.get("manifest", {}).get("project_exclude", [])
    if not proj_excl:
        return False
    try:
        rel = path.relative_to(base_dir)
    except ValueError:
        rel = path
    if project is None:
        project = _guess_project(path, base_dir, host)
    for ex in proj_excl:
        variants = {ex, ex.replace("_", "-"), ex.replace("-", "_")}
        if project in variants or any(part in variants for part in rel.parts):
            return True
    return False


def _excluded(path: Path, base_dir: Path, host: str, cfg: dict) -> bool:
    return _glob_excluded(path, base_dir, cfg) or _project_excluded(path, base_dir, host, cfg)


# ---- Classifier Regexes & Helpers ----

# A slash-skill only counts at the very start of the message (or in a <command-name> tag, handled
# by _extract_claude_user); '/api', '/mnt/c/...' inside prose or paths are not skills.
_SLASH_SKILL_RE = re.compile(r"^\s*/([a-z0-9][a-z0-9-]{2,})(?![/\w.])")
_READ_SKILL_RE = re.compile(r"skills/([a-z0-9-]+)/SKILL\.md")
_GIT_PREFIX = r"^git\s+(?:(?:-C\s+\S+|-c\s+\S+|--no-pager|--git-dir=\S+|--work-tree=\S+)\s+)*"
_GIT_REVERT_RE = re.compile(
    _GIT_PREFIX + r"(?:reset\b.*\s--hard\b|checkout\b.*\s--(?:\s|$)|restore\b|revert\b"
    r"|stash(?:\s+(?:push|save)\b.*|\s+-\S.*)?$)"
)
_GIT_RESTORE_STAGED_RE = re.compile(r"\s(?:--staged|-S)\b")
_WIN_SHIP_CMD_RE = re.compile(_GIT_PREFIX + r"(?:commit|push)\b|^gh\s+pr\s+create\b")
_SHELL_WRAP_RE = re.compile(r"^(?:\S*/)?(?:ba|z|da|k)?sh\s+-[a-z]*c\s+(['\"])(.*)\1\s*$", re.S)
_CMD_SPLIT_RE = re.compile(r"&&|\|\||[;|\n]")
_ASSIGN_WORD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=\S*\s+")


def _cmd_segments(cmd: str) -> list[str]:
    """Split a shell line into simple commands, unwrapping 'bash -lc ...', env prefixes, sudo and cd."""
    cmd = (cmd or "").strip()
    m = _SHELL_WRAP_RE.match(cmd)
    if m:
        cmd = m.group(2)
    out = []
    masked = re.sub(r'"[^"]*"|\'[^\']*\'', '""', cmd)  # quoted text (commit messages, echo) is not a command
    for seg in _CMD_SPLIT_RE.split(masked):
        seg = seg.strip()
        while True:
            new = _ASSIGN_WORD_RE.sub("", seg, count=1)
            new = re.sub(r"^(?:sudo|command|time|nohup)\s+", "", new)
            if new == seg:
                break
            seg = new
        if seg and not re.match(r"^cd(?:\s|$)", seg):
            out.append(seg)
    return out


def _is_git_revert(cmd: str) -> bool:
    for seg in _cmd_segments(cmd):
        if _GIT_REVERT_RE.search(seg):
            if re.match(_GIT_PREFIX + r"restore\b", seg) and _GIT_RESTORE_STAGED_RE.search(seg):
                continue
            return True
    return False


def _is_ship_cmd(cmd: str) -> bool:
    return any(_WIN_SHIP_CMD_RE.search(seg) for seg in _cmd_segments(cmd))
_USER_INTERRUPT_RE = re.compile(
    r"(?i)(user doesn't want to proceed|request interrupted by user|rejected by user|user denied|interrupted by user)"
)
_BENIGN_PHRASE_RE = re.compile(
    r"(?i)\b(no problem|no worries|no need|don't worry|dont worry|not a problem|no rush|no thanks|"
    r"nothing wrong|no issues?|no errors?|no changes? needed|never mind,? looks good|all good)\b"
)
# Questions about wrongness ("what's wrong with the test?") are inquiries, not corrections.
_WRONG_INQUIRY_RE = re.compile(
    r"(?i)\b(?:what(?:'s|s| is| was| went| went)?|anything|something|nothing|how|why is it|is there) wrong\b|\bwrong with\b|\bwent wrong\b"
)
_USER_CORRECTION_RE = re.compile(
    r"(?i)(?:^|\b)(?:no[,!.:\s]+(?:that|don't|stop|revert|wrong|wait|not|undo)|"
    r"that(?:'s| is) wrong|\bwrong\b|"
    r"\bstop\b(?:\s+(?:doing|that|editing|pushing)|[!.]|$)|why did you|revert (?:that|this|it|the)|"
    r"undo (?:that|this|the)|don't (?:do that|touch|edit|commit|push|modify|run|use)|"
    r"do not (?:touch|commit|push|edit)|(?:still|that|it(?:'s| is)?|you)\s+broke(?:n)?\b|not what i asked|actually no\b|please don't)"
)
# --- user_correction precision guards: only a short, human, first-person reaction to the assistant counts ---
_PASTED_UNCLOSED_RE = re.compile(r"<pasted_content\b[^>]{0,200}>[\s\S]*\Z", re.I)
_CITATIONS_RE = re.compile(r"<assistant_citations>[\s\S]*?(?:</assistant_citations>|\Z)", re.I)
_QUOTE_REF_RE = re.compile(r"\[assistant-quote-\d+\]")
_HANDOFF_RE = re.compile(r"^\s*(?:provider )?context handoff\b", re.I)
# Self-doubt / statements about the user themself ("maybe I'm wrong", "I don't use X") are not corrections.
_SELF_REF_RE = re.compile(
    r"(?i)\b(?:maybe |perhaps )?(?:i|we)(?:'m| am| was| were)? (?:wrong|mistaken)\b|"
    r"\bmy (?:earlier |own |previous )?(?:wrong|mistake)\b|\b(?:i|we) (?:don't|do not)\b"
)
_CORRECTION_MAX_CHARS = 1000


def _correction_text(text: str) -> str:
    """Text eligible for user_correction matching, or '' when the message cannot be a reaction to the assistant:
    machine handoffs, pasted prompts/specs (long), and quoted assistant excerpts are stripped or skipped."""
    if not text or _HANDOFF_RE.match(text):
        return ""
    s = _PASTED_CONTENT_RE.sub(" ", text)
    s = _PASTED_UNCLOSED_RE.sub(" ", s)
    s = _CITATIONS_RE.sub(" ", s)
    s = _QUOTE_REF_RE.sub(" ", s).strip()
    if len(s) > _CORRECTION_MAX_CHARS:
        return ""
    return _SELF_REF_RE.sub(" ", s)


_USER_APPROVAL_RE = re.compile(
    r"(?i)\b(perfect|looks good|lgtm|great(?: job| work)?|ship it|awesome|nailed it|nice work|works great|exactly what i wanted)\b"
)
_HUMAN_SHIP_INTENT_RE = re.compile(r"(?i)\b(?:push|commit|ship it|open\b.{0,200}\bpr|create\b.{0,200}\bpr)\b")


_ERR_LINE_RE = re.compile(r"(?i)error|exception|fail|fatal|denied|not found|no such|cannot|can't|assert|invalid|refused|timed? ?out")
_ERR_SKIP_RE = re.compile(r"(?i)^(?:exit(?:ed)?(?: with)? (?:code|status)\s*:?\s*\d+|traceback \(most recent call last\):?|\W+)$")
_OPAQUE_RE = re.compile(r"[A-Za-z0-9+/=_-]{24,}")


def _err_sig(text: str) -> str:
    """Stable, secret-free signature: the first meaningful error line, redacted and normalized."""
    first = ""
    for line in redact_secrets(text or "").splitlines():
        s_ = line.strip()
        if not s_ or _ERR_SKIP_RE.match(s_):
            continue
        if _ERR_LINE_RE.search(s_):
            first = s_
            break
        first = first or s_
    norm = re.sub(r"[^a-z0-9]+", "_", _OPAQUE_RE.sub("x", first).lower()).strip("_")
    norm = re.sub(r"\d+", "n", norm)
    return norm[:40] or "error"


_CMD_MULTIPLEXERS = frozenset({
    "git", "npm", "pnpm", "yarn", "uv", "pip", "pip3", "cargo", "docker", "gh", "make", "kubectl", "go", "apt", "brew",
})


def _cmd_tag(cmd: str) -> str:
    """cmd:<binary> (plus a subcommand for known multiplexers); never includes arguments or env values."""
    segs = _cmd_segments(redact_secrets(cmd or ""))
    words = segs[0].split() if segs else []
    if not words:
        return ""
    binary = re.sub(r"[^a-z0-9_.+-]+", "", os.path.basename(words[0]).lower())
    if not binary:
        return ""
    parts = [binary]
    if binary in _CMD_MULTIPLEXERS and len(words) > 1 and re.fullmatch(r"[a-z][a-z-]{1,15}", words[1]):
        parts.append(words[1])
    return f"cmd:{'_'.join(parts)[:32]}"


_TAIL_STATE_MAX_BYTES = 800


def _compact_tail_state(ts_dict: dict) -> dict:
    """Keep persisted tail_state_json <= 800 bytes (shrinks progressively, then drops optional fields)."""
    s = dict(ts_dict)
    # (string cap, last_edited_files kept, file-name cap, ring/map entries, pending_win tags, tag cap)
    levels = [(180, 3, 60, 6, 4, 24), (100, 2, 40, 3, 3, 20), (50, 1, 30, 1, 2, 16), (20, 1, 20, 0, 1, 12), (0, 0, 0, 0, 0, 0)]
    pw0 = s.get("pending_win")

    def fits(d):
        return len(json.dumps(d).encode("utf-8")) <= _TAIL_STATE_MAX_BYTES

    for cap, nfiles, fcap, nmap, ntags, tcap in levels:
        for k in ("last_asst", "last_cmd", "last_outcome", "last_human"):
            s[k] = (ts_dict.get(k) or "")[:cap]
        s["last_tool"] = (ts_dict.get("last_tool") or "")[:min(cap, 40)]
        s["last_edited_files"] = [str(f)[-fcap:] for f in list(ts_dict.get("last_edited_files") or [])[-nfiles:]] if nfiles else []
        s["err_run"] = dict(ts_dict.get("err_run") or {}) if nmap else {}
        for k in ("edit_thrash", "tool_map"):
            s[k] = dict(list((ts_dict.get(k) or {}).items())[-nmap:]) if nmap else {}
        if isinstance(pw0, dict):
            s["pending_win"] = {
                "ts": pw0.get("ts"),
                "turn_idx": pw0.get("turn_idx", 0),
                "user_text": (pw0.get("user_text") or "")[:cap],
                "action_text": (pw0.get("action_text") or "")[:cap],
                "tags": [str(t)[:tcap] for t in list(pw0.get("tags") or [])[:ntags]],
            }
        s.pop("err_ring", None)
        if fits(s):
            return s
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
        if ev.get("cwd") and not ts_state.get("proj_cwd"):
            # Project is fixed once per session from the first cwd; later cd's must not flip it.
            name = _project_from_cwd(ev["cwd"])
            if name:
                ctx["project"] = name
                ts_state["proj_cwd"] = True
        if ev.get("model"):
            ctx["model"] = ev["model"]
        return 0

    if ev.get("model"):
        ctx["model"] = ev["model"]

    if kind == "assistant_text":
        ts_state["last_asst"] = redact_secrets((ev["text"] or "").strip())[:180]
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
        ts_state["last_human"] = redact_secrets(text)[:180]
        for sk in ev.get("skills", []):
            _add_skill(ctx, sk)
        m = _SLASH_SKILL_RE.match(text)
        if m:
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
        masked = _WRONG_INQUIRY_RE.sub(" ", _BENIGN_PHRASE_RE.sub(" ", _correction_text(text)))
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
                "user_text": redact_secrets(text)[:120],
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
        cmd = _cmd_str(inp.get("command") or inp.get("cmd"))
        fp = redact_secrets(_to_str(inp.get("file_path") or inp.get("path")))
        ts_state["last_tool"] = name
        if cmd:
            ts_state["last_cmd"] = redact_secrets(cmd)[:120]
        ts_state["last_asst"] = redact_secrets(f"{name}({cmd or fp})")[:180]

        if ev.get("id"):
            tmap = ts_state.setdefault("tool_map", {})
            tmap[ev["id"]] = {"tool": name, "cmd": redact_secrets(cmd)[:80], "file": fp[:80]}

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
            if _is_git_revert(cmd) and (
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
            elif ts_state.get("pending_win") and _is_ship_cmd(cmd):
                added += _flush_pending_win(st, cfg, ctx, ts_state, followup=f"Bash: {redact_secrets(cmd)[:100]}")
        return added

    if kind == "tool_result":
        tmap = ts_state.get("tool_map") or {}
        tinfo = tmap.get(ev.get("tool_use_id") or "", {})
        tool_name = tinfo.get("tool") or ts_state.get("last_tool") or "Tool"
        cmd = tinfo.get("cmd") or ts_state.get("last_cmd") or ""
        text = ev.get("text") if isinstance(ev.get("text"), str) else ""
        red_text = redact_secrets(text.strip())  # redact BEFORE any truncation so a cut never splits a secret
        ts_state["last_outcome"] = red_text[:120]

        # Interrupt/rejection notices lead the tool result; only look at its head so file contents
        # or command output that merely mention the phrase are not counted as user interrupts.
        if _USER_INTERRUPT_RE.search(text[:200]):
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
                outcome=red_text[:160],
                user_text=ts_state.get("last_human", ""),
                extra_tags=[f"tool:{tool_name}", _cmd_tag(cmd)],
            ):
                added += 1
            return added

        if not ev.get("is_error"):
            ts_state.pop("err_run", None)  # a success ends any run of consecutive failures
        else:
            ctx["tool_errors"] += 1
            sig = _err_sig(text)
            ctag = _cmd_tag(cmd)
            key = hashlib.sha1(f"{tool_name}|{ctag}|{sig}".encode("utf-8")).hexdigest()[:10]
            run = ts_state.get("err_run") or {}
            n = run.get("n", 0) + 1 if run.get("key") == key else 1
            ts_state["err_run"] = {"key": key, "n": n}
            if n == 3:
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
                    outcome=red_text[:160],
                    user_text=ts_state.get("last_human", ""),
                    extra_tags=[f"tool:{tool_name}", f"err:{sig}", ctag],
                ):
                    added += 1
                ts_state["err_run"] = {"key": key, "n": 0}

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
                        outcome=red_text[:160],
                        user_text=ts_state.get("last_human", ""),
                        extra_tags=[f"tool:{tool_name}", f"err:{sig}"],
                    ):
                        added += 1
                    thrash[fp] = {"edits": 0, "fails": 0}
        return added

    return 0


# ---- Notices & Sync ----

_READ_CHUNK_BYTES = 1 << 20
_MAX_LINE_BYTES = 32 << 20
_HEAD_HASH_BYTES = 4096
_SESSION_IDLE_SECONDS = 600  # pending approval is flushed as a WIN only once the session has been quiet this long
_QUIET_BUDGET_SECONDS = 3.5  # SessionEnd hook has a 5s timeout; leave headroom, resume next run
_QUIET_BUDGET_BYTES = 128 << 20


def check_notices(cfg: dict, st: Store, cheap: bool = False) -> list[str]:
    """Check degraded patches and whether a periodic/cluster-driven audit is due (fail-open).

    cheap=True (hook path) only reads stored patch verdicts; it never re-evaluates (no clustering/git).
    """
    notices = []
    try:
        if cheap:
            degraded = [r for r in st.patch_evals() if r.get("verdict") == "DEGRADED"]
        else:
            from . import audit
            degraded = audit.check_degraded_patches(cfg, st)
        for p in degraded:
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


def _head_hash(path_str: str, n: int) -> str | None:
    """sha256 of the first n bytes (the part of the file already consumed); None if unreadable."""
    try:
        with open(path_str, "rb") as f:
            return hashlib.sha256(f.read(n)).hexdigest()[:16]
    except OSError:
        return None


def _is_idle(cfg: dict, ctx: dict, mtime: float) -> bool:
    idle_s = cfg.get("telemetry", {}).get("session_idle_seconds", _SESSION_IDLE_SECONDS)
    ref = ctx.get("last_ts") or mtime  # last record time tracks activity; mtime if records lack timestamps
    return time.time() - ref >= idle_s


def _sync_file(st: Store, cfg: dict, parser, path_str: str, host: str, base_dir: Path, st_info, cur,
               deadline: float | None, byte_cap: int | None, counters: dict) -> bool:
    """Tail one file. Returns True when the budget ran out before the file was fully consumed."""
    p = Path(path_str)
    head = (cur or {}).get("tail_state", {}).get("head") if cur else None
    rotated = (
        cur is None
        or cur.get("inode") != st_info.st_ino
        or st_info.st_size < (cur.get("byte_offset") or 0)
        or (isinstance(head, list) and len(head) == 2 and head[0] and _head_hash(path_str, head[0]) != head[1])
    )
    if rotated:
        offset = 0
        ts_state = {}
        ctx = {
            "path": path_str, "host": host, "project": _guess_project(p, base_dir, host), "model": None,
            "turn_count": 0, "tool_calls": 0, "tool_errors": 0, "skills": [],
            "first_ts": None, "last_ts": None, "turns_added": 0,
        }
    else:
        offset = cur.get("byte_offset") or 0
        ts_state = dict(cur.get("tail_state") or {})
        ctx = {
            "path": path_str, "host": host,
            "project": cur.get("project") or _guess_project(p, base_dir, host),
            "model": cur.get("model"),
            "turn_count": cur.get("turn_count") or 0,
            "tool_calls": cur.get("tool_calls") or 0,
            "tool_errors": cur.get("tool_errors") or 0,
            "skills": list(cur.get("skills") or []),
            "first_ts": cur.get("first_ts"), "last_ts": cur.get("last_ts"), "turns_added": 0,
        }

    new_offset = offset
    truncated = False
    had_incomplete_tail = False
    skipping = False  # inside an over-long line being discarded
    buf = b""

    def over_budget() -> bool:
        return (deadline is not None and time.monotonic() >= deadline) or (
            byte_cap is not None and counters["bytes_read"] >= byte_cap
        )

    try:
        f = open(path_str, "rb")
    except OSError:
        return False
    with f:
        f.seek(offset)
        while not truncated:
            if over_budget():
                truncated = True
                break
            chunk = f.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            counters["bytes_read"] += len(chunk)
            if skipping:
                i = chunk.find(b"\n")
                if i < 0:
                    new_offset += len(chunk)
                    continue
                new_offset += i + 1
                chunk = chunk[i + 1:]
                skipping = False
            parts = (buf + chunk).split(b"\n")
            buf = parts.pop()  # no trailing newline yet: incomplete until a later run completes it
            for raw_line in parts:
                line_len = len(raw_line) + 1
                if over_budget():
                    truncated = True
                    break
                decoded = raw_line.decode("utf-8", errors="replace").strip()
                new_offset += line_len
                if not decoded:
                    continue
                try:
                    rec = json.loads(decoded)
                except ValueError:
                    counters["records_skipped"] += 1  # complete-but-invalid line: skip, never retry
                    continue
                try:
                    for ev in parser(rec):
                        counters["signals_added"] += _process_event(st, cfg, ctx, ts_state, ev)
                except Exception:
                    counters["records_skipped"] += 1
            if truncated:
                break
            if len(buf) > _MAX_LINE_BYTES:
                new_offset += len(buf)
                buf = b""
                skipping = True
                counters["records_skipped"] += 1
    if not truncated:
        had_incomplete_tail = bool(buf)

    if (
        not truncated and not had_incomplete_tail and ts_state.get("pending_win")
        and _is_idle(cfg, ctx, st_info.st_mtime)
    ):
        counters["signals_added"] += _flush_pending_win(st, cfg, ctx, ts_state, followup="session_eof")

    hlen = min(_HEAD_HASH_BYTES, new_offset)
    hh = _head_hash(path_str, hlen) if hlen else None
    if hh:
        ts_state["head"] = [hlen, hh]
    else:
        ts_state.pop("head", None)

    counters["files_read"] += 1
    counters["turns_added"] += ctx["turns_added"]
    st.put_cursor(
        {
            "path": path_str,
            "host": host,
            "project": ctx["project"],
            "model": ctx["model"],
            "inode": st_info.st_ino,
            # a budget-truncated run records the consumed size so the next run does not skip the file
            "file_size": new_offset if truncated else st_info.st_size,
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
    return truncated


def sync(cfg: dict, quiet: bool = False) -> dict:
    """Incrementally tail configured session JSONL sources, classify signals, update SQLite cursors.

    Bad records/files are skipped and counted (never stall the cursor). With quiet=True (SessionEnd
    hook) a time/bytes budget bounds the run; unfinished files resume on the next call.
    """
    t0 = time.monotonic()
    st = Store(cfg)
    tcfg = cfg.get("telemetry", {})
    budget_s = tcfg.get("sync_budget_seconds", _QUIET_BUDGET_SECONDS if quiet else None)
    budget_bytes = tcfg.get("sync_budget_bytes", _QUIET_BUDGET_BYTES if quiet else None)
    deadline = t0 + budget_s if budget_s else None
    counters = {"bytes_read": 0, "signals_added": 0, "turns_added": 0, "files_read": 0, "records_skipped": 0}
    files_seen = files_skipped = files_failed = 0
    out_of_budget = False
    prov_markers = _provenance_markers(cfg)

    for src in tcfg.get("sources", []):
        if out_of_budget:
            break
        host = src.get("host", "claude")
        parser = PARSERS.get(host)
        if not parser:
            from . import telemetry_opt
            parser = telemetry_opt.EXTRA_PARSERS.get(host)
        if not parser:
            continue
        pat = src.get("glob", "")
        base_dir = _source_base_dir(pat)
        paths = sorted(glob.glob(os.path.expanduser(pat), recursive=True))

        for path_str in paths:
            if (deadline is not None and time.monotonic() >= deadline) or (
                budget_bytes is not None and counters["bytes_read"] >= budget_bytes
            ):
                out_of_budget = True
                break
            try:
                p = Path(path_str)
                # fast-skip invariant: unchanged files must never be opened. Cheap glob exclusion first,
                # then os.stat + cursor; project exclusion reuses the project recorded on the cursor.
                # _first_cwd/_guess_project (the only file reads) run only for new or changed files.
                if not p.is_file() or _glob_excluded(p, base_dir, cfg):
                    continue
                st_info = os.stat(path_str)
                cur = st.cursor(path_str)
                if (
                    cur is not None
                    and cur.get("inode") == st_info.st_ino
                    and cur.get("file_size") == st_info.st_size
                    and cur.get("mtime") == st_info.st_mtime
                    and not (
                        (cur.get("tail_state") or {}).get("pending_win")
                        and _is_idle(cfg, {"last_ts": cur.get("last_ts")}, st_info.st_mtime)
                    )
                ):
                    if _project_excluded(p, base_dir, host, cfg, cur.get("project") or None):
                        continue
                    files_seen += 1
                    files_skipped += 1
                    continue
                if _excluded(p, base_dir, host, cfg):
                    continue
                if _has_provenance_marker(p, prov_markers):
                    files_skipped += 1
                    continue
                files_seen += 1
                if _sync_file(st, cfg, parser, path_str, host, base_dir, st_info, cur,
                              deadline, budget_bytes, counters):
                    out_of_budget = True
                    break
            except Exception:
                files_failed += 1
                try:
                    st.db.rollback()
                except Exception:
                    pass

    st.commit()
    notices = check_notices(cfg, st, cheap=True)
    if quiet and notices:
        print(notices[0], file=sys.stderr)  # stdout stays clean for JSON-emitting commands

    return {
        "files_seen": files_seen,
        "files_read": counters["files_read"],
        "files_skipped": files_skipped,
        "files_failed": files_failed,
        "records_skipped": counters["records_skipped"],
        "budget_exhausted": out_of_budget,
        "bytes_read": counters["bytes_read"],
        "signals_added": counters["signals_added"],
        "turns_added": counters["turns_added"],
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


def _prorate_cursors(cursors: list[dict], since: float) -> list[dict]:
    """Copies of cursors where sessions straddling `since` keep only their post-since share of counts
    (turn_count/tool_calls/tool_errors are cumulative), matching audit._turns_since."""
    out = []
    for c in cursors:
        first, last = c.get("first_ts"), c.get("last_ts")
        if since > 0 and first is not None and last is not None and first < since:
            span = last - first
            frac = max(0.0, last - since) / span if span > 0 else 0.0
            c = dict(c)
            for k in ("turn_count", "tool_calls", "tool_errors"):
                c[k] = round(int(c.get(k) or 0) * frac)
        out.append(c)
    return out


def health_summary(cfg: dict, st: Store, days: int = 7, since_ts: float | None = None) -> dict:
    """Compute overall, per-project, per-host, and skill ROI health metrics."""
    since = since_ts if since_ts is not None else (0.0 if days <= 0 else time.time() - days * 86400)
    cursors = _prorate_cursors(st.cursors(since_ts=since), since)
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
