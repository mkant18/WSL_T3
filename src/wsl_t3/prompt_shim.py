"""Prompt Best-Practices Shim: Layer-1 deterministic YAML rules + Layer-2 Jev semantic classifier.

Runs as a fast pre-turn hook across Claude Code, Codex, Antigravity, Pi, and Hermes.
- Layer 0: trivial-turn & global opt-out short-circuit (0 tokens, <1 ms).
- Layer 1: editable YAML regex/phrase rules (0 tokens, <15 ms).
- Layer 2: Jev single-round-trip `noul` semantic classifier (fallback by default, or augment),
  with L2 SQLite caching, tight timeout/spend guardrails, and strict fail-open behavior.
- Contradiction filter: per-practice opt_out_patterns strip contradicted practices locally,
  plus model-level override framing ensures explicit user intent always wins.
"""
from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import yaml

from . import tokens as tokmod

ROOT = Path(os.environ.get("WSL_T3_HOME") or Path(__file__).resolve().parents[2])
DEFAULT_RULES_PATH = ROOT / "harness" / "prompt_practices.yaml"
DEFAULT_CACHE_PATH = Path.home() / ".agents" / "cache" / "prompt-shim-cache.sqlite3"
DEFAULT_AUTH_PATH = Path.home() / ".pi" / "agent" / "auth.json"
DEFAULT_JEV_ENDPOINT = "https://openrouter.ai/api/alpha/decisions"
DEFAULT_JEV_MODEL = "~typesafe/jev-latest"
MAX_PROMPT_CHARS = 2000
L2_MAX_ROWS = 2000
PONYTAIL_ID = "ponytail_default"
PONYTAIL_LEVELS = ("full", "lite", "ultra", "off")

_COST_LOCK = threading.Lock()
_PROCESS_COST = {"usd": 0.0}

# Trivial acknowledgements & short greetings (zero requests, zero injected tokens).
_ACK = frozenset("""
yes yeah yep yup no nope nah ok okay k sure certainly definitely absolutely thanks ta cheers
cool nice great perfect lovely brilliant awesome excellent gotcha understood right correct
exactly agreed fine good indeed alright please nvm hi hey hello yo hiya morning afternoon
evening night bye later cya lol haha hmm hm huh oh ah sorry np works worked working ready
done thats its and but so well then too also stop wait continue proceed next onward onwards go
""".split())

_PHRASES = frozenset(
    tuple(w for w in re.split(r"[\W_]+", p) if w)
    for p in (
        "go ahead", "please do", "got it", "thank you", "thanks again", "never mind",
        "no worries", "no problem", "of course", "all done", "all set", "all good",
        "all right", "my bad", "hold on", "that worked", "it worked", "looks good",
        "ship it", "carry on", "keep going", "go on", "continue please",
    )
)
_LONGEST_PHRASE = max(len(p) for p in _PHRASES)


def rules_path(cfg: dict | None = None) -> Path:
    env = os.environ.get("WSL_T3_SHIM_RULES")
    if env:
        return Path(env).expanduser()
    if cfg and cfg.get("paths", {}).get("prompt_practices"):
        return Path(cfg["paths"]["prompt_practices"])
    return DEFAULT_RULES_PATH


def cache_path() -> Path:
    env = os.environ.get("WSL_T3_SHIM_CACHE_PATH")
    return Path(env).expanduser() if env else DEFAULT_CACHE_PATH


def _offline() -> bool:
    for var in ("WSL_T3_SHIM_OFFLINE", "SKILLROUTE_OFFLINE"):
        v = os.environ.get(var, "").strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
    return False


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


_FENCE_RE = re.compile(r"(`{3,})[\s\S]*?\1")
_STACK_TRACE_RE = re.compile(
    r"Traceback \(most recent call last\):|File \"[^\"]+\", line \d+|\b\w+(?:Error|Exception):"
)


def extract_features(prompt: str, cwd: str | None = None) -> dict[str, Any]:
    """Cheap structural features for Layer 1. Fenced code is split out so pasted logs or snippets never match prose rules."""
    text = prompt or ""
    prose_text = _FENCE_RE.sub(" ", text)
    return {
        "prose_text": prose_text,
        "code_text": "\n".join(m.group(0) for m in _FENCE_RE.finditer(text)),
        "has_stack_trace": bool(_STACK_TRACE_RE.search(text)),
        "starts_with_slash": prose_text.lstrip().startswith("/"),
        "cwd": cwd or "",
    }


def dedupe_hints(hints: Any) -> list[str]:
    """Ordered, de-duplicated, non-empty skill name hints."""
    out: list[str] = []
    for h in hints or []:
        h = str(h).strip()
        if h and h not in out:
            out.append(h)
    return out


_SKILL_DIRS = (".agents/skills", ".claude/skills", ".codex/skills", ".pi/agent/skills", ".hermes/skills/productivity")


def only_installed(hints: list[str]) -> list[str]:
    """Drop hints naming skills that no host has installed. Fails open (keeps all) when no skill dir is readable."""
    if os.environ.get("WSL_T3_SHIM_ALL_HINTS"):
        return list(hints)
    have: set[str] = set()
    readable = False
    for d in _SKILL_DIRS:
        try:
            have.update(p.name for p in (Path.home() / d).iterdir())
            readable = True
        except OSError:
            continue
    return [h for h in hints if h in have] if readable else list(hints)


def _compile_list(patterns: list[str] | None, label: str) -> list[re.Pattern]:
    out = []
    for p in patterns or []:
        try:
            out.append(re.compile(p, re.I))
        except re.error as e:
            raise ValueError(f"invalid regex in {label}: {p!r} ({e})") from e
    return out


