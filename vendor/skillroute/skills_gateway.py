#!/usr/bin/env python3
"""skills_gateway.py — the MCP front end for the skill router (skill-router WP3).

One JSON-RPC 2.0 message per UTF-8 line, on stdin and stdout:

    {"jsonrpc":"2.0","id":1,"method":"initialize","params":{...}}
    {"jsonrpc":"2.0","id":2,"method":"tools/list"}
    {"jsonrpc":"2.0","id":3,"method":"tools/call",
     "params":{"name":"skill_route","arguments":{"task":"...","top_k":3}}}

Six tools, and no others:

    skill_route    {task, top_k?=3, load?=false}      gate -> rank -> load decision
    skill_load     {name, include_refs?=false}        SKILL.md body, frontmatter stripped
    skill_search   {query, limit?=5}                  BM25 over name+description, 0 requests
    skill_suggest  {task, floor?=0.30}                one suggestion, or null; never loads
    skill_catalog  {scope?="all"|"user"|"builtin", limit?=200}
    skill_doctor   {}                                 index age, count, unreachable, dupes

All routing, ranking, BM25 and file reading is done by skillroute.py, which is
imported, never copied. This gateway writes one file and no other: the router's
persistent routing cache (SQLite, ~/.agents/cache/skillroute-cache.sqlite3,
override SKILLROUTE_CACHE_PATH, disable with SKILLROUTE_CACHE_TTL=0). SQLite
writes it atomically under WAL with a busy timeout, so several hosts sharing it
are safe, and every cache failure is a cache miss rather than an error. Everything
else is read-only: the index (skill-index.json is never opened for writing, C9),
the SKILL.md the caller named, and no .pyc beside the tools.

Degradation is never silent (A13). This process sets SKILLROUTE_MAX_USD to 0.50
when the environment does not already set it — the CLI's 0.02 ceiling is a guard
for one-shot runs and would wear through after ~20 turns in a long-lived server.
Every answer carries "degraded", and a fallback answer carries "error" plus
"needs_skill": false and "skills": [] — BM25 scores are never a load decision
(A11). A fail-open answer is a normal result, not an exception.

Text that leaves this process capped at 2000 chars: the task handed to the
router (skillroute.py clips it again itself), and every diagnostic string
(error, reason, echo of a bad field). The one unbounded value is skill_load's
"body" — that is the payload the host asked for, read from local disk, never
sent anywhere.

Usage:
    python skills_gateway.py                # serve JSON-RPC on stdio
    python skills_gateway.py --index PATH   # use another index file

Environment (all optional):
    SKILLROUTE_MAX_USD=0.50     spend ceiling for this process; set by the
                                gateway only when the caller did not set it
    SKILLROUTE_OFFLINE=1        skip Jev entirely, answer from local BM25
    SKILLROUTE_TIMEOUT_MS=3000  per-stage Jev budget
    SKILLROUTE_CACHE_TTL=7200   seconds a persistent cache row stays valid; 0 disables it
    SKILLROUTE_CACHE_PATH=...   persistent cache file (tests point it at a temp file)
    SKILLROUTE_SCOPE=...        cache namespace; else CLAUDE_PROJECT_DIR / PI_PROJECT_DIR
    JEV_ENDPOINT / JEV_MODEL    transport override (tests point it at a stub)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Read-only by construction: importing skillroute.py must not drop a .pyc next to it
# when a host launches this server. Set before the engine import below.
sys.dont_write_bytecode = True

# A13 — set before skillroute is imported so the process never runs on the CLI's
# 0.02 default. An explicit value from the environment always wins.
if not (os.environ.get("SKILLROUTE_MAX_USD") or "").strip():
    os.environ["SKILLROUTE_MAX_USD"] = "0.50"

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

try:  # never let a broken engine turn the server into a crash loop
    import skillroute as engine  # noqa: E402  (path set up above, on purpose)
    ENGINE_ERROR: str | None = None
except Exception as _exc:  # noqa: BLE001
    engine = None  # type: ignore[assignment]
    ENGINE_ERROR = f"{type(_exc).__name__}: {_exc}"

SERVER_NAME = "skills-gateway"
SERVER_VERSION = "1.0.0"
PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")
DEFAULT_PROTOCOL = "2025-06-18"
MAX_TEXT = 2000
MAX_TASK_CHARS = 2000
DEFAULT_INDEX = Path.home() / ".agents" / "skill-index.json"
SUPPORTED_SCOPES = ("user", "builtin", "all")


# ── helpers ──────────────────────────────────────────────────────────────────

def clip(value: object, limit: int = MAX_TEXT) -> str:
    """Cap outbound diagnostic text. Never returns a non-string."""
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


class BadArgs(Exception):
    """A tool argument is malformed. Becomes -32602 with the field named."""

    def __init__(self, field: str, detail: str):
        super().__init__(f"{field}: {detail}")
        self.field = field
        self.detail = detail


class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _req_str(args: dict, field: str, *, required: bool = False, limit: int = MAX_TEXT,
             default: str | None = None) -> str | None:
    if field not in args or args[field] is None:
        if required:
            raise BadArgs(field, "is required and must be a string")
        return default
    value = args[field]
    if not isinstance(value, str):
        raise BadArgs(field, f"must be a string, got {type(value).__name__}")
    if required and not value.strip():
        raise BadArgs(field, "must not be empty")
    return value[:limit]


def _req_int(args: dict, field: str, default: int, lo: int, hi: int) -> int:
    if field not in args or args[field] is None:
        return default
    value = args[field]
    if isinstance(value, bool) or not isinstance(value, int):
        raise BadArgs(field, f"must be an integer, got {type(value).__name__}")
    if not lo <= value <= hi:
        raise BadArgs(field, f"must be between {lo} and {hi}, got {value}")
    return value


def _req_float(args: dict, field: str, default: float, lo: float, hi: float) -> float:
    if field not in args or args[field] is None:
        return default
    value = args[field]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BadArgs(field, f"must be a number, got {type(value).__name__}")
    number = float(value)
    if not lo <= number <= hi:
        raise BadArgs(field, f"must be between {lo} and {hi}, got {number}")
    return number


def _req_bool(args: dict, field: str, default: bool) -> bool:
    if field not in args or args[field] is None:
        return default
    value = args[field]
    if not isinstance(value, bool):
        raise BadArgs(field, f"must be a boolean, got {type(value).__name__}")
    return value


def _req_choice(args: dict, field: str, default: str, allowed: tuple[str, ...]) -> str:
    if field not in args or args[field] is None:
        return default
    value = args[field]
    if not isinstance(value, str):
        raise BadArgs(field, f"must be a string, got {type(value).__name__}")
    if value not in allowed:
        raise BadArgs(field, f"must be one of {', '.join(allowed)}; got {value!r}")
    return value


# ── index access (read-only, re-read when the file changes) ───────────────────

class IndexCache:
    def __init__(self, path: str | Path = DEFAULT_INDEX):
        self.path = Path(path)
        self._stamp: tuple[int, int] | None = None
        self._data: dict | None = None
        self._digest: str = ""

    def load(self) -> dict:
        stat = self.path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        if self._data is not None and self._stamp == stamp:
            return self._data
        raw = self.path.read_bytes()
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("skills"), list):
            raise RuntimeError(f"index has no 'skills' list: {self.path}")
        self._stamp, self._data = stamp, data
        self._digest = hashlib.sha256(raw).hexdigest()[:16]
        return data

    def rows(self) -> list[dict]:
        return self.load()["skills"]

    def snapshot(self) -> tuple[list[dict], str]:
        """Rows and their fingerprint from one load, so the pair cannot disagree.

        rows() and fingerprint() as two calls could pair rows re-read after an
        index rebuild with the previous stamp, tagging an L2 row with a
        fingerprint it was not derived from. One load, one consistent pair.
        """
        data = self.load()
        rows = data["skills"]
        stamp = self._stamp or (0, 0)
        material = f"{stamp[0]}:{stamp[1]}:{len(rows)}:{self._digest}"
        return rows, hashlib.sha256(material.encode("utf-8")).hexdigest()

    def fingerprint(self) -> str:
        """Cache-invalidation stamp: mtime, size, row count and a content hash.

        A skillindex.py / skillsync.py rewrite always moves one of them; the
        content hash also catches edits that preserve mtime and size (cp -p,
        tar -x, backup restore). A false positive costs exactly one re-route.
        Empty string when the index cannot be read, which the router treats as
        a mismatch rather than a hit.
        """
        try:
            return self.snapshot()[1]
        except (OSError, ValueError, RuntimeError):
            return ""


INDEX_CACHE = IndexCache()


def _find(rows: list[dict], name: str) -> dict | None:
    """Exact name first, then case-insensitive. Stable: ties keep catalog order."""
    for row in rows:
        if row.get("name") == name:
            return row
    wanted = name.strip().casefold()
    for row in rows:
        if str(row.get("name", "")).casefold() == wanted:
            return row
    return None


def _skill_summary(row_or_hit: dict) -> dict:
    return {
        "name": row_or_hit.get("name"),
        "prob": float(row_or_hit.get("prob") or 0.0),
        "path": row_or_hit.get("path"),
        "description": clip(row_or_hit.get("description") or ""),
    }


def _refs(path: str) -> list[str]:
    """Bundled files as absolute paths — paths only, never their contents."""
    folder = Path(path).parent
    return [str(folder / ref) for ref in engine.references(path)]


def _index_age(index: dict) -> tuple[str, int | None]:
    generated = index.get("generated")
    if not isinstance(generated, str) or not generated:
        return "unknown", None
    try:
        stamp = datetime.fromisoformat(generated.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        seconds = max(0, int((datetime.now(timezone.utc) - stamp).total_seconds()))
    except ValueError:
        return "unknown", None
    if seconds < 90:
        return f"{seconds}s", seconds
    if seconds < 5400:
        return f"{seconds // 60}m {seconds % 60}s", seconds
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m", seconds


# ── tool handlers ────────────────────────────────────────────────────────────

def tool_route(args: dict) -> dict:
    task = _req_str(args, "task", required=True, limit=MAX_TASK_CHARS)
    top_k = _req_int(args, "top_k", 3, 1, 20)
    want_load = _req_bool(args, "load", False)
    scope = _req_str(args, "scope", limit=200)
    rel_floor = _req_float(args, "rel_floor", engine.REL_FLOOR, 0.0, 1.0)

    started = time.time()
    rows, index_fp = INDEX_CACHE.snapshot()
    result = engine.route(task, rows, top_k=top_k,
                          index_fp=index_fp, scope=scope, rel_floor=rel_floor)
    latency = result.get("latency_ms")
    if not isinstance(latency, int):
        latency = int((time.time() - started) * 1000)

    skills = [_skill_summary(s) for s in (result.get("skills") or [])][:top_k]
    candidates = [clip(str(n), 200) for n in (result.get("fallback_candidates") or [])][:20]
    # A11: a degraded answer is never a load. The engine's stage-2-timeout path can
    # hand back a stage-1 shortlist; a prior is not a match, so at this boundary it
    # is reported as candidates only, never as needs_skill/skills.
    if result.get("degraded"):
        if not candidates:
            candidates = [clip(s["name"], 200) for s in skills]
        skills = []

    payload = {
        "needs_skill": bool(result.get("needs_skill")) and not result.get("degraded"),
        "skills": skills,
        "source": clip(result.get("source") or "local-bm25", 64),
        "latency_ms": latency,
        "cost_usd": round(float(result.get("cost_usd") or 0.0), 6),
        "requests": int(result.get("requests") or 0),
        # Always present: a silent degrade is a bug (A13).
        "degraded": bool(result.get("degraded")),
        "status": clip(result.get("status") or "ok", 32),
    }
    # "cached": true on a hit (A5), plus an additive hit/miss/bypass label.
    if result.get("cached"):
        payload["cached"] = True
    payload["cache"] = clip(result.get("cache") or "miss", 16)
    for key in ("error", "reason"):
        if result.get(key):
            payload[key] = clip(result[key])
    if result.get("fallback_candidates"):
        payload["fallback_candidates"] = [clip(n, 200) for n in
                                          result["fallback_candidates"]][:20]
    elif candidates:
        payload["fallback_candidates"] = candidates
    if result.get("best_prior") is not None:
        payload["best_prior"] = result["best_prior"]
    if result.get("top_match_name"):
        payload["top_match_name"] = clip(result["top_match_name"], 200)
    if result.get("needs_skill_prob") is not None:
        payload["needs_skill_prob"] = result["needs_skill_prob"]

    engine.feedback_log("route", project=engine.project_key(engine.cache_scope(scope)),
                        turn=task, skills=[s["name"] for s in payload["skills"]],
                        source=payload["source"], cache=payload["cache"],
                        degraded=payload["degraded"])
    if want_load and payload["skills"]:
        # body/refs stay the top skill's (back-compat); bodies carries every selected one.
        bodies = []
        for skill in payload["skills"]:
            try:
                bodies.append({"name": skill["name"], "body": engine.body_of(skill["path"]),
                               "refs": _refs(skill["path"])})
            except OSError as exc:
                payload["error"] = clip(f"could not read {skill.get('name')}: {exc}")
                payload["degraded"] = True
                break
        for b in bodies:
            engine.feedback_log("load", name=b["name"], via="route")
        if bodies and not payload.get("degraded"):
            payload["body"], payload["refs"] = bodies[0]["body"], bodies[0]["refs"]
            payload["bodies"] = bodies
    return payload


def tool_load(args: dict) -> dict:
    name = _req_str(args, "name", required=True, limit=200)
    include_refs = _req_bool(args, "include_refs", False)
    row = _find(INDEX_CACHE.rows(), name)
    if row is None:
        return {"name": name, "path": None, "body": "", "refs": [],
                "source": "local-bm25", "degraded": True,
                "error": clip(f"no indexed skill named {name!r}")}
    path = str(row.get("path") or "")
    try:
        body = engine.body_of(path)
    except OSError as exc:
        return {"name": row.get("name"), "path": path, "body": "", "refs": [],
                "source": "local-bm25", "degraded": True,
                "error": clip(f"could not read {path}: {exc}")}
    engine.feedback_log("load", name=row.get("name"), via="skill_load")
    refs: list[str] = []
    if include_refs:
        try:
            refs = _refs(path)
        except OSError as exc:
            return {"name": row.get("name"), "path": path, "body": body, "refs": [],
                    "source": "index", "degraded": True,
                    "error": clip(f"could not list references: {exc}")}
    return {"name": row.get("name"), "path": path, "body": body, "refs": refs}


def tool_search(args: dict) -> dict:
    query = _req_str(args, "query", required=True, limit=MAX_TASK_CHARS)
    limit = _req_int(args, "limit", 5, 1, 100)
    hits = engine.bm25(query, INDEX_CACHE.rows(), limit)
    return {"skills": [{"name": h.get("name"), "prob": h.get("prob"), "path": h.get("path")}
                       for h in hits],
            "source": "local-bm25", "requests": 0, "cost_usd": 0.0}


def tool_suggest(args: dict) -> dict:
    task = _req_str(args, "task", required=True, limit=MAX_TASK_CHARS)
    floor = _req_float(args, "floor", engine.SUGGEST_FLOOR, 0.0, 1.0)
    rows, index_fp = INDEX_CACHE.snapshot()
    # index_fp/scope reach route() through suggest(), so a suggestion's L2 row is
    # invalidated by an index rebuild exactly like a load decision's row.
    offer = engine.suggest(task, rows, floor=floor, index_fp=index_fp)
    return {"suggestion": offer.get("suggestion"),
            "prob": round(float(offer.get("prob") or 0.0), 4),
            "loads_skill": False}


def tool_catalog(args: dict) -> dict:
    scope = _req_choice(args, "scope", "all", SUPPORTED_SCOPES)
    limit = _req_int(args, "limit", 200, 1, 1000)
    rows = INDEX_CACHE.rows()
    selected = [r for r in rows if scope == "all" or r.get("scope") == scope]
    selected.sort(key=lambda r: str(r.get("name") or ""))
    return {"count": len(selected), "scope": scope,
            "skills": [{"name": r.get("name"),
                        "origin": r.get("origin"),
                        "description": clip(r.get("description") or "", 160)}
                       for r in selected[:limit]]}


def tool_doctor(args: dict) -> dict:  # noqa: ARG001 - schema takes no arguments
    index = INDEX_CACHE.load()
    rows = index.get("skills") or []
    report = index.get("report") or {}
    unreadable = report.get("unreadable") or []
    known = report.get("known_excluded") or []
    dupes = report.get("divergent_dupes") or []
    invalid = report.get("invalid") or []

    known_rows = []
    for record in known:
        path = str(record.get("path") or "")
        name = Path(path).parent.name if path else ""
        row = _find(rows, name) if name else None
        known_rows.append({
            "name": name,
            "path": path,
            "reason": clip(record.get("reason") or ""),
            # A3: all 7 stay unreadable at the codex path, and their names still
            # resolve from the readable .claude/.pi copies.
            "resolves_to": row.get("path") if row else None,
            "resolvable": row is not None,
        })

    age_text, age_seconds = _index_age(index)
    return {
        "index_age": age_text,
        "index_age_seconds": age_seconds,
        "generated_at": index.get("generated"),
        "index_path": str(INDEX_CACHE.path),
        "count": len(rows),
        "unreadable": [clip(str(u.get("path") or "")) for u in unreadable],
        "dupes": {"count": len(dupes),
                  "names": sorted(clip(str(d.get("name") or ""), 200) for d in dupes)},
        "problems": {
            "fatal": sum(1 for u in unreadable if not u.get("known")),
            "warnings": len(invalid),
            "known_excluded": len(known),
            "items": [{"kind": clip(str(i.get("kind") or ""), 64),
                       "path": clip(str(i.get("path") or "")),
                       "detail": clip(str(i.get("detail") or ""), 200)}
                      for i in invalid],
        },
        "known_excluded": known_rows,
        "known_excluded_resolvable": bool(known_rows) and all(k["resolvable"] for k in known_rows),
        **_cache_report(),
        "profiles": engine.profile_check(rows),
        "adaptive": engine.adaptive_stats(),
        "budget": engine.budget_report(),
        "feedback": engine.feedback_report(),
    }


def _cache_report() -> dict:
    """Read-only cache stats for skill_doctor. A missing or locked DB reports
    zeros, never an error (C4 calls the doctor right after a parse error)."""
    try:
        stats = engine.cache_stats()
    except Exception:  # noqa: BLE001 - reporting must never fail the report
        stats = {}
    try:
        rows = int(stats.get("rows") or 0)
    except (TypeError, ValueError):
        rows = 0
    try:
        ttl = float(stats.get("ttl") or 0.0)
    except (TypeError, ValueError):
        ttl = 0.0
    return {
        "cache_path": clip(str(stats.get("path") or ""), 400),
        "cache_rows": rows,
        "cache_ttl": ttl,
        "cache_hits": int(stats.get("hits") or 0),
        "cache_misses": int(stats.get("misses") or 0),
    }


TOOL_SPECS: list[dict] = [
    {
        "name": "skill_route",
        "description": ("Decide which installed skill, if any, this turn needs. Jev ranks the "
                        "catalog, a local prior gate stops turns that need nothing, and only "
                        "finalists at or above 0.50 AND within rel_floor (default 0.70) of the best "
                        "match are returned, up to top_k, so a turn can select several skills but "
                        "weak runners-up are dropped. Returns "
                        "needs_skill/skills/source/degraded; on any failure needs_skill is false "
                        "and skills is empty."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "The turn or task in the user's own words (clipped to 2000 chars)."},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 20, "default": 3,
                          "description": "Maximum number of skills to select (helpful ones only, not always top_k)."},
                "rel_floor": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.7,
                              "description": "A secondary skill must score at least this fraction of the best match. 0 = all above 0.50."},
                "load": {"type": "boolean", "default": False,
                         "description": "Also return every selected skill's body and bundled-file paths (bodies[]; body/refs = top skill)."},
                "scope": {"type": "string",
                          "description": "Cache namespace, e.g. the project path or session id. "
                                         "Defaults to SKILLROUTE_SCOPE / CLAUDE_PROJECT_DIR / "
                                         "PI_PROJECT_DIR, then 'global'."}, 
            },
            "required": ["task"],
            "additionalProperties": False,
        },
        "handler": tool_route,
    },
    {
        "name": "skill_load",
        "description": ("Return one skill's SKILL.md body with the YAML frontmatter stripped. "
                        "Bundled files are listed as paths only (include_refs=true), never read."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Indexed skill name, e.g. context-checkpoint."},
                "include_refs": {"type": "boolean", "default": False,
                                 "description": "List bundled files as absolute paths."},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "handler": tool_load,
    },
    {
        "name": "skill_search",
        "description": ("Keyword (BM25) search over skill names and descriptions. No model calls, "
                        "0 requests, always available — including when routing is degraded."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free-text keywords."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 5},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "handler": tool_search,
    },
    {
        "name": "skill_suggest",
        "description": ("Suggest at most one skill and its probability without loading anything. "
                        "Uses the 0.30 suggestion floor rather than the 0.50 load floor; a turn "
                        "that needs no skill returns suggestion=null."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "The turn, in the user's own words."},
                "floor": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.30},
            },
            "required": ["task"],
            "additionalProperties": False,
        },
        "handler": tool_suggest,
    },
    {
        "name": "skill_catalog",
        "description": ("List indexed skills with their origin and a short description. "
                        "count is the number of skills in scope; skills is capped by limit."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["user", "builtin", "all"], "default": "all"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 200},
            },
            "additionalProperties": False,
        },
        "handler": tool_catalog,
    },
    {
        "name": "skill_doctor",
        "description": ("Report index health: age, count, unreadable paths, divergent duplicates, "
                        "warnings, the permanent ACL exclusions with the readable copy each name "
                        "still resolves to, and read-only routing-cache stats (path, rows, TTL, "
                        "this process's hits/misses). Read-only: it reports, it cannot clear."),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": tool_doctor,
    },
]

TOOL_BY_NAME = {spec["name"]: spec for spec in TOOL_SPECS}


# ── JSON-RPC surface ─────────────────────────────────────────────────────────

def _failure(tool: str, message: str) -> dict:
    """Every failure is a normal result with source local-bm25 plus an error string."""
    payload: dict = {"source": "local-bm25", "error": clip(message), "degraded": True}
    if tool == "skill_route":
        # Same additive shape as a success payload: a caller reading cache/cached
        # gets a value on every answer, not just the happy path.
        payload.update({"needs_skill": False, "skills": [], "latency_ms": 0,
                        "cost_usd": 0.0, "requests": 0, "status": "fail_open",
                        "cached": False, "cache": "bypass"})
    elif tool == "skill_load":
        payload.update({"name": None, "path": None, "body": "", "refs": []})
    elif tool == "skill_search":
        payload["skills"] = []
    elif tool == "skill_suggest":
        payload.update({"suggestion": None, "prob": 0.0})
    elif tool == "skill_catalog":
        payload.update({"count": 0, "skills": []})
    return payload


def call_tool(params: dict) -> dict:
    if not isinstance(params, dict):
        raise RpcError(-32602, "invalid params: field 'params' must be an object")
    name = params.get("name")
    if not isinstance(name, str) or not name.strip():
        raise RpcError(-32602, "invalid params: field 'name' must be a non-empty string")
    spec = TOOL_BY_NAME.get(name)
    if spec is None:
        raise RpcError(-32601, f"unknown tool: {clip(name, 80)}")
    raw_args = params.get("arguments")
    if raw_args is None:
        args: dict = {}
    elif isinstance(raw_args, dict):
        args = raw_args
    else:
        raise RpcError(-32602, "invalid params: field 'arguments' must be an object")

    try:
        if engine is None:
            raise RuntimeError(f"skillroute.py could not be imported: {ENGINE_ERROR}")
        payload = spec["handler"](args)
    except BadArgs as exc:
        raise RpcError(-32602, f"invalid arguments: field '{exc.field}' {exc.detail}") from None
    except RpcError:
        raise
    except Exception as exc:  # noqa: BLE001 - the contract is "never raise"
        payload = _failure(name, f"{type(exc).__name__}: {exc}")

    text = json.dumps(payload, ensure_ascii=False)
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": payload,
        "isError": bool(payload.get("error")),
    }


def _initialize(params: dict) -> dict:
    requested = params.get("protocolVersion") if isinstance(params, dict) else None
    version = requested if requested in PROTOCOLS else DEFAULT_PROTOCOL
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        "instructions": ("Route a turn to the installed skill catalog, or none. Call skill_route "
                         "before guessing a skill name; check 'degraded' before trusting a "
                         "fallback answer; skill_load reads the chosen SKILL.md."),
    }


def handle(msg: object) -> dict | None:
    """One message in, at most one response out. Notifications never answer."""
    if not isinstance(msg, dict):
        return _error_response(None, -32600, "invalid request: expected a JSON object")
    method = msg.get("method")
    has_id = "id" in msg
    msg_id = msg.get("id")
    if not isinstance(method, str) or not method:
        return _error_response(msg_id, -32600, "invalid request: missing string 'method'")

    if isinstance(method, str) and method.startswith("notifications/"):
        return None

    params = msg.get("params")
    params = params if isinstance(params, dict) else {}

    try:
        if method == "initialize":
            result: dict = _initialize(params)
        elif method == "tools/list":
            result = {"tools": [{"name": s["name"], "description": s["description"],
                                 "inputSchema": s["inputSchema"]} for s in TOOL_SPECS]}
        elif method == "tools/call":
            result = call_tool(params)
        elif method == "ping":
            result = {}
        else:
            return None if not has_id else _error_response(
                msg_id, -32601, f"method not found: {clip(method, 80)}")
    except RpcError as exc:
        return None if not has_id else _error_response(msg_id, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001
        return None if not has_id else _error_response(
            msg_id, -32603, f"internal error: {clip(f'{type(exc).__name__}: {exc}', 500)}")

    if not has_id:
        return None
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error_response(msg_id: object, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": clip(message, 500)}}


def _write(payload: dict) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.buffer.write(line.encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def serve() -> int:
    for raw in sys.stdin.buffer:
        if not raw.strip():
            continue
        try:
            message = json.loads(raw.decode("utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            _write(_error_response(None, -32700, f"parse error: {clip(exc, 200)}"))
            continue
        try:
            response = handle(message)
        except Exception as exc:  # noqa: BLE001 - last line of defence
            msg_id = message.get("id") if isinstance(message, dict) else None
            response = _error_response(msg_id, -32603,
                                       f"internal error: {clip(f'{type(exc).__name__}: {exc}', 500)}")
        if response is not None:
            try:
                _write(response)
            except (BrokenPipeError, KeyboardInterrupt):
                return 0
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="skills_gateway.py",
        description="MCP (JSON-RPC 2.0 over stdio) server for the skill router: 6 tools, "
                    "no writes, no network except the router's own decision calls.",
        epilog=("Environment:\n"
                "  SKILLROUTE_MAX_USD=0.50     spend ceiling for this process. The gateway sets\n"
                "                              0.50 only when the caller did not set a value; the\n"
                "                              CLI default of 0.02 is too low for a long-lived\n"
                "                              server (A13). Every degraded answer says so.\n"
                "  SKILLROUTE_OFFLINE=1        skip Jev entirely, answer from local BM25\n"
                "  SKILLROUTE_TIMEOUT_MS=3000  per-stage Jev budget\n"
                "  SKILLROUTE_CACHE_TTL=7200   seconds a persistent cache row stays valid; 0\n"
                "                              disables the persistent cache only\n"
                "  SKILLROUTE_CACHE_PATH=...   persistent cache file (default\n"
                "                              ~/.agents/cache/skillroute-cache.sqlite3)\n"
                "  SKILLROUTE_SCOPE=...        cache namespace; else CLAUDE_PROJECT_DIR /\n"
                "                              PI_PROJECT_DIR, then 'global'\n"
                "  JEV_ENDPOINT / JEV_MODEL    transport override (tests point it at a stub)\n"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--index", default=str(DEFAULT_INDEX), help="index JSON to read (default: %(default)s)")
    ap.add_argument("--version", action="version", version=f"{SERVER_NAME} {SERVER_VERSION}")
    ap.add_argument("--stdio", action="store_true",
                    help="accepted for host configs that pass it; stdio is the only transport")
    args = ap.parse_args(argv)

    global INDEX_CACHE
    INDEX_CACHE = IndexCache(args.index)
    if not INDEX_CACHE.path.exists():
        print(f"[{SERVER_NAME}] warning: index not found: {INDEX_CACHE.path}", file=sys.stderr)
    if ENGINE_ERROR:
        print(f"[{SERVER_NAME}] warning: engine import failed: {ENGINE_ERROR}", file=sys.stderr)
    return serve()


if __name__ == "__main__":
    sys.exit(main())
