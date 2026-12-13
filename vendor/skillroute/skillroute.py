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
import copy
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
from datetime import datetime, timezone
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
FINALISTS = 5
SHORTLIST_FLOOR = 0.02
# The decision gate is the stage-1 prior, not a separate yes/no question: a skill that
# cannot beat its own batch's "none" option is not the answer, and a standalone
# "does this need a skill" question scores 0.33-0.41 on turns that plainly need one.
PRIOR_FLOOR = 0.40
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
            raise JevTimeout(f"{exc.__class__.__name__}: {exc}") from None
        raise RuntimeError(f"{exc.__class__.__name__}: {exc}") from None
    usage = payload.get("usage") or {}
    with _LOCK:
        _COST["usd"] += float((usage.get("cost_details") or {}).get("upstream_inference_cost") or 0.0)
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
            finally:
                conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        _cache_debug(f"[l2 clear skipped: {exc.__class__.__name__}: {exc}]")
        removed = 0
    return {"path": str(path), "removed": removed}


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


# ── Jev routing ──────────────────────────────────────────────────────────────

def stage1(turn: str, skills: list[dict], timeout: float) -> tuple[list[tuple[float, dict]], int]:
    starts = list(range(0, len(skills), BATCH))

    def batch(start: int) -> dict:
        group = skills[start:start + BATCH]
        options = {f"S{start + i}": f"{s['name']}: {s['description'][:DESC_CHARS]}"
                   for i, s in enumerate(group)}
        options["none"] = "No listed skill is a specialised procedure for this turn"
        return ask({"turn": turn}, {"pick": {"type": "choice", "instructions": PICK_INSTRUCTION,
                                             "criteria": options}}, timeout=timeout)

    replies: list[dict] = []
    with ThreadPoolExecutor(max_workers=min(WORKERS, len(starts))) as pool:
        for reply in pool.map(batch, starts):
            replies.append(reply)

    ranked: list[tuple[float, dict]] = []
    for start, reply in zip(starts, replies):
        probs = reply["pick"]["probabilities"]
        for key, prob in probs.items():
            if key == "none":
                continue
            idx = int(key[1:])
            if idx < len(skills):
                ranked.append((float(prob), skills[idx]))
    # Equal priors sort by name: dict/reply order must never decide the answer.
    ranked.sort(key=lambda pair: (-round(pair[0], 6), pair[1]["name"]))
    return ranked, len(starts)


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

    if use_cache:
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

    try:
        ranked, _calls = stage1(turn[:MAX_TASK_CHARS], skills, budget)
    except Exception as exc:  # noqa: BLE001 - transport errors and malformed replies
        # JevTimeout/RuntimeError mean "Jev could not answer"; a KeyError, TypeError
        # or ValueError here means the reply shape was wrong. Both are a fail-open
        # answer, never a traceback out of the CLI.
        return fail_open(exc)

    if os.environ.get("SKILLROUTE_DEBUG"):
        print("[stage1]", ", ".join(f"{s['name']}={p:.3f}" for p, s in ranked[:8]), file=sys.stderr)
    best_prior = ranked[0][0] if ranked else 0.0
    shortlist = [(p, s) for p, s in ranked if p >= SHORTLIST_FLOOR][:FINALISTS]
    # A negative verdict is a real, expensive answer: cache it like a positive one.
    if best_prior < prior_floor:
        result = done(spent({"status": "ok", "source": "jev", "needs_skill": False, "skills": [],
                             "best_prior": round(best_prior, 3),
                             "best_prior_name": ranked[0][1]["name"] if ranked else None,
                             "reason": "no skill beat the prior floor"}))
        if use_cache:
            remember(result)
        return result
    if not shortlist:
        result = done(spent({"status": "ok", "source": "jev", "needs_skill": False, "skills": [],
                             "best_prior": round(best_prior, 3),
                             "reason": "nothing above the shortlist floor"}))
        if use_cache:
            remember(result)
        return result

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
              "best_prior": round(best_prior, 3)}
    result = done(spent(result))
    if use_cache:
        remember(result)
    return result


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