def load_rules(path: Path | None = None) -> dict[str, Any]:
    """Load, validate, and compile harness/prompt_practices.yaml."""
    p = Path(path) if path else rules_path()
    raw_text = p.read_text(encoding="utf-8")
    data = yaml.safe_load(raw_text)
    if not isinstance(data, dict):
        raise ValueError(f"{p}: expected YAML mapping at root")
    settings = data.get("settings") or {}
    if not isinstance(settings, dict):
        raise ValueError(f"{p}: 'settings' must be a mapping")
    jev = settings.get("jev") or {}
    if not isinstance(jev, dict):
        raise ValueError(f"{p}: 'settings.jev' must be a mapping")
    practices_raw = data.get("practices") or {}
    intents_raw = data.get("intents") or {}
    if not isinstance(practices_raw, dict) or not isinstance(intents_raw, dict):
        raise ValueError(f"{p}: 'practices' and 'intents' must be mappings")

    practices: dict[str, dict[str, Any]] = {}
    for pid, spec in practices_raw.items():
        if not isinstance(spec, dict):
            raise ValueError(f"{p}: practice {pid!r} must be a mapping")
        levels = spec.get("levels") or {}
        if not isinstance(levels, dict) or any(str(k) not in PONYTAIL_LEVELS or not isinstance(v, str) for k, v in levels.items()):
            raise ValueError(f"{p}: practice {pid!r} 'levels' must map {PONYTAIL_LEVELS} to instruction strings")
        practices[pid] = {
            "id": pid,
            "enabled": bool(spec.get("enabled", True)),
            "priority": int(spec.get("priority", 50)),
            "title": str(spec.get("title") or pid),
            "instruction": str(spec.get("instruction") or "").strip(),
            "opt_out_re": _compile_list(spec.get("opt_out_patterns"), f"practices.{pid}.opt_out_patterns"),
            "opt_out_patterns": list(spec.get("opt_out_patterns") or []),
            "cwd_re": _compile_list(spec.get("cwd_patterns"), f"practices.{pid}.cwd_patterns"),
            "always_on": bool(spec.get("always_on", False)),
            "levels": {str(k): " ".join(v.split()) for k, v in levels.items()},
        }

    intents: dict[str, dict[str, Any]] = {}
    for iid, spec in intents_raw.items():
        if not isinstance(spec, dict):
            raise ValueError(f"{p}: intent {iid!r} must be a mapping")
        pids = list(spec.get("practices") or [])
        hints = spec.get("skill_hints") or []
        if not isinstance(hints, list) or not all(isinstance(h, str) for h in hints):
            raise ValueError(f"{p}: intent {iid!r} 'skill_hints' must be a list of strings")
        unknown = [pid for pid in pids if pid not in practices]
        if unknown:
            raise ValueError(f"{p}: intent {iid!r} references unknown practice(s): {unknown}")
        intents[iid] = {
            "id": iid,
            "enabled": bool(spec.get("enabled", True)),
            "description": str(spec.get("description") or iid).strip(),
            "match_re": _compile_list(spec.get("match_patterns"), f"intents.{iid}.match_patterns"),
            "exclude_re": _compile_list(spec.get("exclude_patterns"), f"intents.{iid}.exclude_patterns"),
            "match_code": bool(spec.get("match_code", False)),
            "stack_trace_re": _compile_list(spec.get("stack_trace_patterns"), f"intents.{iid}.stack_trace_patterns"),
            "practices": pids,
            "skill_hints": dedupe_hints(hints),
        }

    return {
        "path": str(p),
        "hash": hashlib.sha256(raw_text.encode("utf-8")).hexdigest()[:16],
        "max_injected_tokens": int(settings.get("max_injected_tokens", 350)),
        "session_cooldown_turns": int(settings.get("session_cooldown_turns", 25)),
        "global_opt_out_re": _compile_list(settings.get("global_opt_out_patterns"), "settings.global_opt_out_patterns"),
        "jev": {
            "enabled": bool(jev.get("enabled", True)),
            "mode": str(jev.get("mode", "fallback")).lower(),
            "threshold": float(jev.get("threshold", 0.55)),
            "timeout_ms": float(jev.get("timeout_ms", 1200)),
            "max_usd": float(jev.get("max_usd", 0.02)),
            "cache_ttl_sec": float(jev.get("cache_ttl_sec", 7200)),
        },
        "practices": practices,
        "intents": intents,
    }


def looks_trivial(prompt: str) -> bool:
    """True when prompt is empty, punctuation-only, or a short acknowledgement/greeting."""
    text = (prompt or "").strip()
    if not text or not any(c.isalnum() for c in text):
        return True
    if "?" in text or "\uff1f" in text or text.startswith("/"):
        return False
    words = [w for w in re.split(r"[\W_]+", text.lower()) if w]
    if not words or len(words) > 6:
        return False
    pos = 0
    while pos < len(words):
        for size in range(min(_LONGEST_PHRASE, len(words) - pos), 1, -1):
            if tuple(words[pos:pos + size]) in _PHRASES:
                pos += size
                break
        else:
            if words[pos] not in _ACK:
                return False
            pos += 1
    return True


def is_opted_out_globally(prompt: str, rules: dict[str, Any]) -> bool:
    return any(rx.search(prompt) for rx in rules["global_opt_out_re"])


