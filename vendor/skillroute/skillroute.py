#!/usr/bin/env python3
"""Jev skill router: pick the skill(s) a turn needs, or none, and load only those.

Two round trips against Jev, no descriptions advertised in the system prompt.

  stage 1  every skill competes in a `choice` question, 120 per request, batches in
           parallel, with a `none` option. Probabilities rank the whole catalog.
  stage 2  the top finalists are each judged on their own (`noul`), plus one
           `noul` for "is any skill needed at all". Most turns load nothing.

Selection is multi-skill but conservative: a skill is returned only if it clears the
0.50 match floor AND scores at least REL_FLOOR (0.70) of the best match, capped at
top_k (default 3). A turn with one clear winner still loads one skill; a turn that
genuinely spans two procedures (e.g. a plan + a review) loads both. `--rel-floor 0`
restores the old "everything above 0.50" behaviour.

Fails open to local keyword ranking when Jev is unreachable, so routing never
blocks a turn.

Guardrails and switches (environment):
  SKILLROUTE_OFFLINE=1        skip Jev entirely: BM25 only, source "local-bm25", no network
                              (`--offline` is the same switch on the command line)
  SKILLROUTE_MAX_USD=0.02     once this much upstream spend lands in one process, later
                              turns stop calling Jev and return "degraded": true
  SKILLROUTE_TIMEOUT_MS=3000  Jev budget per stage; on a stage-2 timeout the stage-1
                              shortlist comes back with "degraded": true instead of nothing
  SKILLROUTE_DEBUG=1          print stage-1/stage-2 probabilities to stderr
  SKILLROUTE_LOG_PATH=...     suggestion log target for --suggest (default ~/.agents/suggestion-log.jsonl)
  SKILLROUTE_SESSION=...      session id stamped into the suggestion log (checked first, then
                              CLAUDE_SESSION_ID, then PI_SESSION_ID, then "cli")
  SKILLROUTE_CACHE_TTL=7200   seconds a persistent cache row stays valid; 0 disables the
                              persistent cache only (the in-process cache stays on)
  SKILLROUTE_CACHE_PATH=...   persistent cache file (default ~/.agents/cache/skillroute-cache.sqlite3)
  SKILLROUTE_SCOPE=...        cache namespace; falls back to CLAUDE_PROJECT_DIR, then
                              PI_PROJECT_DIR, then "global"

A fail-open answer (Jev unreachable, timed out, or over the spend ceiling) is never a
load: "needs_skill": false, "skills": [], "degraded": true, with the keyword hits kept
in "fallback_candidates" for diagnosis. BM25 scores are not Jev probabilities and are
never gated at the 0.50 match floor.

`--eval` tags every row it did not decide through Jev ([gate] for the local gate,
[fail-open]/[degraded] for a fallback, [bm25] for a deliberate --local run) and marks
the whole gate INVALID (exit 3) if any row fell back, rather than scoring those rows.

Results are cached twice. In process memory (L1): sha256(task[:2000]) -> result,
600 s TTL, 500 entries. On disk (L2): a SQLite file
(~/.agents/cache/skillroute-cache.sqlite3, override SKILLROUTE_CACHE_PATH) of
settled answers good for SKILLROUTE_CACHE_TTL seconds (default 7200). L1 is read
first and an L2 hit is promoted into it, so L2 is purely additive:
SKILLROUTE_CACHE_TTL=0 turns it off and leaves L1 byte-for-byte as before.
`--no-cache` bypasses both; `--eval` always bypasses them so eval rows never serve
each other an answer. Only settled, non-degraded, online answers are persisted —
never a fail-open, never a degraded answer, never a local-BM25 verdict. The L2
file is the only thing this tool writes besides the suggestion log, SQLite writes
it atomically (WAL, busy_timeout) so concurrent hosts are safe, and every cache
failure (locked, read-only, corrupt) is a miss rather than an error.

Every CLI `--suggest` appends one JSONL line to the suggestion log
(~/.agents/suggestion-log.jsonl, override SKILLROUTE_LOG_PATH): ts, session,
task_hash (sha256 of task[:2000] — task text is never stored), suggested name or
null, prob, accepted=null. `--eval` never logs, and programmatic `suggest()`
calls do not log unless they pass `log=True` (the MCP gateway keeps its
zero-disk-writes contract). Logging is fail-safe: it never breaks routing.

Usage:
  python skillroute.py "fix blurry pixel art in my Unity game"
  python skillroute.py --load "audit my web app for dead buttons"
  python skillroute.py --json --top 3 "..."
  python skillroute.py --suggest "..."          # suggest only, never loads
  python skillroute.py --suggest-stats          # stats from the suggestion log
  python skillroute.py --local "..."            # keyword fallback only, no API call
  python skillroute.py --offline "..."          # same as SKILLROUTE_OFFLINE=1
  python skillroute.py --eval evals/routing.jsonl [--suggest]
  python skillroute.py --clear-cache            # drop the persistent cache rows and exit
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import functools
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path.home()
INDEX = HOME / ".agents" / "skill-index.json"
AUTH = HOME / ".pi" / "agent" / "auth.json"

ENDPOINT = os.environ.get("JEV_ENDPOINT", "https://openrouter.ai/api/alpha/decisions")
MODEL = os.environ.get("JEV_MODEL", "~typesafe/jev-latest")
# Other transports that serve the same typed-question API:
#   TypeSafe direct  JEV_ENDPOINT=https://api.typesafe.ai/v1/systemone  JEV_MODEL=jev-latest
#   OpenCode Zen     JEV_ENDPOINT=https://opencode.ai/zen/v1/systemone  JEV_MODEL=jev-1.13-free
BATCH = 120
WORKERS = 8
# Stage 2 judges this many stage-1 leaders. Stage 1 is a per-batch softmax whose scores depend on
# which skills share a batch, so its top 5 miss the right answer often; measured on 12 real turns
# (F1 vs a wide consensus): 5 finalists 0.65, 8 -> 0.75, 12 -> 0.75. Stage 2 is ~5% of spend, so
# 8 costs about +$0.00004 per call.
FINALISTS = 8              # the hot-set cascade's global top-N (one batch, so scores are comparable)
SHORTLIST_FLOOR = 0.02
# Stage-1 scores are per-batch softmaxes, so they are only comparable inside a batch. Finalists
# are therefore the top PER_BATCH_TOP of every batch (not a global top-N), and the "does any
# skill apply" gate is two-sided: the best prior clears PRIOR_FLOOR, or some batch's
# 1 - P(none) clears GATE_FLOOR. Replay on 20 real turns: best prior alone rejects a turn whose
# single layout peaked at 0.39 (the other layout 0.69), 1 - P(none) alone lets "no skill" turns
# through (0.54-0.80 vs >= 0.81 for real ones); together: 0 false accepts, 0 false rejects, in
# both layouts and the ensemble. Batches are equal-sized (a short last batch inflates its
# priors). Stage 2 judges the union, capped at FINALISTS_MAX.
PER_BATCH_TOP = 3
FINALISTS_MAX = 20
GATE_FLOOR = 0.85
PRIOR_FLOOR = 0.40
# Optional second stage-1 pass with the skills dealt into different batches (run in parallel).
# It doubles stage-1 spend and, replayed on 20 real turns, did NOT beat a single per-batch pass
# against a leave-one-out consensus (F1 0.75 vs 0.79-0.81), so it is OFF by default
# (SKILLROUTE_ENSEMBLE=1 enables it). When on, it runs only while today's Jev spend is under
# this share of the pacing allowance.
ENSEMBLE = False
ENSEMBLE_MAX_PACE = 0.7
NEED_THRESHOLD = 0.5
MATCH_THRESHOLD = 0.5
# Multi-select: besides clearing MATCH_THRESHOLD, a secondary skill must score at least
# this fraction of the best match. Keeps weak runners-up out of the context window.
REL_FLOOR = 0.70
# A suggestion is ignorable, a wrong load is not: suggest at 0.30, load at 0.50.
SUGGEST_FLOOR = 0.30
DESC_CHARS = 200
TIMEOUT = 20.0
MAX_TASK_CHARS = 2000
DEFAULT_MAX_USD = 0.02
# Measured stage 1: 260-390 ms with a multi-second tail under a sequential batch, and
# stage 2 another 180-260 ms. 3000 ms leaves room for the tail, so ordinary latency
# never turns into a fail-open answer. Set SKILLROUTE_TIMEOUT_MS explicitly (e.g. 800)
# when you actually want the fast-degrade budget.
DEFAULT_TIMEOUT_MS = 3000
# Stage 2 never gets a budget below this, even if stage 1 spent most of it.
MIN_STAGE2_SECONDS = 0.4
# Result cache. L1 is in process memory only; L2 is the SQLite file below.
CACHE_TTL = 600.0
CACHE_MAX = 500
# L2 lifetime. Long enough to cover a working session, short enough that a stale
# verdict cannot outlive the work it was derived for.
DEFAULT_L2_TTL = 7200.0
L2_MAX_ROWS = 2000
# The frozen baseline rows sit at the head of routing-eval.jsonl and are reported
# separately from the extended fixture.
ORIGINAL_ROWS = 22

PICK_INSTRUCTION = "Which skill is the specialised procedure this turn calls for?"
NEED_INSTRUCTION = "Does this turn call for one of the installed specialised skills, rather than ordinary work?"
MATCH_INSTRUCTION = "Is this skill the specialised procedure this turn should follow?"

_LOCK = threading.Lock()
_REQUESTS = {"n": 0}
_COST = {"usd": 0.0}          # cumulative upstream spend for this process
_CACHE: dict[str, tuple[float, tuple, dict]] = {}
_CACHE_LOCK = threading.Lock()
_STATS = {"hits": 0, "misses": 0}   # process-level, reported by skill_doctor
_STATS_LOCK = threading.Lock()


class JevTimeout(RuntimeError):
    """The transport gave up inside the SKILLROUTE_TIMEOUT_MS budget."""


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _offline() -> bool:
    return os.environ.get("SKILLROUTE_OFFLINE", "").strip().lower() in {"1", "true", "yes", "on"}


# ── transport ────────────────────────────────────────────────────────────────

def api_key() -> str:
    env = os.environ.get("JEV_API_KEY") or os.environ.get("OPENROUTER_API_KEY")
    if env:
        return env.strip()
    # Fail open, not open a traceback: a fresh WSL2 host has no ~/.pi/agent/auth.json
    # and the CLI must degrade to local BM25 instead of dying on FileNotFoundError.
    try:
        raw = AUTH.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError, PermissionError, OSError) as exc:
        raise RuntimeError(
            f"no OpenRouter key: set OPENROUTER_API_KEY or JEV_API_KEY ({exc.__class__.__name__})"
        ) from None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"auth store is not JSON: {exc.__class__.__name__}") from None
    if not isinstance(data, dict):
        raise RuntimeError("auth store is not a JSON object")
    entry = data.get("openrouter") or {}
    key = entry.get("access") or entry.get("key")
    if not key:
        raise RuntimeError("no OpenRouter key: set OPENROUTER_API_KEY or JEV_API_KEY")
    return key


def ask(state: dict, questions: dict, timeout: float = TIMEOUT) -> dict:
    """POST one decision request. Returns {"answers": {...}} or raises RuntimeError."""
    body = {"model": MODEL, "state": state, "questions": questions}
    allowed, why = budget_ok(hard_only=True)
    if not allowed:
        raise RuntimeError(f"budget: {why}")
    req = urllib.request.Request(
        ENDPOINT,
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {api_key()}", "Content-Type": "application/json"},
    )
    with _LOCK:
        _REQUESTS["n"] += 1
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        try:
            detail = json.loads(detail)["error"]["message"]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {exc.code}: {detail[:300]}") from None
    except Exception as exc:  # noqa: BLE001 - network, TLS, timeout all mean the same thing
        if _is_timeout(exc):
            budget_record(EST_REQUEST_USD)      # a timed-out request was probably still billed
            raise JevTimeout(f"{exc.__class__.__name__}: {exc}") from None
        raise RuntimeError(f"{exc.__class__.__name__}: {exc}") from None
    usage = payload.get("usage") or {}
    reported = float((usage.get("cost_details") or {}).get("upstream_inference_cost") or 0.0)
    with _LOCK:
        _COST["usd"] += reported
    budget_record(reported if reported > 0 else EST_REQUEST_USD)
    answers = payload.get("answers")
    if not isinstance(answers, dict):
        raise RuntimeError(f"unexpected reply: {json.dumps(payload)[:200]}")
    return answers


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(getattr(exc, "reason", None), TimeoutError):
        return True
    return "timed out" in str(exc).lower()


# ── result cache: L1 in process memory, L2 on disk (SQLite) ────────────────

def cache_key(task: str) -> str:
    return hashlib.sha256((task or "")[:MAX_TASK_CHARS].encode("utf-8")).hexdigest()


def cache_path() -> Path:
    """The L2 file. SKILLROUTE_CACHE_PATH is how tests get an isolated file."""
    override = os.environ.get("SKILLROUTE_CACHE_PATH", "").strip()
    return Path(override) if override else HOME / ".agents" / "cache" / "skillroute-cache.sqlite3"


def cache_ttl() -> float:
    """L2 lifetime in seconds. 0 (or negative) disables L2; L1 is unaffected."""
    return _env_float("SKILLROUTE_CACHE_TTL", DEFAULT_L2_TTL)


def cache_scope(explicit: str | None = None) -> str:
    """Cache namespace: an explicit scope, then the host's project dir, then global.

    Identical task text in two projects must not share a verdict; a host that
    exposes no project dir still gets the cross-host win from "global".
    """
    if explicit and explicit.strip():
        return explicit.strip()
    for name in ("SKILLROUTE_SCOPE", "CLAUDE_PROJECT_DIR", "PI_PROJECT_DIR"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return "global"


def index_fingerprint(path: str | Path, rows: list[dict]) -> str:
    """Cheap index identity for invalidation: mtime, size, row count, content hash.

    mtime/size/count catch ordinary rewrites; the content hash also catches edits
    that preserve mtime and size (cp -p, tar -x, backup restore), which would
    otherwise be a stale hit for the whole TTL. A false positive here costs
    exactly one re-route.
    """
    try:
        p = Path(path)
        stat = p.stat()
        try:
            digest = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
        except OSError:
            digest = "unreadable"
        material = f"{stat.st_mtime_ns}:{stat.st_size}:{len(rows)}:{digest}"
    except OSError:
        material = f"missing:{len(rows)}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _cache_debug(message: str) -> None:
    if os.environ.get("SKILLROUTE_DEBUG"):
        print(message, file=sys.stderr)


def _count(hits: int = 0, misses: int = 0) -> None:
    with _STATS_LOCK:
        _STATS["hits"] += hits
        _STATS["misses"] += misses


def cache_hits() -> int:
    with _STATS_LOCK:
        return _STATS["hits"]


def cache_misses() -> int:
    with _STATS_LOCK:
        return _STATS["misses"]


def _cache_get(task: str, params: tuple) -> dict | None:
    key = cache_key(task)
    now = time.time()
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is None:
            return None
        stamp, saved_params, result = entry
        if now - stamp > CACHE_TTL or saved_params != params:
            _CACHE.pop(key, None)  # stale, or asked the same text with other settings
            return None
        return copy.deepcopy(result)


def _cache_put(task: str, params: tuple, result: dict) -> None:
    key = cache_key(task)
    now = time.time()
    with _CACHE_LOCK:
        if len(_CACHE) >= CACHE_MAX:
            for stale in [k for k, (stamp, _, _) in _CACHE.items() if now - stamp > CACHE_TTL]:
                _CACHE.pop(stale, None)
        while len(_CACHE) >= CACHE_MAX:
            oldest = min(_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _CACHE.pop(oldest, None)
        _CACHE[key] = (now, params, copy.deepcopy(result))


# The fingerprint is a checked column, not part of the primary key: a rebuild then
# overwrites its stale row in place instead of orphaning it against the row cap.
_L2_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
  key         TEXT PRIMARY KEY,
  scope       TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  stamp       REAL NOT NULL,
  expires     REAL NOT NULL,
  result      TEXT NOT NULL
)
"""