def match_deterministic(prompt: str, rules: dict[str, Any], *, cwd: str | None = None) -> list[str]:
    """Layer 1: return enabled intent IDs whose match_patterns hit and exclude_patterns do not.

    Patterns run against fenced-code-stripped prose unless the intent sets match_code: true. A stack trace in the
    prompt also lets an intent's stack_trace_patterns match prose (for structural fix_bug-style assists)."""
    feats = extract_features(prompt, cwd)
    # Prose whitespace is semantically interchangeable. Canonicalize once so
    # optional article/word patterns cannot repeatedly backtrack over huge runs.
    # Keep line boundaries and opt-in raw code matching unchanged.
    prose = re.sub(r"[ \t]+", " ", feats["prose_text"])
    hits: list[str] = []
    for iid, intent in rules["intents"].items():
        if not intent["enabled"]:
            continue
        if iid == "security_shipping":
            from .security_review import lifecycle
            if not lifecycle(prose)["full_review_required"]:
                continue
        scope = prompt if intent.get("match_code") else prose
        trace = feats["has_stack_trace"] and any(rx.search(prose) for rx in intent.get("stack_trace_re", []))
        if not (trace or any(rx.search(scope) for rx in intent["match_re"])):
            continue
        if any(rx.search(scope) for rx in intent["exclude_re"]):
            continue
        hits.append(iid)
    return hits


# ── Layer 2: Jev semantic classification + L2 SQLite cache ───────────────────

def jev_api_key() -> str | None:
    key = os.environ.get("JEV_API_KEY") or os.environ.get("OPENROUTER_API_KEY")
    if key and key.strip():
        return key.strip()
    auth_file = Path(os.environ.get("WSL_T3_SHIM_AUTH_PATH") or DEFAULT_AUTH_PATH).expanduser()
    try:
        if auth_file.is_file():
            data = json.loads(auth_file.read_text(encoding="utf-8"))
            for section in ("openrouter", "jev"):
                entry = data.get(section)
                if isinstance(entry, dict):
                    k = entry.get("access") or entry.get("key") or entry.get("apiKey") or entry.get("api_key")
                    if isinstance(k, str) and k.strip():
                        return k.strip()
    except (OSError, ValueError, TypeError):
        pass
    return None


def _l2_key(rules_hash: str, prompt: str) -> str:
    clipped = (prompt or "").strip()[:MAX_PROMPT_CHARS]
    return hashlib.sha256(f"{rules_hash}\n{clipped}".encode("utf-8")).hexdigest()


def _l2_open(write: bool = False) -> sqlite3.Connection | None:
    p = cache_path()
    try:
        if write:
            p.parent.mkdir(parents=True, exist_ok=True)
        elif not p.is_file():
            return None
        conn = sqlite3.connect(str(p), timeout=1.0)
        conn.execute("PRAGMA busy_timeout = 1000")
        if write:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS shim_cache ("
                "key TEXT PRIMARY KEY, probs_json TEXT NOT NULL, ts REAL NOT NULL)"
            )
        return conn
    except (sqlite3.Error, OSError):
        return None


def _l2_get(key: str, ttl_sec: float) -> dict[str, float] | None:
    if ttl_sec <= 0:
        return None
    conn = _l2_open(write=False)
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT probs_json, ts FROM shim_cache WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        probs_json, ts = row
        if time.time() - float(ts) > ttl_sec:
            return None
        parsed = json.loads(probs_json)
        return {str(k): float(v) for k, v in parsed.items()} if isinstance(parsed, dict) else None
    except (sqlite3.Error, ValueError, TypeError):
        return None
    finally:
        conn.close()


def _l2_put(key: str, probs: dict[str, float], ttl_sec: float) -> None:
    if ttl_sec <= 0:
        return
    conn = _l2_open(write=True)
    if conn is None:
        return
    try:
        now = time.time()
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO shim_cache(key, probs_json, ts) VALUES (?, ?, ?)",
                (key, json.dumps(probs), now),
            )
            conn.execute("DELETE FROM shim_cache WHERE ts < ?", (now - ttl_sec,))
            count = conn.execute("SELECT COUNT(*) FROM shim_cache").fetchone()[0]
            if count > L2_MAX_ROWS:
                conn.execute(
                    "DELETE FROM shim_cache WHERE key IN ("
                    "SELECT key FROM shim_cache ORDER BY ts ASC LIMIT ?)",
                    (count - L2_MAX_ROWS,),
                )
    except (sqlite3.Error, OSError):
        pass
    finally:
        conn.close()


def clear_cache() -> dict[str, Any]:
    p = cache_path()
    if not p.is_file():
        return {"path": str(p), "removed": 0}
    conn = _l2_open(write=True)
    if conn is None:
        return {"path": str(p), "removed": 0}
    try:
        with conn:
            removed = int(conn.execute("SELECT COUNT(*) FROM shim_cache").fetchone()[0])
            conn.execute("DELETE FROM shim_cache")
        return {"path": str(p), "removed": removed}
    except sqlite3.Error:
        return {"path": str(p), "removed": 0}
    finally:
        conn.close()


def cache_stats() -> dict[str, Any]:
    p = cache_path()
    if not p.is_file():
        return {"path": str(p), "rows": 0}
    conn = _l2_open(write=False)
    if conn is None:
        return {"path": str(p), "rows": 0}
    try:
        rows = int(conn.execute("SELECT COUNT(*) FROM shim_cache").fetchone()[0])
        return {"path": str(p), "rows": rows}
    except sqlite3.Error:
        return {"path": str(p), "rows": 0}
    finally:
        conn.close()


# ── Shared monthly Jev budget (same ledger and rules as vendor/skillroute) ───
# Every hook is a fresh process, so the per-process max_usd above cannot cap spend. This ledger
# (JEV_BUDGET_PATH, default ~/.agents/cache/jev-budget.sqlite3) is shared with skillroute: a hard
# cap of JEV_MONTHLY_USD (default $3.00) minus a small reserve, plus daily pacing so the cap is
# never reached early. An unreadable ledger fails closed (no Jev call; the rules still run).

JEV_MONTHLY_USD = 3.0
JEV_BUDGET_RESERVE = 0.01
JEV_EST_REQUEST_USD = 0.0003
_BUDGET_SCHEMA = ("CREATE TABLE IF NOT EXISTS spend (day TEXT NOT NULL, source TEXT NOT NULL, "
                  "usd REAL NOT NULL DEFAULT 0, requests INTEGER NOT NULL DEFAULT 0, "
                  "PRIMARY KEY (day, source))")


def budget_path() -> Path:
    env = os.environ.get("JEV_BUDGET_PATH")
    if env:
        return Path(env).expanduser()
    shim_env = os.environ.get("WSL_T3_SHIM_CACHE_PATH")
    if shim_env:
        return Path(shim_env).expanduser().with_name("jev-budget.sqlite3")
    return Path.home() / ".agents" / "cache" / "jev-budget.sqlite3"


def budget_record(usd: float, now: float | None = None) -> None:
    now = time.time() if now is None else now
    try:
        p = budget_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p), timeout=1.0)
        try:
            conn.execute("PRAGMA busy_timeout = 1000")
            conn.execute(_BUDGET_SCHEMA)
            conn.execute("INSERT INTO spend (day, source, usd, requests) VALUES (?, 'prompt-shim', ?, 1) "
                         "ON CONFLICT(day, source) DO UPDATE SET usd = usd + excluded.usd, requests = requests + 1",
                         (time.strftime("%Y-%m-%d", time.localtime(now)), max(float(usd), 0.0)))
            conn.commit()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        pass


def budget_ok(now: float | None = None) -> tuple[bool, str]:
    """(True, "") when a Jev request may be sent. Pacing: today's spend stays under remaining / days left."""
    now = time.time() if now is None else now
    try:
        cap = _env_float("JEV_MONTHLY_USD", JEV_MONTHLY_USD)
        local = time.localtime(now)
        day = time.strftime("%Y-%m-%d", local)
        spent = today = 0.0
        p = budget_path()
        if p.exists():
            conn = sqlite3.connect(str(p), timeout=1.0)
            try:
                conn.execute("PRAGMA busy_timeout = 1000")
                try:
                    rows = conn.execute("SELECT day, usd FROM spend WHERE day LIKE ?", (day[:7] + "-%",)).fetchall()
                except sqlite3.OperationalError:
                    rows = []
            finally:
                conn.close()
            for d, usd in rows:
                spent += usd
                if d == day:
                    today += usd
        usable = max(cap - JEV_BUDGET_RESERVE, 0.0)
        if spent >= usable:
            return False, "monthly_budget"
        if os.environ.get("JEV_PACING", "1").strip() != "0":
            days_left = max(calendar.monthrange(local.tm_year, local.tm_mon)[1] - local.tm_mday + 1, 1)
            if today >= max(usable - (spent - today), 0.0) / days_left:
                return False, "daily_budget_pace"
        return True, ""
    except (sqlite3.Error, OSError, ValueError):
        return False, "budget_ledger_unreadable"


def _jev_request(prompt: str, intents: dict[str, dict[str, Any]], timeout_sec: float, api_key: str) -> tuple[dict[str, float], float]:
    """Single batched Jev `noul` request classifying all enabled intents at once."""
    endpoint = os.environ.get("JEV_ENDPOINT", DEFAULT_JEV_ENDPOINT)
    model = os.environ.get("JEV_MODEL", DEFAULT_JEV_MODEL)
    questions = {
        iid: {
            "type": "noul",
            "instructions": f"Does this user prompt match the intent '{iid}'?",
            "criteria": {
                "true": intent["description"],
                "false": f"The user prompt is not asking for {iid}.",
            },
        }
        for iid, intent in intents.items()
        if intent["enabled"]
    }
    body = json.dumps({
        "model": model,
        "state": {"prompt": (prompt or "").strip()[:MAX_PROMPT_CHARS]},
        "questions": questions,
    }).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=max(0.1, timeout_sec)) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    # Jev returns {"answers": {iid: {"probabilities": {"true": p}}}}; also accept "decisions" or top-level
    answers = data.get("answers") if isinstance(data.get("answers"), dict) else (
        data.get("decisions") if isinstance(data.get("decisions"), dict) else data
    )
    probs: dict[str, float] = {}
    for iid in questions:
        ans = answers.get(iid) if isinstance(answers, dict) else None
        if isinstance(ans, dict):
            if "noul" in ans and isinstance(ans["noul"], (int, float)):
                probs[iid] = float(ans["noul"])
            else:
                p_map = ans.get("probabilities") if isinstance(ans.get("probabilities"), dict) else ans
                if "true" in p_map:
                    probs[iid] = float(p_map["true"])
    cost = 0.0
    usage = data.get("usage")
    if isinstance(usage, dict):
        cd = usage.get("cost_details")
        if isinstance(cd, dict) and isinstance(cd.get("upstream_inference_cost"), (int, float)):
            cost = float(cd["upstream_inference_cost"])
        elif isinstance(usage.get("cost"), (int, float)):
            cost = float(usage["cost"])
    return probs, cost