def _l2_open(now: float, write: bool, force: bool = False) -> "sqlite3.Connection | None":
    """One short-lived connection, or None when L2 is off or the file is absent.

    Every caller wraps this in try/except (sqlite3.Error, OSError): a locked,
    corrupt, unwritable or absent cache is a miss, never a failed route.
    """
    if not force and cache_ttl() <= 0:
        return None
    path = cache_path()
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)   # first write creates the folder
    elif not path.exists():
        return None
    conn = sqlite3.connect(str(path), timeout=2.0)
    try:
        conn.execute("PRAGMA busy_timeout=2000")          # several hosts write concurrently
        if write:
            # WAL is sticky in the database file, so setting it on the first
            # write is enough. Read connections must never touch journal_mode:
            # on a read-only or network mount that PRAGMA can take an exclusive
            # lock or fail outright, and a read must not contend with or mutate
            # the cache.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(_L2_SCHEMA)
            conn.execute("DELETE FROM entries WHERE expires <= ?", (now,))  # sweep on open
            conn.commit()
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _l2_key(task: str, params: tuple, scope: str) -> str:
    material = f"{(task or '')[:MAX_TASK_CHARS]}|{params!r}|{scope}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _l2_cacheable(result: dict) -> bool:
    """Only settled, non-degraded, online answers may persist.

    A cached fail-open would stick for the whole TTL, and a BM25 verdict saved by
    one host's deliberate offline run must not answer another host's online turn.
    """
    if result.get("degraded") or result.get("error"):
        return False
    if result.get("status") != "ok":
        return False
    return result.get("source") != "local-bm25"


def _l2_get(task: str, params: tuple, scope: str, index_fp: str | None) -> dict | None:
    try:
        now = time.time()
        conn = _l2_open(now, write=False)
        if conn is None:
            return None
        try:
            row = conn.execute("SELECT result, fingerprint, expires FROM entries WHERE key = ?",
                               (_l2_key(task, params, scope),)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        text, fingerprint, expires = row
        if float(expires) <= now or (fingerprint or "") != (index_fp or ""):
            return None
        result = json.loads(text)
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        _cache_debug(f"[l2 read skipped: {exc.__class__.__name__}: {exc}]")
        return None
    return result if isinstance(result, dict) else None


def _l2_put(task: str, params: tuple, scope: str, index_fp: str | None, result: dict) -> None:
    if not _l2_cacheable(result) or cache_ttl() <= 0:
        return
    ttl = cache_ttl()
    try:
        now = time.time()
        payload = json.dumps(result, ensure_ascii=False)
        conn = _l2_open(now, write=True)
        if conn is None:
            return
        try:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO entries (key, scope, fingerprint, stamp, expires, result)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (_l2_key(task, params, scope), scope, index_fp or "", now, now + ttl, payload))
                excess = int(conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]) - L2_MAX_ROWS
                if excess > 0:  # oldest-first eviction, mirroring the L1 cap
                    conn.execute("DELETE FROM entries WHERE key IN"
                                 " (SELECT key FROM entries ORDER BY stamp ASC LIMIT ?)", (excess,))
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        _cache_debug(f"[l2 write skipped: {exc.__class__.__name__}: {exc}]")


def cache_stats() -> dict:
    """Read-only snapshot for skill_doctor. Never raises: a missing or locked file
    reports zeros. Expired rows are not reported: they cannot be served, so they
    are not cache rows from a caller's point of view."""
    rows = 0
    try:
        now = time.time()
        conn = _l2_open(now, write=False)
        if conn is not None:
            try:
                rows = int(conn.execute("SELECT COUNT(*) FROM entries WHERE expires > ?",
                                        (now,)).fetchone()[0])
            finally:
                conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        rows = 0
    return {"path": str(cache_path()), "rows": rows, "ttl": cache_ttl(),
            "hits": cache_hits(), "misses": cache_misses()}


def cache_clear() -> dict:
    """Drop the L1 entries and every L2 row, whatever the TTL says. Never raises."""
    with _CACHE_LOCK:
        _CACHE.clear()
    removed = 0
    path = cache_path()
    if not path.exists():
        return {"path": str(path), "removed": 0}   # nothing to clear: create nothing
    try:
        conn = _l2_open(time.time(), write=True, force=True)
        if conn is not None:
            try:
                with conn:
                    removed = int(conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0])
                    conn.execute("DELETE FROM entries")
                    conn.executescript(_AD_SCHEMA)
                    for table in ("affinity", "turns", "pstats"):
                        conn.execute(f"DELETE FROM {table}")
            finally:
                conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        _cache_debug(f"[l2 clear skipped: {exc.__class__.__name__}: {exc}]")
        removed = 0
    return {"path": str(path), "removed": removed}


# ── project profiles: deterministic, free routing ────────────────────────────
# A profile pins skills to keyword rules for one project. When the turn matches a
# rule, route() answers from the profile (source "profile", 0 requests, $0) and never
# calls Jev. No match -> the normal gate/cache/Jev pipeline. Keywords match
# case-insensitively at a word start (prefix), so "polish" hits "polished" but "hud"
# does not hit "shudder".

def profiles_path() -> Path:
    override = os.environ.get("SKILLROUTE_PROFILES", "").strip()
    return Path(override) if override else HOME / ".agents" / "skillroute-profiles.json"