def classify_jev(
    prompt: str,
    rules: dict[str, Any],
    *,
    offline: bool = False,
    no_cache: bool = False,
) -> dict[str, Any]:
    """Layer 2: Jev semantic classification with L2 cache, spend cap, and strict fail-open."""
    jev_cfg = rules["jev"]
    threshold = float(jev_cfg["threshold"])
    ttl_sec = _env_float("WSL_T3_SHIM_CACHE_TTL", float(jev_cfg["cache_ttl_sec"]))
    timeout_ms = _env_float("WSL_T3_SHIM_TIMEOUT_MS", float(jev_cfg["timeout_ms"]))
    max_usd = _env_float("WSL_T3_SHIM_MAX_USD", float(jev_cfg["max_usd"]))

    if offline or _offline() or not jev_cfg["enabled"]:
        return {"intents": [], "probs": {}, "cache": "bypass", "degraded": False, "called": False, "reason": "offline_or_disabled"}

    enabled_intents = {k: v for k, v in rules["intents"].items() if v["enabled"]}
    if not enabled_intents:
        return {"intents": [], "probs": {}, "cache": "bypass", "degraded": False, "called": False, "reason": "no_intents"}

    ckey = _l2_key(rules["hash"], prompt)
    if not no_cache:
        cached = _l2_get(ckey, ttl_sec)
        if cached is not None:
            matched = [iid for iid, p in sorted(cached.items(), key=lambda kv: (-kv[1], kv[0])) if iid in enabled_intents and p >= threshold]
            return {"intents": matched, "probs": cached, "cache": "hit", "degraded": False, "called": False, "reason": "cache_hit"}

    with _COST_LOCK:
        if _PROCESS_COST["usd"] >= max_usd:
            return {"intents": [], "probs": {}, "cache": "miss", "degraded": True, "called": False, "reason": "spend_cap"}

    api_key = jev_api_key()
    if not api_key:
        return {"intents": [], "probs": {}, "cache": "miss", "degraded": True, "called": False, "reason": "no_api_key"}

    allowed, why = budget_ok()
    if not allowed:
        return {"intents": [], "probs": {}, "cache": "miss", "degraded": True, "called": False, "reason": why}

    try:
        probs, cost = _jev_request(prompt, enabled_intents, timeout_ms / 1000.0, api_key)
    except Exception as exc:  # fail-open: never block a user prompt
        if isinstance(exc, (TimeoutError, OSError)) and not isinstance(exc, urllib.error.HTTPError):
            budget_record(JEV_EST_REQUEST_USD)   # a timed-out request was probably still billed
        return {
            "intents": [],
            "probs": {},
            "cache": "miss",
            "degraded": True,
            "called": True,
            "reason": f"error:{exc.__class__.__name__}",
        }

    with _COST_LOCK:
        _PROCESS_COST["usd"] += cost
    budget_record(cost if cost > 0 else JEV_EST_REQUEST_USD)

    if not no_cache and probs:
        _l2_put(ckey, probs, ttl_sec)

    matched = [iid for iid, p in sorted(probs.items(), key=lambda kv: (-kv[1], kv[0])) if iid in enabled_intents and p >= threshold]
    return {"intents": matched, "probs": probs, "cache": "miss", "degraded": False, "called": True, "reason": "ok", "cost_usd": cost}


# ── Session dedup: inject once per session, re-inject on change or cooldown ──

def _session_open(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=1.0)
    conn.execute("PRAGMA busy_timeout = 1000")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS shim_sessions ("
        "session_id TEXT PRIMARY KEY, intents_json TEXT, turn_count INTEGER, last_inject_turn INTEGER, ts REAL, "
        "ponytail_level TEXT NOT NULL DEFAULT 'full')"
    )
    # Existing state DBs predate ponytail_level: add the column in place, tolerating a concurrent migrator.
    if "ponytail_level" not in {row[1] for row in conn.execute("PRAGMA table_info(shim_sessions)")}:
        try:
            conn.execute("ALTER TABLE shim_sessions ADD COLUMN ponytail_level TEXT NOT NULL DEFAULT 'full'")
            conn.commit()
        except sqlite3.OperationalError:
            if "ponytail_level" not in {row[1] for row in conn.execute("PRAGMA table_info(shim_sessions)")}:
                raise
    return conn


# A control is a directive only when it opens a line/sentence (optionally after "please", "then", "back to", ...)
# and, for the bare-word forms, stands alone (end of line/sentence or followed by please/then/...). Questions and
# mentions inside other sentences ("How do I leave normal mode?") therefore never flip the session level.
_PONYTAIL_DIRECTIVE_PREFIX = (
    r"(?:^|[\n.!?;,:]\s*|\b(?:please|then|and|back\s+to|go\s+back\s+to|switch\s+to|return\s+to)\s+)"
)
_PONYTAIL_DIRECTIVE_TRAILER = r"(?=\s*(?:(?:please|now|again|thanks)\b|then\b|[.!,;]|$))"
_PONYTAIL_CONTROL_RE = re.compile(
    _PONYTAIL_DIRECTIVE_PREFIX
    + r"(?:/ponytail\s+(?P<level>full|lite|ultra|off)\b"
    + r"|(?P<stop>(?:stop\s+ponytail|normal\s+mode)\b)" + _PONYTAIL_DIRECTIVE_TRAILER + ")",
    re.I | re.M,
)


def detect_ponytail_control(prompt: str) -> str | None:
    """Inline session control in prose (fenced code ignored): `/ponytail full|lite|ultra|off`, `stop ponytail`,
    `normal mode` (= off), case-insensitive. The last control in the prompt wins; None when there is none."""
    level: str | None = None
    for m in _PONYTAIL_CONTROL_RE.finditer(extract_features(prompt)["prose_text"]):
        level = m.group("level").lower() if m.group("level") else "off"
    return level


def _session_ponytail(session_id: str, new_level: str | None = None, *, db_path: Path | None = None) -> str:
    """Session-scoped ponytail level. Persists `new_level` when given, else reads the stored one (default `full`).
    Fail-open: any SQLite error yields `new_level` or `full`."""
    fallback = new_level if new_level in PONYTAIL_LEVELS else "full"
    if not session_id:
        return fallback
    try:
        conn = _session_open(Path(db_path) if db_path else cache_path())
    except (sqlite3.Error, OSError):
        return fallback
    try:
        with conn:
            if new_level in PONYTAIL_LEVELS:
                conn.execute(
                    "INSERT INTO shim_sessions(session_id, intents_json, turn_count, last_inject_turn, ts, ponytail_level) "
                    "VALUES (?, '[]', 0, 0, ?, ?) ON CONFLICT(session_id) DO UPDATE SET "
                    "ponytail_level = excluded.ponytail_level, ts = excluded.ts",
                    (session_id, time.time(), new_level),
                )
                return new_level
            row = conn.execute("SELECT ponytail_level FROM shim_sessions WHERE session_id = ?", (session_id,)).fetchone()
            return row[0] if row and row[0] in PONYTAIL_LEVELS else "full"
    except sqlite3.Error:
        return fallback
    finally:
        conn.close()