_PROFILES: dict = {"key": None, "profiles": []}


def _compile_rule(rule: dict) -> dict | None:
    words = [str(w).strip() for w in rule.get("when") or [] if str(w).strip()]
    skills = [str(s) for s in rule.get("skills") or [] if str(s).strip()]
    if not words or not skills:
        return None
    pattern = re.compile(r"(?<![a-z0-9])(?:" + "|".join(re.escape(w.lower()) for w in words) + ")")
    return {"id": str(rule.get("id") or ",".join(words[:2])), "re": pattern, "skills": skills}


def load_profiles() -> list[dict]:
    """Parsed profiles, reloaded when the file changes. A missing, unreadable or
    malformed file is "no profiles" (never an error): routing falls through to Jev."""
    path = profiles_path()
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        _PROFILES.update(key=None, profiles=[])
        return []
    if _PROFILES["key"] == key:
        return _PROFILES["profiles"]
    parsed: list[dict] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        for raw in data.get("profiles") or []:
            rules = [r for r in (_compile_rule(x) for x in raw.get("rules") or []) if r]
            needles = [str(m).lower() for m in raw.get("match") or [] if str(m).strip()]
            if rules and needles:
                parsed.append({"name": str(raw.get("name") or needles[0]), "match": needles,
                               "top_k": int(raw.get("top_k") or 4), "rules": rules})
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        _cache_debug(f"[profiles skipped: {exc.__class__.__name__}: {exc}]")
        parsed = []
    _PROFILES.update(key=key, profiles=parsed)
    return parsed


def profile_route(turn: str, skills: list[dict], scope: str, top_k: int) -> dict | None:
    """Answer from a project profile, or None to fall through. The project is
    recognised by its name appearing in the resolved scope or the working directory."""
    profiles = load_profiles()
    if not profiles:
        return None
    where = f"{scope}\n{os.getcwd()}".lower()
    text = turn[:MAX_TASK_CHARS].lower()
    by_name = {s["name"]: s for s in skills}
    for profile in profiles:
        if not any(m in where for m in profile["match"]):
            continue
        picked: list[dict] = []
        hit_rules: list[str] = []
        for rule in profile["rules"]:
            if not rule["re"].search(text):
                continue
            hit_rules.append(rule["id"])
            for name in rule["skills"]:
                row = by_name.get(name)
                if row and all(p["name"] != name for p in picked):
                    picked.append({"name": name, "prob": 1.0, "path": row["path"],
                                   "description": row["description"]})
        if picked:
            cap = min(max(top_k, 1), profile["top_k"]) if top_k != 3 else profile["top_k"]
            return {"status": "ok", "source": "profile", "needs_skill": True,
                    "skills": picked[:cap], "requests": 0, "cost_usd": 0.0,
                    "cache": "profile",
                    "reason": f"profile {profile['name']}: {', '.join(hit_rules)}"}
    return None


def profile_check(skills: list[dict]) -> dict:
    """For doctor/CLI: profile count and any pinned skill name the index cannot resolve."""
    known = {s["name"] for s in skills}
    profiles = load_profiles()
    unresolved = {p["name"]: sorted({n for r in p["rules"] for n in r["skills"] if n not in known})
                  for p in profiles}
    return {"path": str(profiles_path()), "profiles": len(profiles),
            "unresolved": {k: v for k, v in unresolved.items() if v}}


# ── monthly budget: one hard cap shared by every Jev caller ─────────────────
# A persistent ledger (JEV_BUDGET_PATH, default ~/.agents/cache/jev-budget.sqlite3, shared with
# the prompt shim) records every Jev request's cost per day. Two guards read it:
#   hard cap  total this month >= JEV_MONTHLY_USD - reserve  -> ask() refuses, nothing is sent
#   pacing    today's spend >= (remaining budget / days left) -> route() serves free tiers only
# Pacing means the cap is never reached early: unspent days roll forward. JEV_PACING=0 turns
# pacing off (the hard cap stays). An unreadable ledger fails CLOSED. A request with no reported
# cost, or one that timed out, is booked at EST_REQUEST_USD so it can never count as free.

MONTHLY_USD = 3.0
BUDGET_RESERVE = 0.01       # stop this far under the cap: concurrent callers can overshoot by a request
EST_REQUEST_USD = 0.0003
FUZZY_SAVER_POS = 0.70      # while saving budget, near-misses are reused rather than sent to Jev
FUZZY_SAVER_NEG = 0.80

_BUDGET_SCHEMA = ("CREATE TABLE IF NOT EXISTS spend (day TEXT NOT NULL, source TEXT NOT NULL, "
                  "usd REAL NOT NULL DEFAULT 0, requests INTEGER NOT NULL DEFAULT 0, "
                  "PRIMARY KEY (day, source))")


def budget_cap() -> float:
    return _env_float("JEV_MONTHLY_USD", MONTHLY_USD)


def budget_path() -> Path:
    env = os.environ.get("JEV_BUDGET_PATH")
    if env:
        return Path(env).expanduser()
    cache_env = os.environ.get("SKILLROUTE_CACHE_PATH")     # hermetic callers stay hermetic
    if cache_env:
        return Path(cache_env).expanduser().with_name("jev-budget.sqlite3")
    return HOME / ".agents" / "cache" / "jev-budget.sqlite3"


def _day(now: float) -> str:
    return datetime.fromtimestamp(now).strftime("%Y-%m-%d")


def budget_record(usd: float, now: float | None = None, source: str = "skillroute") -> None:
    now = _now() if now is None else now
    try:
        path = budget_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=2.0)
        try:
            conn.execute("PRAGMA busy_timeout=2000")
            conn.execute(_BUDGET_SCHEMA)
            conn.execute("INSERT INTO spend (day, source, usd, requests) VALUES (?,?,?,1) "
                         "ON CONFLICT(day, source) DO UPDATE SET usd=usd+excluded.usd, requests=requests+1",
                         (_day(now), source, max(float(usd), 0.0)))
            conn.commit()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        _cache_debug(f"[budget ledger write failed: {exc.__class__.__name__}: {exc}]")


def budget_state(now: float | None = None) -> dict:
    """Spend so far this month and today, and today's pacing allowance. Raises on a bad ledger."""
    now = _now() if now is None else now
    day = _day(now)
    stamp = datetime.fromtimestamp(now)
    cap = budget_cap()
    spent = today = 0.0
    by_source: dict[str, float] = {}
    path = budget_path()
    if path.exists():
        conn = sqlite3.connect(str(path), timeout=2.0)
        try:
            conn.execute("PRAGMA busy_timeout=2000")
            try:
                rows = conn.execute("SELECT day, source, usd FROM spend WHERE day LIKE ?",
                                    (day[:7] + "-%",)).fetchall()
            except sqlite3.OperationalError:      # no spend table yet: nothing spent
                rows = []
        finally:
            conn.close()
        for d, source, usd in rows:
            spent += usd
            by_source[source] = by_source.get(source, 0.0) + usd
            if d == day:
                today += usd
    next_month = stamp.replace(day=28) + timedelta(days=4)
    days_in_month = (next_month.replace(day=1) - timedelta(days=1)).day
    days_left = max(days_in_month - stamp.day + 1, 1)
    usable = max(cap - BUDGET_RESERVE, 0.0)
    allow_today = max(usable - (spent - today), 0.0) / days_left
    return {"cap": cap, "spent": round(spent, 6), "today": round(today, 6),
            "allow_today": round(allow_today, 6), "remaining": round(max(usable - spent, 0.0), 6),
            "days_left": days_left, "by_source": {k: round(v, 6) for k, v in by_source.items()}}


def budget_ok(now: float | None = None, hard_only: bool = False) -> tuple[bool, str]:
    """(True, "") when a Jev request may be sent, else (False, reason). Unreadable ledger = no."""
    try:
        st = budget_state(now)
    except (sqlite3.Error, OSError, ValueError) as exc:
        return False, f"budget ledger unreadable ({exc.__class__.__name__}); Jev disabled to protect the cap"
    if st["remaining"] <= 0:
        return False, f"monthly budget ${st['cap']:.2f} reached (${st['spent']:.4f} spent)"
    if (not hard_only and os.environ.get("JEV_PACING", "1").strip() != "0"
            and st["today"] >= st["allow_today"]):
        return False, (f"daily budget pace reached (${st['today']:.4f} of ${st['allow_today']:.4f} "
                       f"today; ${st['spent']:.4f}/${st['cap']:.2f} this month)")
    return True, ""


# ── adaptive routing: learned hot set, cascade, fuzzy reuse, shadow audit ────
# Per project (not per worktree), learned from Jev's own settled answers:
#   hot set   a skill Jev selected >= PIN_USES times is pinned; idle > EVICT_DAYS evicts it
#   cascade   ask Jev over the hot set only (1 batch) before the full catalog; a miss
#             escalates, and a low hit rate switches the cascade off (probing now and then)
#   fuzzy     a turn near-identical to a past Jev-answered turn reuses that answer, free
#   audit     1 in AUDIT_EVERY fuzzy hits is re-checked against full Jev; disagreement
#             returns the fresh answer, and a low agreement rate switches fuzzy off
# Only settled, non-degraded Jev answers are ever learned. SKILLROUTE_ADAPTIVE=0 turns it
# all off; --no-cache and --eval bypass it. State lives in the answer cache's SQLite file.

HOT_MAX = 20
CASCADE_WARMUP = 5          # always try the cascade for a project's first N attempts
CASCADE_MIN_RATE = 0.6      # below this decayed hit rate the cascade costs more than it saves
CASCADE_PROBE_EVERY = 10    # while off, retry on every Nth turn
CASCADE_DECAY = 0.9
CASCADE_ACCEPT = 0.70       # an in-set answer must match at least this well, else escalate
FUZZY_POS = 0.85            # cosine needed to reuse a "use these skills" answer
FUZZY_NEG = 0.90            # a "no skill needed" answer is riskier to reuse
FUZZY_MIN_TOKENS = 4
FUZZY_ROWS = 300
AUDIT_EVERY = 10
AUDIT_WINDOW = 20
AUDIT_MIN_SAMPLES = 5
AUDIT_MIN_AGREE = 0.90
AUDIT_MIN_OVERLAP = 0.5      # Jaccard of the fresh and the reused skill sets that counts as agreeing
FUZZY_COOLDOWN = 86400.0

_STOP = frozenset("""the and for with that this from into you your are can not but please just also then
they them was were has have had its our out all any too let get use make want need like what when how why""".split())

_AD_SCHEMA = """
CREATE TABLE IF NOT EXISTS affinity (
  project TEXT NOT NULL, skill TEXT NOT NULL, uses INTEGER NOT NULL, last REAL NOT NULL,
  PRIMARY KEY (project, skill));
CREATE TABLE IF NOT EXISTS turns (
  project TEXT NOT NULL, key TEXT NOT NULL, tokens TEXT NOT NULL, skills TEXT NOT NULL, last REAL NOT NULL,
  PRIMARY KEY (project, key));
CREATE TABLE IF NOT EXISTS pstats (
  project TEXT PRIMARY KEY, c_n INTEGER NOT NULL DEFAULT 0, c_att REAL NOT NULL DEFAULT 0,
  c_hit REAL NOT NULL DEFAULT 0, skips INTEGER NOT NULL DEFAULT 0,
  audits TEXT NOT NULL DEFAULT '[]', fuzzy_off REAL NOT NULL DEFAULT 0);
"""


def _now() -> float:
    return time.time()


def adaptive_enabled() -> bool:
    return os.environ.get("SKILLROUTE_ADAPTIVE", "1").strip() != "0"


def _pin_uses() -> int:
    return max(1, int(_env_float("SKILLROUTE_PIN_USES", 2)))


def _evict_after() -> float:
    return _env_float("SKILLROUTE_EVICT_DAYS", 7.0) * 86400.0


def project_key(scope: str) -> str:
    """Project identity for a scope path: worktrees collapse onto their project."""
    parts = [p for p in re.split(r"[\\/]+", (scope or "").strip()) if p]
    if "worktrees" in parts:
        i = len(parts) - 1 - parts[::-1].index("worktrees")
        if i + 1 < len(parts):
            return parts[i + 1].lower()
    return (parts[-1] if parts else "global").lower()