def _session_should_inject(session_id: str, intents: list[str], cooldown_turns: int, *, db_path: Path | None = None) -> bool:
    """True when the practices block should be injected this turn. Fail-open: any SQLite error injects."""
    if not session_id or not intents:
        return True
    wanted = sorted(set(intents))
    try:
        conn = _session_open(Path(db_path) if db_path else cache_path())
    except (sqlite3.Error, OSError):
        return True
    try:
        with conn:
            row = conn.execute(
                "SELECT intents_json, turn_count, last_inject_turn FROM shim_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            turn = (int(row[1]) if row else 0) + 1
            now = time.time()
            if row and sorted(set(json.loads(row[0]))) == wanted and (turn - int(row[2])) < cooldown_turns:
                conn.execute(
                    "UPDATE shim_sessions SET turn_count = ?, ts = ? WHERE session_id = ?", (turn, now, session_id)
                )
                return False
            conn.execute(
                "INSERT INTO shim_sessions(session_id, intents_json, turn_count, last_inject_turn, ts) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET intents_json = excluded.intents_json, "
                "turn_count = excluded.turn_count, last_inject_turn = excluded.last_inject_turn, ts = excluded.ts",
                (session_id, json.dumps(wanted), turn, turn, now),
            )
            return True
    except (sqlite3.Error, ValueError, TypeError):
        return True
    finally:
        conn.close()


# ── Contradiction filtering, rendering, and evaluation ───────────────────────

def filter_opt_outs(prompt: str, practice_ids: list[str], rules: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Deduplicate practices and strip any practice contradicted by opt_out_patterns."""
    seen: set[str] = set()
    active: list[dict[str, Any]] = []
    suppressed: list[str] = []
    for pid in practice_ids:
        if pid in seen:
            continue
        seen.add(pid)
        prac = rules["practices"].get(pid)
        if not prac or not prac["enabled"]:
            continue
        if any(rx.search(prompt) for rx in prac["opt_out_re"]):
            suppressed.append(pid)
        else:
            active.append(prac)
    return active, suppressed


def practice_for_level(practice: dict[str, Any], level: str) -> dict[str, Any]:
    """`ponytail_default` with its level-specific instruction (when it declares `levels`); any other practice unchanged."""
    variant = (practice.get("levels") or {}).get(level) if practice.get("id") == PONYTAIL_ID else None
    return dict(practice, instruction=variant) if variant else practice


def _render_block(intents: list[str], practices: list[dict[str, Any]], skill_hints: list[str] | tuple[str, ...] = ()) -> str:
    """Render the <prompt-best-practices> block for exactly these practices, in the given order.

    Skill hints (names only, never skill bodies) render as one compact `Relevant skills: ...` line after the practices."""
    titles = ", ".join(p["title"] for p in practices)
    header = (
        "<prompt-best-practices>\n"
        + (f"Matched intents: {', '.join(intents)}.\n" if intents else "")
        + f"Auto-apply these defaults unless the user's prompt contradicts one (user intent always wins). "
        f"Begin your reply with one concise line: `Active practices: {titles}`.\n"
    )
    footer = "</prompt-best-practices>"
    lines = [f"- {p['title']}: {p['instruction']}" for p in practices]
    hints = dedupe_hints(skill_hints)
    if hints:
        lines.append(f"Relevant skills: {', '.join(hints)}")
    return header + "\n".join(lines) + "\n" + footer


def pack_practices(
    intents: list[str], active_practices: list[dict[str, Any]], max_tokens: int, skill_hints: list[str] | tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    """Priority-ordered whole-practice packing.

    Practices are tried in (-priority, original order) order; each is kept whole only if the rendered block still
    fits max_tokens (skill hints count toward the budget). A practice that does not fit is dropped entirely, never cut mid-sentence. Kept practices are
    returned in their original order so intent YAML ordering stays stable.
    """
    order = sorted(range(len(active_practices)), key=lambda i: -int(active_practices[i].get("priority", 50)))
    kept: set[int] = set()
    for idx in order:
        candidate = [p for i, p in enumerate(active_practices) if i in kept or i == idx]
        if tokmod.count(_render_block(intents, candidate, skill_hints)) <= max_tokens:
            kept.add(idx)
    return [p for i, p in enumerate(active_practices) if i in kept]


def render_injection(
    intents: list[str], active_practices: list[dict[str, Any]], max_tokens: int, skill_hints: list[str] | tuple[str, ...] = ()
) -> str:
    """Render the concise <prompt-best-practices> block: whole practices only, priority-packed into max_tokens."""
    chosen = pack_practices(intents, active_practices, max_tokens, skill_hints)
    return _render_block(intents, chosen, skill_hints) if chosen else ""


def evaluate(
    prompt: str,
    rules: dict[str, Any] | None = None,
    *,
    offline: bool = False,
    mode_override: str | None = None,
    no_cache: bool = False,
    cwd: str | None = None,
    ponytail_level: str | None = None,
) -> dict[str, Any]:
    """Run the full Layer 0 -> Layer 1 -> Layer 2 -> Contradiction Filter -> Render pipeline.

    `always_on` practices fire on every prompt that passes Layer 0, even with no intent match. `ponytail_level`
    (full|lite|ultra|off, default full) picks the `ponytail_default` wording or suppresses it when off."""
    level = ponytail_level if ponytail_level in PONYTAIL_LEVELS else "full"
    t0 = time.perf_counter()
    if rules is None:
        rules = load_rules()

    text = (prompt or "").strip()
    if looks_trivial(text):
        return _empty_result("trivial", t0)
    if is_opted_out_globally(text, rules):
        return _empty_result("global_opt_out", t0)

    # Layer 1: deterministic YAML rules
    l1_intents = match_deterministic(text, rules, cwd=cwd)

    # Layer 2: Jev semantic classification
    mode = (mode_override or rules["jev"]["mode"] or "fallback").lower()
    should_call_jev = (
        mode != "off"
        and rules["jev"]["enabled"]
        and (mode == "augment" or (mode == "fallback" and not l1_intents))
    )
    jev_res = (
        classify_jev(text, rules, offline=offline, no_cache=no_cache)
        if should_call_jev
        else {"intents": [], "probs": {}, "cache": "skipped", "degraded": False, "called": False, "reason": "l1_sufficient"}
    )
    l2_intents = [iid for iid in jev_res["intents"] if iid not in l1_intents]
    # Semantic classification must not turn scratch/docs/quoted mentions into full security reviews.
    from .security_review import lifecycle
    security_lifecycle = lifecycle(text)
    if not security_lifecycle["full_review_required"]:
        l2_intents = [i for i in l2_intents if i != "security_shipping"]
    all_intents = l1_intents + l2_intents

    always_on = [
        pid for pid, p in rules["practices"].items()
        if p["enabled"] and p.get("always_on") and not (pid == PONYTAIL_ID and level == "off")
    ]
    if not all_intents and not always_on:
        return {
            "matched": False,
            "intents": [],
            "l1_intents": [],
            "l2_intents": [],
            "active_practices": [],
            "active_titles": [],
            "suppressed_practices": [],
            "budget_dropped_practices": [],
            "skill_hints": [],
            "ponytail_level": level,
            "text": "",
            "tokens": 0,
            "source": "none",
            "jev": jev_res,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    cand_pids: list[str] = []
    for iid in all_intents:
        cand_pids.extend(rules["intents"][iid]["practices"])
    cand_pids.extend(always_on)
    # cwd-scoped practices join whenever something else is active AND the working directory matches their cwd_patterns.
    if cwd:
        cand_pids.extend(
            pid for pid, p in rules["practices"].items()
            if p["enabled"] and any(rx.search(cwd) for rx in p.get("cwd_re", []))
        )
    hints = only_installed(dedupe_hints(h for iid in all_intents for h in rules["intents"][iid].get("skill_hints", [])))

    active, suppressed = filter_opt_outs(text, cand_pids, rules)
    active = [practice_for_level(p, level) for p in active]
    packed = pack_practices(all_intents, active, rules["max_injected_tokens"], hints)
    # Hints render whenever an intent matched, even with no practice packed, as long as the hint-only block fits.
    hints_fit = bool(hints) and tokmod.count(_render_block(all_intents, [], hints)) <= rules["max_injected_tokens"]
    rendered = _render_block(all_intents, packed, hints) if (packed or hints_fit) else ""
    kept = {p["id"] for p in packed}
    dropped = [p["id"] for p in active if p["id"] not in kept]
    source = (
        "yaml+jev" if (l1_intents and l2_intents)
        else ("yaml" if l1_intents else ("jev" if l2_intents else "always_on"))
    )
    return {
        "matched": bool(rendered),
        "intents": all_intents,
        "l1_intents": l1_intents,
        "l2_intents": l2_intents,
        "active_practices": [p["id"] for p in packed],
        "active_titles": [p["title"] for p in packed],
        "suppressed_practices": suppressed,
        "budget_dropped_practices": dropped,
        "skill_hints": hints if rendered else [],
        "ponytail_level": level,
        "text": rendered,
        "tokens": tokmod.count(rendered) if rendered else 0,
        "source": source,
        "jev": jev_res,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


def log_injection(host: str, payload: dict[str, Any], prompt: str, res: dict[str, Any], rules: dict[str, Any]) -> None:
    """Append one metadata-only line (no prompt text) to $STATE/shim_inject.jsonl so `wsl-t3 shim review` can
    attribute friction/win to practices. Fail-open; disable with WSL_T3_SHIM_NO_LOG=1."""
    if os.environ.get("WSL_T3_SHIM_NO_LOG"):
        return
    try:
        state = Path(os.environ.get("WSL_T3_STATE_DIR") or ROOT / "state")
        state.mkdir(parents=True, exist_ok=True)
        jev = res.get("jev") if isinstance(res.get("jev"), dict) else {}
        row = {
            "ts": round(time.time(), 1),
            "host": host,
            "session_id": str(payload.get("session_id") or payload.get("sessionId") or ""),
            "turn_sha": hashlib.sha1(prompt.encode("utf-8", "replace")).hexdigest()[:12],
            "source": res["source"],
            "intents": res["intents"],
            "l1_intents": res.get("l1_intents") or [],
            "l2_intents": res.get("l2_intents") or [],
            "tokens": int(res.get("tokens") or 0),
            "practices": res["active_practices"],
            "suppressed": res["suppressed_practices"],
            "budget_dropped": res.get("budget_dropped_practices") or [],
            "skill_hints": res.get("skill_hints") or [],
            "ponytail_level": res.get("ponytail_level") or "full",
            "jev_called": bool(jev.get("called")),
            "jev_cache": str(jev.get("cache") or "skipped"),
            "jev_degraded": bool(jev.get("degraded")),
            "elapsed_ms": float(res.get("elapsed_ms") or 0.0),
            "rules_hash": rules.get("hash", ""),
        }
        with open(state / "shim_inject.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    except Exception:  # noqa: BLE001 - hooks must never fail
        pass


def _empty_result(source: str, t0: float) -> dict[str, Any]:
    return {
        "matched": False,
        "intents": [],
        "l1_intents": [],
        "l2_intents": [],
        "active_practices": [],
        "active_titles": [],
        "suppressed_practices": [],
        "budget_dropped_practices": [],
        "skill_hints": [],
        "ponytail_level": "full",
        "text": "",
        "tokens": 0,
        "source": source,
        "jev": {"intents": [], "probs": {}, "cache": "skipped", "degraded": False, "called": False, "reason": source},
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


# ── Host adapters ────────────────────────────────────────────────────────────

def handle_host_payload(
    host: str,
    raw_stdin: str,
    *,
    rules: dict[str, Any] | None = None,
    offline: bool = False,
    session_db_path: Path | None = None,
) -> dict[str, Any]:
    """Adapt host hook stdin JSON to evaluate() and return host-specific stdout JSON.

    Session dedup lives here, not in evaluate(), so evaluate() stays pure. `session_db_path` defaults to the L2 cache DB."""
    host = host.lower()
    raw = (raw_stdin or "").strip()
    if not raw:
        return {}

    payload: dict[str, Any] = {}
    if host == "raw":
        prompt = raw
    else:
        try:
            parsed = json.loads(raw)
            payload = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
        if host == "antigravity":
            # PreInvocation runs before every model call; gate on invocationNum == 0 (start of turn).
            if int(payload.get("invocationNum", 0) or 0) != 0:
                return {}
            prompt = str(payload.get("lastUserInput") or "")
        elif host == "hermes":
            extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
            prompt = str(extra.get("user_message") or payload.get("user_message") or "")
        else:
            # claude, codex, pi
            prompt = str(payload.get("prompt") or "")

    if not prompt.strip():
        return {}

    if rules is None:
        rules = load_rules()
    cwd = str(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    session_id = str(payload.get("session_id") or payload.get("sessionId") or "")
    # Inline `/ponytail ...` controls persist per session; the stored level applies to later prompts.
    level = _session_ponytail(session_id, detect_ponytail_control(prompt), db_path=session_db_path)
    res = evaluate(prompt, rules=rules, offline=offline, cwd=cwd, ponytail_level=level)
    res["injected"] = res["text"]
    if session_id and res["injected"]:
        # Key on intents, rendered practice ids AND ponytail level so a cwd-activated practice or a level change re-fires.
        session_key = (sorted(res["intents"]) + sorted(f"practice:{p}" for p in res["active_practices"])
                       + [f"ponytail:{res['ponytail_level']}"])
        if not _session_should_inject(session_id, session_key, int(rules.get("session_cooldown_turns", 25)),
                                      db_path=session_db_path):
            res.update(injected="", text="", tokens=0, source="session_dedup", active_practices=[], matched=False)
    text = res["text"]
    if host == "raw":
        return res
    log_injection(host, payload, prompt, res, rules)
    if not text:
        return {}
    if host in ("claude", "codex"):
        return {
            "hookSpecificOutput": {
                "hookEventName": payload.get("hook_event_name") or "UserPromptSubmit",
                "additionalContext": text,
            }
        }
    if host == "antigravity":
        return {
            "injectSteps": [
                {"systemMessage": {"systemMessage": text}}
            ]
        }
    if host == "hermes":
        return {"context": text}
    if host == "pi":
        return {
            "text": text,
            "intents": res["intents"],
            "active_practices": res["active_practices"],
            "suppressed_practices": res["suppressed_practices"],
            "source": res["source"],
        }
    raise ValueError(f"unsupported host: {host}")


# ── YAML manipulation helpers (enable / disable / list / validate) ───────────

def set_enabled(name: str, enabled: bool, path: Path | None = None) -> dict[str, Any]:
    """Toggle `enabled: true|false` for a practice or intent in prompt_practices.yaml."""
    p = Path(path) if path else rules_path()
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    found = None
    for section in ("practices", "intents"):
        if isinstance(data.get(section), dict) and name in data[section]:
            data[section][name]["enabled"] = bool(enabled)
            found = section
            break
    if not found:
        raise KeyError(f"unknown practice or intent: {name!r}")
    p.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return {"section": found, "name": name, "enabled": bool(enabled), "path": str(p)}


def list_summary(path: Path | None = None) -> dict[str, Any]:
    rules = load_rules(path)
    return {
        "path": rules["path"],
        "hash": rules["hash"],
        "max_injected_tokens": rules["max_injected_tokens"],
        "jev": rules["jev"],
        "intents": [
            {
                "id": i["id"],
                "enabled": i["enabled"],
                "patterns": len(i["match_re"]),
                "practices": i["practices"],
            }
            for i in rules["intents"].values()
        ],
        "practices": [
            {
                "id": pr["id"],
                "enabled": pr["enabled"],
                "title": pr["title"],
                "tokens": tokmod.count(pr["instruction"]),
                "opt_outs": len(pr["opt_out_re"]),
            }
            for pr in rules["practices"].values()
        ],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="prompt_shim", description="WSL_T3 Prompt Best-Practices Shim")
    ap.add_argument("--host", choices=["claude", "codex", "antigravity", "hermes", "pi", "raw"], default="claude")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--rules", default=None)
    args = ap.parse_args(argv)
    try:
        rules = load_rules(Path(args.rules)) if args.rules else load_rules()
        out = handle_host_payload(args.host, sys.stdin.read(), rules=rules, offline=args.offline)
        if out:
            json.dump(out, sys.stdout)
            sys.stdout.write("\n")
    except Exception:
        # Fail-open: hooks must never crash or block a user prompt.
        if args.host == "antigravity":
            sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