def _adaptive(default):
    """Adaptive state is an optimisation: any storage failure is a miss, never an error."""
    def deco(fn):
        @functools.wraps(fn)
        def inner(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
                _cache_debug(f"[adaptive skipped: {exc.__class__.__name__}: {exc}]")
                return default
        return inner
    return deco


@contextlib.contextmanager
def _ad(write: bool):
    conn = _l2_open(_now(), write, force=True)
    try:
        if conn is not None and write:
            conn.executescript(_AD_SCHEMA)
        yield conn
        if conn is not None and write:
            conn.commit()
    finally:
        if conn is not None:
            conn.close()


@_adaptive([])
def hot_names(project: str, now: float | None = None) -> list[str]:
    now = _now() if now is None else now
    with _ad(False) as c:
        if c is None:
            return []
        rows = c.execute("SELECT skill FROM affinity WHERE project=? AND uses>=? AND last>=? "
                         "ORDER BY last DESC, uses DESC LIMIT ?",
                         (project, _pin_uses(), now - _evict_after(), HOT_MAX)).fetchall()
    return [r[0] for r in rows]


@_adaptive(None)
def record_use(project: str, names: list[str], now: float) -> None:
    """A Jev-confirmed selection. Idle rows are swept first, so an evicted skill's count restarts."""
    with _ad(True) as c:
        c.execute("DELETE FROM affinity WHERE project=? AND last<?", (project, now - _evict_after()))
        for name in names:
            c.execute("INSERT INTO affinity (project, skill, uses, last) VALUES (?,?,1,?) "
                      "ON CONFLICT(project, skill) DO UPDATE SET uses=uses+1, last=excluded.last",
                      (project, name, now))


@_adaptive(None)
def touch_use(project: str, names: list[str], now: float) -> None:
    """A free answer used these skills: keep them warm without counting it as evidence."""
    with _ad(True) as c:
        for name in names:
            c.execute("UPDATE affinity SET last=? WHERE project=? AND skill=? AND last>=?",
                      (now, project, name, now - _evict_after()))


def _fuzzy_tokens(text: str) -> frozenset:
    return frozenset(w for w in _tokens((text or "")[:MAX_TASK_CHARS]) if len(w) > 2 and w not in _STOP)


def _cos(a: frozenset, b: frozenset) -> float:
    return len(a & b) / math.sqrt(len(a) * len(b)) if a and b else 0.0


def _pstats(c, project: str) -> dict:
    row = c.execute("SELECT c_n,c_att,c_hit,skips,audits,fuzzy_off FROM pstats WHERE project=?",
                    (project,)).fetchone()
    keys = ("n", "att", "hit", "skips", "audits", "off")
    state = dict(zip(keys, row)) if row else {"n": 0, "att": 0.0, "hit": 0.0, "skips": 0, "audits": "[]", "off": 0.0}
    state["audits"] = json.loads(state["audits"] or "[]")
    return state


def _save_pstats(c, project: str, st: dict) -> None:
    c.execute("INSERT OR REPLACE INTO pstats (project,c_n,c_att,c_hit,skips,audits,fuzzy_off) VALUES (?,?,?,?,?,?,?)",
              (project, st["n"], st["att"], st["hit"], st["skips"], json.dumps(st["audits"]), st["off"]))


@_adaptive(None)
def fuzzy_lookup(project: str, turn: str, now: float, relaxed: bool = False) -> dict | None:
    tokens = _fuzzy_tokens(turn)
    if len(tokens) < FUZZY_MIN_TOKENS:
        return None
    with _ad(False) as c:
        if c is None:
            return None
        if _pstats(c, project)["off"] > now:
            return None
        rows = c.execute("SELECT key, tokens, skills FROM turns WHERE project=? AND last>=?",
                         (project, now - _evict_after())).fetchall()
    best = None
    for key, toks, skills_json in rows:
        sim = _cos(tokens, frozenset(toks.split()))
        if best is None or sim > best["sim"]:
            best = {"key": key, "sim": sim, "names": json.loads(skills_json)}
    pos, neg = (FUZZY_SAVER_POS, FUZZY_SAVER_NEG) if relaxed else (FUZZY_POS, FUZZY_NEG)
    if best and best["sim"] >= (pos if best["names"] else neg):
        return best
    return None


@_adaptive(None)
def fuzzy_store(project: str, turn: str, names: list[str], now: float) -> None:
    tokens = _fuzzy_tokens(turn)
    if len(tokens) < FUZZY_MIN_TOKENS:
        return
    with _ad(True) as c:
        c.execute("INSERT OR REPLACE INTO turns (project,key,tokens,skills,last) VALUES (?,?,?,?,?)",
                  (project, cache_key(turn), " ".join(sorted(tokens)), json.dumps(names), now))
        c.execute("DELETE FROM turns WHERE project=? AND (last<? OR key NOT IN "
                  "(SELECT key FROM turns WHERE project=? ORDER BY last DESC LIMIT ?))",
                  (project, now - _evict_after(), project, FUZZY_ROWS))


@_adaptive(None)
def fuzzy_touch_or_drop(project: str, key: str, now: float, drop: bool) -> None:
    with _ad(True) as c:
        if drop:
            c.execute("DELETE FROM turns WHERE project=? AND key=?", (project, key))
        else:
            c.execute("UPDATE turns SET last=? WHERE project=? AND key=?", (now, project, key))


@_adaptive(True)
def cascade_allowed(project: str) -> bool:
    with _ad(True) as c:
        st = _pstats(c, project)
        if st["n"] < CASCADE_WARMUP or (st["att"] and st["hit"] / st["att"] >= CASCADE_MIN_RATE):
            return True
        st["skips"] += 1
        _save_pstats(c, project, st)
        return st["skips"] % CASCADE_PROBE_EVERY == 0


@_adaptive(None)
def cascade_record(project: str, hit: bool) -> None:
    with _ad(True) as c:
        st = _pstats(c, project)
        st["n"] += 1
        st["att"] = st["att"] * CASCADE_DECAY + 1.0
        st["hit"] = st["hit"] * CASCADE_DECAY + (1.0 if hit else 0.0)
        _save_pstats(c, project, st)


@_adaptive(None)
def audit_note(project: str, agree: bool, now: float) -> None:
    with _ad(True) as c:
        st = _pstats(c, project)
        st["audits"] = (st["audits"] + [1 if agree else 0])[-AUDIT_WINDOW:]
        if len(st["audits"]) >= AUDIT_MIN_SAMPLES and sum(st["audits"]) / len(st["audits"]) < AUDIT_MIN_AGREE:
            st["off"], st["audits"] = now + FUZZY_COOLDOWN, []
        _save_pstats(c, project, st)


def _convincing(skills) -> list[str]:
    """Names of picks strong enough to learn or compare (the one rule _learn and the audit share)."""
    return [s["name"] for s in skills or [] if float(s.get("prob", 1.0)) >= CASCADE_ACCEPT]


def _learn(project: str | None, turn: str, result: dict) -> None:
    """Record a settled Jev answer: bump its skills, remember the turn for fuzzy reuse."""
    if not project or result.get("degraded") or result.get("status") != "ok" or result.get("source") != "jev":
        return
    picked = result.get("skills") or []
    names = _convincing(picked)
    if picked and not names:
        return          # weak picks are returned but never pinned or reused for free
    now = _now()
    record_use(project, names, now)
    fuzzy_store(project, turn, names, now)


@_adaptive({"path": "", "projects": {}})
def adaptive_stats() -> dict:
    now = _now()
    out: dict = {}
    with _ad(False) as c:
        if c is None:
            return {"path": str(cache_path()), "projects": {}}
        try:
            projects = {r[0] for t in ("affinity", "turns", "pstats") for r in c.execute(f"SELECT project FROM {t}")}
        except sqlite3.OperationalError:     # nothing learned yet: the tables appear on first write
            return {"path": str(cache_path()), "pin_uses": _pin_uses(),
                    "evict_days": _evict_after() / 86400.0, "projects": {}}
        for p in sorted(projects):
            st = _pstats(c, p)
            out[p] = {
                "hot": hot_names(p, now),
                "tracked": c.execute("SELECT COUNT(*) FROM affinity WHERE project=? AND last>=?",
                                     (p, now - _evict_after())).fetchone()[0],
                "fuzzy_rows": c.execute("SELECT COUNT(*) FROM turns WHERE project=?", (p,)).fetchone()[0],
                "cascade_rate": round(st["hit"] / st["att"], 2) if st["att"] else None,
                "audit_agree": round(sum(st["audits"]) / len(st["audits"]), 2) if st["audits"] else None,
                "fuzzy_off": st["off"] > now,
            }
    return {"path": str(cache_path()), "pin_uses": _pin_uses(), "evict_days": _evict_after() / 86400.0,
            "projects": out}


def budget_report() -> dict:
    try:
        st = budget_state()
        ok, why = budget_ok()
        return dict(st, path=str(budget_path()), jev_allowed=ok, blocked_reason=why or None)
    except (sqlite3.Error, OSError, ValueError) as exc:
        return {"path": str(budget_path()), "error": f"{exc.__class__.__name__}: {exc}", "jev_allowed": False}


# ── local gate ───────────────────────────────────────────────────────────────

ACK = frozenset("""
yes yeah yep yup no nope nah ok okay k sure certainly definitely absolutely thanks ta cheers
cool nice great perfect lovely brilliant awesome excellent gotcha understood right correct
exactly agreed fine good indeed alright please nvm hi hey hello yo hiya morning afternoon
evening night bye later cya lol haha hmm hm huh oh ah sorry np works worked working ready
done thats its and but so well then too also stop wait continue proceed next onward onwards
""".split())


def _gate_words(text: str) -> tuple[str, ...]:
    return tuple(w for w in re.split(r"[\W_]+", text.lower()) if w)


# Phrases the whole-turn matcher may consume. Greetings and small talk belong here:
# they are not tasks, they cost zero requests to recognise, and guessing at them with
# Jev is how a trivia turn ends up loading a skill.
PHRASES = frozenset(p for p in (
    _gate_words("go ahead"), _gate_words("please do"), _gate_words("got it"),
    _gate_words("thank you"), _gate_words("thanks again"), _gate_words("never mind"),
    _gate_words("no worries"), _gate_words("no problem"), _gate_words("of course"),
    _gate_words("all done"), _gate_words("all set"), _gate_words("all good"),
    _gate_words("all right"), _gate_words("my bad"), _gate_words("hold on"),
    _gate_words("that worked"), _gate_words("it worked"), _gate_words("whats up"),
    _gate_words("what is up"), _gate_words("how are you"), _gate_words("how are things"),
    _gate_words("how is it going"), _gate_words("how did it go"), _gate_words("how do you do"),
    _gate_words("how was your day"), _gate_words("how was your weekend"),
    _gate_words("how was yours"), _gate_words("nice work"), _gate_words("well done"),
    _gate_words("nice to meet you"), _gate_words("long time no see"), _gate_words("see you later"),
    _gate_words("talk soon"), _gate_words("have a good one"), _gate_words("carry on"),
    _gate_words("keep going"), _gate_words("go on"), _gate_words("same again"),
    _gate_words("thats all"), _gate_words("continue please"),
) if p)
LONGEST = max(len(p) for p in PHRASES)


def looks_trivial(turn: str) -> bool:
    """True when no catalog could help: acknowledgements and nothing else."""
    text = (turn or "").strip()
    if not text or not any(c.isalnum() for c in text):
        return True
    if any(m in text for m in "?\uff1f"):
        return False
    words = [w for w in re.split(r"[\W_]+", text.lower()) if w]
    if not words or len(words) > 6:
        return False
    pos = 0
    while pos < len(words):
        for size in range(min(LONGEST, len(words) - pos), 1, -1):
            if tuple(words[pos:pos + size]) in PHRASES:
                pos += size
                break
        else:
            if words[pos] not in ACK:
                return False
            pos += 1
    return True


# ── local fallback (BM25 over name + description) ────────────────────────────

def _tokens(text: str) -> list[str]:
    return [w for w in re.split(r"[\W_]+", text.lower()) if len(w) > 1]


def bm25(turn: str, skills: list[dict], top_k: int = 3) -> list[dict]:
    query = _tokens(turn)
    if not query:
        return []
    docs = [(s, _tokens(s["name"].replace("-", " ")) * 3 + _tokens(s["description"])) for s in skills]
    avg = sum(len(d) for _, d in docs) / max(len(docs), 1)
    df: dict[str, int] = {}
    for _, toks in docs:
        for term in set(toks):
            df[term] = df.get(term, 0) + 1
    n = len(docs)
    scored = []
    for skill, toks in docs:
        score = 0.0
        for term in query:
            if term not in df:
                continue
            idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
            tf = toks.count(term)
            if tf:
                score += idf * (tf * 2.2) / (tf + 1.2 * (0.25 + 0.75 * len(toks) / avg))
        if score > 0:
            scored.append({"name": skill["name"], "prob": round(min(score / 12, 0.99), 4),
                           "path": skill["path"], "description": skill["description"]})
    # Ties break on name, never on catalog order, so the same turn + same catalog is stable.
    scored.sort(key=lambda s: (-s["prob"], s["name"]))
    return scored[:top_k]


# ── explicit-only skills ─────────────────────────────────────────────────────
# A skill marked explicit_only is meant to be invoked by name. Sending it through stage 1 costs
# ~12% of every call and adds distractors, so it only competes when the turn names it
# (`/architect`, or "fable-orchestrator" as a whole word). Short, common names need the slash.
# SKILLROUTE_INCLUDE_EXPLICIT=1 restores the old behaviour.

def _named(turn: str, name: str) -> bool:
    slash = "/?" if (len(name) >= 6 or "-" in name or " " in name) else "/"
    return re.search(r"(?<![\w-])" + slash + re.escape(name) + r"(?![\w-])", turn or "", re.I) is not None


def routable(turn: str, skills: list[dict]) -> list[dict]:
    if os.environ.get("SKILLROUTE_INCLUDE_EXPLICIT", "").strip().lower() in ("1", "true", "yes"):
        return skills
    return [s for s in skills if not s.get("explicit_only") or _named(turn, s["name"])]


# ── feedback log: did the routed skill get loaded? ──────────────────────────
# Jev can only be compared with itself today. This records each routed answer and each skill
# load, so `feedback_report` can say how often a routed skill was actually used. Local file,
# turn text clipped, never raises, SKILLROUTE_FEEDBACK=0 turns it off.
FEEDBACK_MAX_BYTES = 2_000_000
FEEDBACK_TURN_CHARS = 160


def feedback_path() -> Path:
    override = os.environ.get("SKILLROUTE_FEEDBACK_PATH", "").strip()
    return Path(override) if override else HOME / ".agents" / "cache" / "skillroute-feedback.jsonl"


def feedback_log(event: str, now: float | None = None, **fields) -> None:
    if os.environ.get("SKILLROUTE_FEEDBACK", "1").strip().lower() in ("0", "false", "no"):
        return
    try:
        path = feedback_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > FEEDBACK_MAX_BYTES:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            path.write_text("\n".join(lines[len(lines) // 2:]) + "\n", encoding="utf-8")
        if isinstance(fields.get("turn"), str):
            fields["turn"] = " ".join(fields["turn"].split())[:FEEDBACK_TURN_CHARS]
        row = {"ts": round(time.time() if now is None else now, 3), "event": event, **fields}
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - telemetry must never break routing
        return


def feedback_report(window_s: float = 900.0) -> dict:
    """Of the routes that picked skills, how many were followed by a load of a picked skill."""
    try:
        raw = feedback_path().read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"path": str(feedback_path()), "routes_with_skills": 0, "followed": 0,
                "follow_rate": None, "loads": 0, "skills": {}}
    routes, loads = [], []
    for line in raw:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        (routes if row.get("event") == "route" else loads if row.get("event") == "load" else []).append(row)
    per: dict[str, dict] = {}
    picked = [r for r in routes if r.get("skills") and not r.get("degraded")]
    followed = 0
    for r in picked:
        names = set(r["skills"])
        hit = {l["name"] for l in loads if l.get("name") in names and 0 <= l["ts"] - r["ts"] <= window_s}
        followed += bool(hit)
        for n in names:
            e = per.setdefault(n, {"routed": 0, "loaded": 0})
            e["routed"] += 1
            e["loaded"] += n in hit
    return {"path": str(feedback_path()), "routes_with_skills": len(picked), "followed": followed,
            "follow_rate": round(followed / len(picked), 3) if picked else None,
            "loads": len(loads), "skills": per}


# ── Jev routing ──────────────────────────────────────────────────────────────

class Ranked(list):
    """Stage-1 ranking [(prior, skill)] plus the order-robust views route() prefers.

    `picks`: top PER_BATCH_TOP of every batch (priors are only comparable inside a batch).
    `gate`: max over batches of 1 - P(none). Both stay None for a plain list (test fakes)."""
    gate: float | None = None
    picks: list | None = None


def _layout(skills: list[dict], layout: int) -> list[list[dict]]:
    """Equal-sized batches over the name-sorted catalog. layout 0 = contiguous blocks,
    layout 1 = dealt round-robin, so every skill gets different batch-mates."""
    ordered = sorted(skills, key=lambda s: s["name"])
    n = len(ordered)
    nb = max(-(-n // BATCH), 1)
    if layout == 0:
        q, r = divmod(n, nb)      # sizes differ by at most one: no short last batch
        edges = [i * q + min(i, r) for i in range(nb + 1)]
        return [ordered[edges[i]:edges[i + 1]] for i in range(nb)]
    return [ordered[i::nb] for i in range(nb)]


def stage1(turn: str, skills: list[dict], timeout: float, layout: int = 0) -> tuple[Ranked, int]:
    groups = [g for g in _layout(skills, layout) if g]

    def batch(group: list[dict]) -> dict:
        options = {f"S{i}": f"{s['name']}: {s['description'][:DESC_CHARS]}" for i, s in enumerate(group)}
        options["none"] = "No listed skill is a specialised procedure for this turn"
        return ask({"turn": turn}, {"pick": {"type": "choice", "instructions": PICK_INSTRUCTION,
                                             "criteria": options}}, timeout=timeout)

    with ThreadPoolExecutor(max_workers=max(min(WORKERS, len(groups)), 1)) as pool:
        replies = list(pool.map(batch, groups))

    ranked = Ranked()
    picks: list[tuple[float, dict]] = []
    gate = 0.0
    for group, reply in zip(groups, replies):
        probs = reply["pick"]["probabilities"]
        here = [(float(prob), group[int(key[1:])]) for key, prob in probs.items()
                if key != "none" and int(key[1:]) < len(group)]
        # Equal priors sort by name: dict/reply order must never decide the answer.
        here.sort(key=lambda pair: (-round(pair[0], 6), pair[1]["name"]))
        ranked.extend(here)
        picks.extend(pair for pair in here[:PER_BATCH_TOP] if pair[0] >= SHORTLIST_FLOOR)
        gate = max(gate, 1.0 - float(probs.get("none", 0.0)))
    ranked.sort(key=lambda pair: (-round(pair[0], 6), pair[1]["name"]))
    picks.sort(key=lambda pair: (-round(pair[0], 6), pair[1]["name"]))
    ranked.picks, ranked.gate = picks[:FINALISTS_MAX], gate
    return ranked, len(groups)


def merge_stage1(a: Ranked, b: Ranked) -> Ranked:
    """Union of two passes: best prior per skill, union of picks, the mean gate."""
    def union(pairs):
        best: dict[str, tuple[float, dict]] = {}
        for p, s in pairs:
            if s["name"] not in best or p > best[s["name"]][0]:
                best[s["name"]] = (p, s)
        return sorted(best.values(), key=lambda pair: (-round(pair[0], 6), pair[1]["name"]))

    out = Ranked(union(list(a) + list(b)))
    out.picks = union((a.picks or []) + (b.picks or []))[:FINALISTS_MAX]
    out.gate = ((a.gate or 0.0) + (b.gate or 0.0)) / 2      # mean: two chances must not double the false accepts
    return out


def passes_gate(ranked: list, prior_floor: float = PRIOR_FLOOR) -> bool:
    """Does any skill apply? Best prior >= prior_floor, or (per-batch) 1 - P(none) >= GATE_FLOOR."""
    if not ranked:
        return False
    gate = getattr(ranked, "gate", None)
    return ranked[0][0] >= prior_floor or (gate is not None and gate >= GATE_FLOOR)


def ensemble_ok() -> bool:
    """A second stage-1 pass only while Jev spend today is under ENSEMBLE_MAX_PACE of the allowance."""
    flag = os.environ.get("SKILLROUTE_ENSEMBLE", "").strip()
    if flag == "0" or not (ENSEMBLE or flag == "1"):
        return False
    try:
        st = budget_state(_now())
    except (sqlite3.Error, OSError, ValueError):
        return False
    return st["remaining"] > 0 and st["today"] < ENSEMBLE_MAX_PACE * st["allow_today"]


def stage2(turn: str, finalists: list[tuple[float, dict]], timeout: float,
           need_threshold: float = NEED_THRESHOLD, match_threshold: float = MATCH_THRESHOLD) -> dict:
    questions = {"needs_skill": {"type": "noul", "instructions": NEED_INSTRUCTION,
                                 "criteria": {"true": "the turn calls for a specialised procedure",
                                              "false": "ordinary work, no specialised procedure needed"}}}
    for i, (_, skill) in enumerate(finalists):
        questions[f"match:{i}"] = {
            "type": "noul",
            "instructions": MATCH_INSTRUCTION,
            "criteria": {"true": f"{skill['name']}: {skill['description'][:DESC_CHARS]}",
                         "false": "this skill does not cover what the turn asks for"},
        }
    answers = ask({"turn": turn}, questions, timeout=timeout)
    # `noul` answers come back as a scalar probability of "true": {"type": "noul", "noul": 0.66}
    needs = float(answers["needs_skill"].get("noul", 0.0))
    matches = []
    for i, (prior, skill) in enumerate(finalists):
        prob = float(answers[f"match:{i}"].get("noul", 0.0))
        matches.append((prob, skill))
    matches.sort(key=lambda pair: (-round(pair[0], 6), pair[1]["name"]))
    return {"needs_skill": needs, "matches": matches,
            "_need_threshold": need_threshold, "_match_threshold": match_threshold}


def select_helpful(matches: list[tuple[float, dict]], top_k: int = 3,
                   match_threshold: float = MATCH_THRESHOLD,
                   rel_floor: float = REL_FLOOR) -> list[tuple[float, dict]]:
    """Pick every skill worth loading from stage-2 matches (sorted best first).

    Keep a match if it clears the absolute floor and is within `rel_floor` of the
    best match, then cap at `top_k`. The best match is always first."""
    if not matches or matches[0][0] < match_threshold:
        return []
    cutoff = max(match_threshold, rel_floor * matches[0][0])
    return [(p, s) for p, s in matches if p >= cutoff][:max(top_k, 1)]


def route(turn: str, skills: list[dict], top_k: int = 3, use_jev: bool = True,
          timeout: float | None = None, verbose: bool = False,
          need_threshold: float = NEED_THRESHOLD, match_threshold: float = MATCH_THRESHOLD,
          prior_floor: float = PRIOR_FLOOR, use_cache: bool = True,
          max_usd: float | None = None, index_fp: str | None = None,
          scope: str | None = None, rel_floor: float = REL_FLOOR) -> dict:
    started = time.time()
    budget = timeout if timeout else _env_float("SKILLROUTE_TIMEOUT_MS", DEFAULT_TIMEOUT_MS) / 1000.0
    ceiling = _env_float("SKILLROUTE_MAX_USD", DEFAULT_MAX_USD) if max_usd is None else max_usd
    offline = _offline()
    want_jev = bool(use_jev) and not offline
    # The resolved scope also rides in params, so L1 cannot answer across namespaces.
    resolved_scope = cache_scope(scope)
    base_params = (top_k, round(need_threshold, 4), round(match_threshold, 4),
                   round(prior_floor, 4), want_jev, round(rel_floor, 4))
    # index_fp rides in L1's params so an index rebuild invalidates memory too. L2
    # keys on the same params *without* it: there the fingerprint is a checked
    # column, so a rebuild replaces its stale row in place instead of orphaning it
    # against the row cap (see _L2_SCHEMA / _l2_get).
    l1_params = base_params + (index_fp or "", resolved_scope)
    l2_params = base_params + (resolved_scope,)
    adaptive = bool(use_cache) and want_jev and adaptive_enabled()
    project = project_key(resolved_scope) if adaptive else None
    audit_row: dict | None = None      # a fuzzy row this turn re-checks against full Jev

    def done(payload: dict) -> dict:
        payload.setdefault("requests", 0)
        payload.setdefault("cost_usd", 0.0)
        payload.setdefault("cache", "miss" if use_cache else "bypass")
        payload["latency_ms"] = int((time.time() - started) * 1000)
        return payload

    def remember(payload: dict) -> dict:
        """Persist a settled answer in L1, and in L2 when it is eligible."""
        _cache_put(turn, l1_params, payload)
        _l2_put(turn, l2_params, resolved_scope, index_fp, payload)
        return payload

    def settle(payload: dict) -> dict:
        """Persist a settled Jev answer, learn from it, and resolve a pending audit."""
        if not use_cache:
            return payload
        remember(payload)
        if not (adaptive and payload.get("source") == "jev" and not payload.get("degraded")):
            return payload
        out = payload
        if audit_row is not None:
            fresh, old = set(_convincing(payload.get("skills"))), set(audit_row["names"])
            # Layout noise reshuffles the tail, so agreement means the answers mostly overlap.
            agree = len(fresh & old) / max(len(fresh | old), 1) >= AUDIT_MIN_OVERLAP if fresh | old else True
            audit_note(project, agree, _now())
            if agree:
                fuzzy_touch_or_drop(project, audit_row["key"], _now(), drop=False)
                out = dict(payload, source="fuzzy", cache="fuzzy", audited=True)
            else:
                fuzzy_touch_or_drop(project, audit_row["key"], _now(), drop=True)
                out = dict(payload, cache="audit", audited=True)
        _learn(project, turn, payload)
        return out

    if use_cache:
        # Deterministic project profile first: free, and never stale-cached.
        pinned = profile_route(turn, skills, resolved_scope, top_k)
        if pinned is not None:
            return done(pinned)
        hit = _cache_get(turn, l1_params)
        if hit is None:
            hit = _l2_get(turn, l2_params, resolved_scope, index_fp)
            if hit is not None:
                _cache_put(turn, l1_params, hit)   # promote into L1
        if hit is not None:
            _count(hits=1)
            hit["requests"] = 0        # the second identical turn bills nothing
            hit["cost_usd"] = 0.0
            hit["cached"] = True
            hit["cache"] = "hit"
            return done(hit)
        _count(misses=1)

    if looks_trivial(turn):
        return done({"status": "ok", "source": "gate", "needs_skill": False, "skills": [],
                     "requests": 0, "reason": "trivial turn"})

    if not want_jev:
        fallback = bm25(turn, skills, top_k)
        if offline:
            # Fail open exactly like fail_open() below: the module promises that an
            # offline host gets no load decision, only diagnostic keyword candidates.
            result = {"status": "fail_open", "source": "local-bm25", "needs_skill": False,
                      "skills": [], "requests": 0, "cost_usd": 0.0, "degraded": True,
                      "offline": True, "reason": "SKILLROUTE_OFFLINE=1",
                      "fallback_candidates": [s["name"] for s in fallback]}
        else:
            # --local is a deliberate keyword run, not a fallback: its ranking stands
            # in for a load decision (--eval scores those rows as [bm25]).
            result = {"status": "ok", "source": "local-bm25", "needs_skill": bool(fallback),
                      "skills": fallback, "requests": 0, "cost_usd": 0.0}
        if use_cache:
            remember(result)   # L1 only: _l2_cacheable refuses a BM25 verdict
        return done(result)

    skills = routable(turn, skills)      # explicit-only skills compete only when named

    # Budget first: the caps are shared across processes and sessions (see "monthly budget").
    budget_allows, budget_why = budget_ok(_now(), hard_only=not use_cache)
    if adaptive:
        row = fuzzy_lookup(project, turn, _now(), relaxed=not budget_allows)
        if row is not None:
            by_name = {s["name"]: s for s in skills}
            if all(n in by_name for n in row["names"]):
                if budget_allows and int(cache_key(turn), 16) % max(int(AUDIT_EVERY), 1) == 0:
                    audit_row = row            # serve the free answer only if full Jev agrees
                else:
                    now = _now()
                    touch_use(project, row["names"], now)
                    fuzzy_touch_or_drop(project, row["key"], now, drop=False)
                    picked = [{"name": n, "prob": round(row["sim"], 4), "path": by_name[n]["path"],
                               "description": by_name[n]["description"]} for n in row["names"]]
                    return done({"status": "ok", "source": "fuzzy", "needs_skill": bool(picked),
                                 "skills": picked, "requests": 0, "cost_usd": 0.0, "cache": "fuzzy",
                                 "similarity": round(row["sim"], 3),
                                 "top_match_name": picked[0]["name"] if picked else None,
                                 "top_match_prob": round(row["sim"], 4) if picked else 0.0,
                                 "reason": f"near-identical to a past Jev answer in {project}"})

    if not budget_allows:
        return done({"status": "degraded", "source": "local-bm25", "needs_skill": False,
                     "skills": [], "requests": 0, "cost_usd": 0.0, "degraded": True,
                     "budget": True, "reason": budget_why,
                     "fallback_candidates": [s["name"] for s in bm25(turn, skills, top_k)]})

    if _COST["usd"] >= ceiling:
        # Spend ceiling for this process: stop asking Jev and say so. The keyword
        # hits ride along as candidates only — they are not load decisions.
        return done({"status": "degraded", "source": "local-bm25", "needs_skill": False,
                     "skills": [], "requests": 0, "cost_usd": 0.0, "degraded": True,
                     "reason": f"cost ceiling ${ceiling:.4f} reached",
                     "fallback_candidates": [s["name"] for s in bm25(turn, skills, top_k)]})

    before_cost, before_req = _COST["usd"], _REQUESTS["n"]

    def spent(payload: dict) -> dict:
        payload["requests"] = max(_REQUESTS["n"] - before_req, 0)
        payload["cost_usd"] = round(max(_COST["usd"] - before_cost, 0.0), 6)
        return payload

    def fail_open(exc: BaseException) -> dict:
        """Jev could not answer. BM25 still runs for information, but its scores are
        not Jev probabilities, so they are never promoted to a load decision."""
        if verbose:
            print(f"[jev unavailable: {exc}]", file=sys.stderr)
        return done(spent({"status": "fail_open", "source": "local-bm25",
                           "needs_skill": False, "skills": [], "degraded": True,
                           "error": str(exc)[:300],
                           "fallback_candidates": [s["name"] for s in bm25(turn, skills, top_k)]}))

    if adaptive and audit_row is None:
        pool = [s for s in skills if s["name"] in set(hot_names(project, _now()))]
        if pool and cascade_allowed(project):
            try:
                c_ranked, _ = stage1(turn[:MAX_TASK_CHARS], pool, budget)
                c_short = [(p, s) for p, s in c_ranked if p >= SHORTLIST_FLOOR][:FINALISTS]
                c_chosen: list = []
                c_judged: dict = {"needs_skill": 0.0, "matches": []}
                if c_short and c_ranked[0][0] >= prior_floor:     # one small batch: priors are comparable
                    c_left = max(MIN_STAGE2_SECONDS, budget - (time.time() - started))
                    c_judged = stage2(turn[:MAX_TASK_CHARS], c_short, c_left, need_threshold, match_threshold)
                    # An in-set answer must be convincing: a weak match here could beat a better
                    # skill outside the hot set, and learning it would pin the mistake.
                    if c_judged["matches"] and c_judged["matches"][0][0] >= CASCADE_ACCEPT:
                        c_chosen = select_helpful(c_judged["matches"], top_k, match_threshold, rel_floor)
            except Exception as exc:  # noqa: BLE001 - a failed cascade is neither hit nor miss
                if verbose:
                    print(f"[cascade skipped: {exc}]", file=sys.stderr)
            else:
                cascade_record(project, bool(c_chosen))
                if c_chosen:
                    cm = c_judged["matches"]
                    return settle(done(spent({
                        "status": "ok", "source": "jev", "needs_skill": True, "cascade": True,
                        "skills": [{"name": s["name"], "prob": round(p, 4), "path": s["path"],
                                    "description": s["description"]} for p, s in c_chosen],
                        "needs_skill_prob": round(c_judged["needs_skill"], 3),
                        "top_match_prob": round(cm[0][0], 4), "top_match_name": cm[0][1]["name"],
                        "best_prior": round(c_ranked[0][0], 3)})))

    try:
        if audit_row is None and ensemble_ok():
            # Both layouts at once: same latency as one pass. The second is a bonus, never a failure.
            with ThreadPoolExecutor(max_workers=2) as pool:
                second = pool.submit(stage1, turn[:MAX_TASK_CHARS], skills, budget, 1)
                ranked, _calls = stage1(turn[:MAX_TASK_CHARS], skills, budget)
                try:
                    ranked = merge_stage1(ranked, second.result()[0])
                except Exception as exc:  # noqa: BLE001
                    if verbose:
                        print(f"[ensemble pass skipped: {exc}]", file=sys.stderr)
        else:
            ranked, _calls = stage1(turn[:MAX_TASK_CHARS], skills, budget)
    except Exception as exc:  # noqa: BLE001 - transport errors and malformed replies
        # JevTimeout/RuntimeError mean "Jev could not answer"; a KeyError, TypeError
        # or ValueError here means the reply shape was wrong. Both are a fail-open
        # answer, never a traceback out of the CLI.
        return fail_open(exc)

    if os.environ.get("SKILLROUTE_DEBUG"):
        print("[stage1]", ", ".join(f"{s['name']}={p:.3f}" for p, s in ranked[:8]), file=sys.stderr)
    best_prior = ranked[0][0] if ranked else 0.0
    gate = ranked.gate if getattr(ranked, "gate", None) is not None else best_prior
    if getattr(ranked, "picks", None) is not None:
        shortlist = list(ranked.picks)
    else:
        shortlist = [(p, s) for p, s in ranked if p >= SHORTLIST_FLOOR][:FINALISTS]
    # A negative verdict is a real, expensive answer: cache it like a positive one.
    if not passes_gate(ranked, prior_floor):
        result = done(spent({"status": "ok", "source": "jev", "needs_skill": False, "skills": [],
                             "best_prior": round(best_prior, 3), "gate": round(gate, 3),
                             "best_prior_name": ranked[0][1]["name"] if ranked else None,
                             "reason": "no skill beat the gate floor"}))
        return settle(result)
    if not shortlist:
        result = done(spent({"status": "ok", "source": "jev", "needs_skill": False, "skills": [],
                             "best_prior": round(best_prior, 3),
                             "reason": "nothing above the shortlist floor"}))
        return settle(result)

    remaining = max(MIN_STAGE2_SECONDS, budget - (time.time() - started))
    try:
        judged = stage2(turn[:MAX_TASK_CHARS], shortlist, remaining, need_threshold, match_threshold)
    except JevTimeout as exc:
        # Stage 1 did its job: hand back its shortlist rather than nothing.
        shortlisted = [{"name": s["name"], "prob": round(p, 4), "path": s["path"],
                        "description": s["description"]}
                       for p, s in shortlist[:top_k]]
        return done(spent({"status": "degraded", "source": "jev",
                           "needs_skill": bool(shortlisted), "skills": shortlisted,
                           "best_prior": round(best_prior, 3), "degraded": True,
                           "reason": f"stage 2 timed out; stage-1 shortlist returned ({exc})"[:300]}))
    except Exception as exc:  # noqa: BLE001 - RuntimeError or a malformed reply
        # A malformed stage-2 reply (missing needs_skill, a non-numeric noul) degrades
        # to fail-open instead of raising KeyError/TypeError out of the CLI.
        return fail_open(exc)

    if os.environ.get("SKILLROUTE_DEBUG"):
        print(f"[stage2] needs={judged['needs_skill']:.3f}",
              ", ".join(f"{s['name']}={p:.3f}" for p, s in judged["matches"]), file=sys.stderr)
    matches = judged["matches"]
    chosen = [{"name": s["name"], "prob": round(p, 4), "path": s["path"], "description": s["description"]}
              for p, s in select_helpful(matches, top_k, match_threshold, rel_floor)]
    needs = bool(chosen)
    result = {"status": "ok", "source": "jev", "needs_skill": needs,
              "skills": chosen if needs else [],
              "needs_skill_prob": round(judged["needs_skill"], 3),
              "top_match_prob": round(matches[0][0], 4) if matches else 0.0,
              "top_match_name": matches[0][1]["name"] if matches else None,
              "best_prior": round(best_prior, 3), "gate": round(gate, 3)}
    return settle(done(spent(result)))


# ── suggestion (never loads) ─────────────────────────────────────────────────

def _one_line(description: str, limit: int = 120) -> str:
    text = " ".join((description or "").split())
    cut = text.find(". ")
    if 0 < cut < limit:
        text = text[:cut]
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text.rstrip(". ")


def suggestion_from(result: dict, skills: list[dict], floor: float = SUGGEST_FLOOR) -> dict:
    """Turn one routing result into {"suggestion"|null, "prob"} without loading anything.

    Same pipeline, same probabilities as a load; only the floor differs (0.30 vs 0.50).
    A turn the prior gate stopped has no stage-2 probability, so it gets no suggestion.
    """
    name = result.get("top_match_name")
    prob = float(result.get("top_match_prob") or 0.0)
    if not name and result.get("source") == "local-bm25" and result.get("skills"):
        name = result["skills"][0]["name"]
        prob = float(result["skills"][0]["prob"])
    if not name or prob < floor:
        return {"suggestion": None, "prob": round(prob, 4)}
    description = next((s["description"] for s in skills if s["name"] == name), "")
    return {"suggestion": f"{name} — {_one_line(description)}", "prob": round(prob, 4)}


def suggest(turn: str, skills: list[dict], floor: float = SUGGEST_FLOOR,
            log: bool = False, index_fp: str | None = None,
            scope: str | None = None, **route_kw) -> dict:
    """One suggestion and its probability, or null. Never loads a skill body.

    log=True appends one JSONL line to the suggestion log (WP6). The CLI --suggest
    path opts in; programmatic callers keep the default off — the MCP gateway's
    contract is zero disk writes. With log=False nothing is written.

    index_fp / scope are forwarded into route() so a *suggest* answer is cached and
    invalidated by the same index fingerprint and namespace as a load decision.
    """
    route_kw.pop("top_k", None)
    result = route(turn, skills, top_k=1, index_fp=index_fp, scope=scope, **route_kw)
    offer = suggestion_from(result, skills, floor)
    if log:
        _log_suggestion(turn, offer)
    return offer


# ── suggestion log (WP6: instrumentation only, never routing) ─────────────────

def _suggestion_log_path() -> Path:
    override = os.environ.get("SKILLROUTE_LOG_PATH", "").strip()
    return Path(override) if override else HOME / ".agents" / "suggestion-log.jsonl"


def _session_id() -> str:
    """Best available session tag: explicit override, then the known host env vars,
    then the generic CLI label. Never empty, never a secret."""
    for name in ("SKILLROUTE_SESSION", "CLAUDE_SESSION_ID", "PI_SESSION_ID"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return "cli"


def _log_suggestion(turn: str, offer: dict) -> None:
    """Append one JSONL line for one suggestion event. Fail-safe: a logging error
    must never break routing or suggestion, and the raw task text is never stored —
    only its sha256(task[:2000]) hash."""
    try:
        suggestion = offer.get("suggestion")
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "session": _session_id(),
            "task_hash": cache_key(turn),
            "suggested": suggestion.split(" — ")[0] if suggestion else None,
            "prob": round(float(offer.get("prob") or 0.0), 4),
            "accepted": None,
        }
        path = _suggestion_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001 - instrumentation never breaks routing
        if os.environ.get("SKILLROUTE_DEBUG"):
            print(f"[suggestion log skipped: {exc}]", file=sys.stderr)


def _suggest_stats() -> int:
    """Print summary statistics from the suggestion log. Missing or empty log:
    a clean zero-stats summary. Never raises."""
    path = _suggestion_log_path()
    entries: list[dict] = []
    malformed = 0
    if path.is_file():
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            print(f"warning: cannot read {path}: {exc}", file=sys.stderr)
            lines = []
        for line in lines:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                malformed += 1
                continue
            if isinstance(entry, dict):
                entries.append(entry)
            else:
                malformed += 1

    total = len(entries)
    named = [e for e in entries if e.get("suggested")]
    verdicts = [e["accepted"] for e in entries if isinstance(e.get("accepted"), bool)]
    accepted = sum(1 for v in verdicts if v is True)

    stamps: list[datetime] = []
    for e in entries:
        ts = e.get("ts")
        if not isinstance(ts, str):
            continue
        try:
            stamp = datetime.fromisoformat(ts)
        except ValueError:
            continue
        stamps.append(stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc))

    print(f"suggestion stats - {path}")
    print(f"  total suggestions:      {total}")
    print(f"  non-null suggestions:   {len(named)}")
    if verdicts:
        print(f"  acceptance rate:        {accepted * 100 / len(verdicts):.1f}% "
              f"({accepted}/{len(verdicts)})")
    else:
        print("  acceptance rate:        n/a (no entry has a boolean 'accepted')")
    if len(stamps) >= 2:
        span_hours = (max(stamps) - min(stamps)).total_seconds() / 3600.0
        if span_hours > 0:
            print(f"  suggestions per hour:  {len(stamps) / span_hours:.2f}")
        else:
            print("  suggestions per hour:  n/a (all timestamps in one instant)")
    else:
        print("  suggestions per hour:  n/a (need at least 2 timestamps)")

    counts: dict[str, int] = {}
    for e in named:
        name = str(e["suggested"])
        counts[name] = counts.get(name, 0) + 1
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    if top:
        print("  top suggestions:")
        for name, count in top:
            print(f"    {count:>4}  {name}")
    else:
        print("  top suggestions:      (none)")
    if malformed:
        print(f"  skipped {malformed} malformed line(s)")
    return 0


# ── output ───────────────────────────────────────────────────────────────────

def body_of(path: str, keep_front_matter: bool = False) -> str:
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    if not keep_front_matter:
        text = re.sub(r"^---\s*\n.*?\n---\s*\n", "", text, count=1, flags=re.S)
    return text.strip()


def references(path: str) -> list[str]:
    folder = Path(path).parent
    out = []
    for child in sorted(folder.rglob("*")):
        if child.is_file() and child.name != "SKILL.md" and not child.name.startswith("."):
            out.append(str(child.relative_to(folder)).replace("\\", "/"))
    return out[:20]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("turn", nargs="*", help="the task, in your own words")
    ap.add_argument("--index", default=str(INDEX))
    ap.add_argument("--top", type=int, default=3)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--load", action="store_true", help="print every selected SKILL.md body (ignored by --suggest)")
    ap.add_argument("--suggest", action="store_true",
                    help="suggest one skill and its probability; never loads "
                         "(with --eval: adds a would-suggest column)")
    ap.add_argument("--suggest-floor", type=float, default=SUGGEST_FLOOR)
    ap.add_argument("--suggest-stats", action="store_true",
                    help="print statistics from the suggestion log and exit (no task needed)")
    ap.add_argument("--no-cache", action="store_true", help="bypass both cache layers")
    ap.add_argument("--clear-cache", action="store_true",
                    help="delete the persistent cache rows (and the in-process cache) and exit")
    ap.add_argument("--local", action="store_true", help="skip Jev, use keyword fallback")
    ap.add_argument("--offline", action="store_true",
                    help="same as SKILLROUTE_OFFLINE=1: BM25 only, source local-bm25, no network")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--eval", help="jsonl file of {turn, expect:name} rows")
    ap.add_argument("--need-threshold", type=float, default=NEED_THRESHOLD)
    ap.add_argument("--match-threshold", type=float, default=MATCH_THRESHOLD)
    ap.add_argument("--prior-floor", type=float, default=PRIOR_FLOOR)
    ap.add_argument("--rel-floor", type=float, default=REL_FLOOR,
                    help="a secondary skill must score >= this fraction of the best match "
                         "(0 = every skill above the match threshold, up to --top)")
    args = ap.parse_args()

    # --offline is the command-line spelling of SKILLROUTE_OFFLINE=1: set the same
    # switch so routing takes the identical offline path (no separate logic).
    if args.offline:
        os.environ["SKILLROUTE_OFFLINE"] = "1"

    if args.clear_cache:
        # Clearing needs neither the index nor a task, and ignores the TTL.
        report = cache_clear()
        print(f"cleared {report['removed']} cache row(s) in {report['path']}")
        return 0

    if args.suggest_stats:
        # Stats read the log only — no index, no task, no network.
        return _suggest_stats()

    index = json.loads(Path(args.index).read_text(encoding="utf-8"))
    skills = index["skills"]
    index_fp = index_fingerprint(args.index, skills)

    if args.eval:
        rows = [json.loads(line) for line in Path(args.eval).read_text(encoding="utf-8").splitlines() if line.strip()]
        _REQUESTS["n"] = 0
        _COST["usd"] = 0.0
        # A labelled eval is a bounded, self-reporting batch: the live spend ceiling
        # would silently cut it in half mid-run and mix Jev rows with BM25 rows, so
        # it only applies here when it was set deliberately.
        if "SKILLROUTE_MAX_USD" in os.environ:
            ceiling = _env_float("SKILLROUTE_MAX_USD", DEFAULT_MAX_USD)
        else:
            ceiling = float("inf")
            print("[eval] cost ceiling lifted for this batch (set SKILLROUTE_MAX_USD to enforce one)",
                  file=sys.stderr)
        head = ORIGINAL_ROWS if len(rows) > ORIGINAL_ROWS else len(rows)
        # totals[0] is the frozen baseline head of the fixture, totals[1] every row.
        totals = [{"h1": 0, "h3": 0, "fl": 0, "fo": 0, "req": 0, "cost": 0.0} for _ in range(2)]
        fallbacks: list[tuple[int, str, str]] = []
        for i, row in enumerate(rows):
            requests_before, cost_before = _REQUESTS["n"], _COST["usd"]
            result = route(row["turn"], skills, top_k=3, use_jev=not args.local, verbose=args.verbose,
                           need_threshold=args.need_threshold, match_threshold=args.match_threshold,
                           prior_floor=args.prior_floor, max_usd=ceiling, rel_floor=args.rel_floor,
                           index_fp=index_fp,
                           use_cache=False)  # eval rows must never serve each other
            req = _REQUESTS["n"] - requests_before
            cost = _COST["usd"] - cost_before
            names = [s["name"] for s in result["skills"]]
            expect = row.get("expect")
            accepted = [expect] if isinstance(expect, str) else list(expect or [])
            if accepted:
                hits1 = bool(names[:1]) and names[0] in accepted
                hits3 = any(n in accepted for n in names)
                false_load = 0
                verdict = "PASS" if hits1 else "miss"
            else:
                hits1 = hits3 = False
                false_load = 1 if names else 0
                verdict = "PASS" if not names else "LOAD"
            fell_back = result.get("status") == "fail_open" or bool(result.get("degraded"))
            for bucket in ([totals[1]] + ([totals[0]] if i < head else [])):
                bucket["h1"] += 1 if hits1 else 0
                bucket["h3"] += 1 if hits3 else 0
                bucket["fl"] += false_load
                bucket["fo"] += 1 if fell_back else 0
                bucket["req"] += req
                bucket["cost"] += cost
            line = f"{verdict:<4} {row['turn'][:68]:<68} -> {', '.join(names) or '-'}"
            if result.get("status") == "fail_open":
                line += " [fail-open]"
            elif result.get("degraded"):
                line += " [degraded]"
            elif result.get("source") == "gate":
                line += " [gate]"
            elif result.get("source") == "local-bm25":
                line += " [bm25]"
            if fell_back:
                fallbacks.append((i + 1, row["turn"],
                                  result.get("error") or result.get("reason") or "degraded"))
            if args.suggest:
                offer = suggestion_from(result, skills, args.suggest_floor)
                if offer["suggestion"]:
                    line += f" | would-suggest {offer['suggestion'].split(' — ')[0]} {offer['prob']:.2f}"
                else:
                    line += " | would-suggest -"
            print(line)

        def summary(label: str, bucket: dict, count: int) -> str:
            pct1 = bucket["h1"] * 100 // max(count, 1)
            pct3 = bucket["h3"] * 100 // max(count, 1)
            tag = f" ({label})" if label else ""
            return (f"{count} turns{tag} | top-1 {bucket['h1']}/{count} ({pct1}%) | "
                    f"top-3 {bucket['h3']}/{count} ({pct3}%) | false loads {bucket['fl']} | "
                    f"fallback {bucket['fo']} | "
                    f"{bucket['req']} requests, ${bucket['cost']:.5f} upstream")

        print()
        if len(rows) > ORIGINAL_ROWS:
            print(summary("original", totals[0], head))
            print(summary("all", totals[1], len(rows)))
        else:
            print(summary("", totals[1], len(rows)))

        if fallbacks:
            print()
            print(f"GATE INVALID: {len(fallbacks)} row(s) got no Jev answer; these scores are not "
                  "a routing measurement:")
            for number, text, why in fallbacks:
                print(f"  row {number}: {text[:60]} -> {why[:120]}")
            return 3
        return 0

    turn = " ".join(args.turn).strip()
    if not turn:
        ap.error("give a task, e.g. skillroute.py \"fix blurry pixel art\"")

    _REQUESTS["n"] = 0
    _COST["usd"] = 0.0
    use_cache = not args.no_cache
    route_kw = dict(use_jev=not args.local, verbose=args.verbose,
                    need_threshold=args.need_threshold, match_threshold=args.match_threshold,
                    prior_floor=args.prior_floor, use_cache=use_cache, index_fp=index_fp,
                    rel_floor=args.rel_floor)

    if args.suggest:
        # The CLI suggest path is the instrumentation point: one log line, hash only.
        # (--eval --suggest uses suggestion_from directly and never logs.)
        print(json.dumps(suggest(turn, skills, floor=args.suggest_floor, log=True, **route_kw)))
        return 0

    result = route(turn, skills, top_k=args.top, **route_kw)

    if args.json:
        print(json.dumps(result, indent=1))
    else:
        flags = ""
        if result.get("cached"):
            flags += " cached"
        if result.get("degraded"):
            flags += " degraded"
        print(f"[{result['source']}] needs_skill={result['needs_skill']} "
              f"requests={result['requests']} {result['latency_ms']}ms{flags}")
        if result.get("error"):
            print(f"  jev: {result['error']}")
        if result.get("reason"):
            print(f"  reason: {result['reason']}")
        for s in result["skills"]:
            print(f"  {s['prob']:>6.3f}  {s['name']}")
            print(f"          {s['path']}")

    if args.load and result["skills"]:
        for s in result["skills"]:
            print("\n" + "=" * 78)
            print(f"# {s['name']}")
            print("=" * 78)
            print(body_of(s["path"]))
            refs = references(s["path"])
            if refs:
                print("\n# bundled files (read only if the body says to):")
                for ref in refs:
                    print(f"#   {Path(s['path']).parent / ref}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
