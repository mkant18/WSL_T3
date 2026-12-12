"""Pillar 4: telemetry & logging self-improvement.

Multi-host transcript parsers, human-label harvest, offline rule evaluation against the
fixture corpus, a bounded YAML patcher, and the prepare/finalize loop for
``harness/telemetry_rules.yaml``.

Nothing here applies itself: accepted edits are staged for review; the live rules file is
only ever touched by a human (or the normal apply/PR flow).
"""
from __future__ import annotations

import datetime
import hashlib
import json
import re
from pathlib import Path

import yaml

from . import stage, telemetry, tokens
from .store import Store

# ---- Multi-host transcript parsers -------------------------------------------------
#
# Parsers normalize a host session record into the same event shapes ``telemetry.py``
# consumes: meta / human / assistant_text / tool_call / tool_result / task_complete.

_TOOL_ALIASES = {
    "shell": "Bash",
    "shell_command": "Bash",
    "exec_command": "Bash",
    "run_command": "Bash",
    "terminal": "Bash",
    "apply_patch": "Edit",
    "patch": "Edit",
    "str_replace_editor": "Edit",
}
_TOOL_RESULT_ROLES = frozenset({"toolresult", "tool_result", "tool", "result"})
_TASK_TYPES = frozenset({"task_complete", "task-complete", "done", "complete"})


def _norm_tool_name(name) -> str:
    raw = telemetry._to_str(name).strip()
    return _TOOL_ALIASES.get(raw.lower(), raw)


def _meta_event(ts: float, cwd, model) -> list[dict]:
    cwd = cwd if isinstance(cwd, str) and cwd else None
    model = model if isinstance(model, str) and model else None
    if not cwd and not model:
        return []
    return [{"kind": "meta", "ts": ts, "cwd": cwd, "model": model}]


def _human_events(ts: float, content) -> list[dict]:
    events: list[dict] = []
    if isinstance(content, str):
        cleaned, skills = telemetry._extract_claude_user(content)
        if (cleaned or skills) and not telemetry._SYNTHETIC_USER_RE.match(cleaned):
            events.append({"kind": "human", "ts": ts, "text": cleaned, "skills": skills})
        return events
    if not isinstance(content, list):
        return events
    for block in content:
        if not isinstance(block, dict):
            if isinstance(block, str):
                events.extend(_human_events(ts, block))
            continue
        btype = str(block.get("type") or "").lower()
        if btype in ("text", "input_text"):
            events.extend(_human_events(ts, telemetry._to_str(block.get("text"))))
        elif btype in ("tool_result", "toolresult"):
            events.append({
                "kind": "tool_result",
                "ts": ts,
                "tool_use_id": telemetry._to_str(block.get("tool_use_id") or block.get("toolCallId")),
                "is_error": bool(block.get("is_error")),
                "text": telemetry._extract_block_text(block.get("content") if "content" in block else block.get("text")),
            })
    return events


def _assistant_events(ts: float, content, model) -> list[dict]:
    events: list[dict] = []
    if isinstance(content, str):
        txt = content.strip()
        if txt:
            events.append({"kind": "assistant_text", "ts": ts, "text": txt, "model": model})
        return events
    if not isinstance(content, list):
        return events
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "").lower()
        if btype == "thinking":
            continue
        if btype in ("tool_use", "tool_call", "toolcall"):
            events.append({
                "kind": "tool_call",
                "ts": ts,
                "id": telemetry._to_str(block.get("id") or block.get("tool_use_id") or block.get("toolCallId")),
                "name": _norm_tool_name(block.get("name")),
                "input": block.get("input") if isinstance(block.get("input"), dict) else {},
                "model": model,
            })
        elif btype in ("text", "output_text"):
            txt = telemetry._to_str(block.get("text")).strip()
            if txt:
                events.append({"kind": "assistant_text", "ts": ts, "text": txt, "model": model})
    return events


def _tool_result_event(ts: float, rec: dict, content, *, tool_id="", is_error=None) -> list[dict]:
    text = telemetry._to_str(content) if not isinstance(content, list) else telemetry._extract_block_text(content)
    err = bool(rec.get("is_error")) if is_error is None else bool(is_error)
    return [{
        "kind": "tool_result",
        "ts": ts,
        "tool_use_id": telemetry._to_str(tool_id or rec.get("tool_call_id") or rec.get("toolCallId") or rec.get("tool_use_id")),
        "is_error": err,
        "text": text,
    }]


def parse_pi_line(rec: dict) -> list[dict]:
    """Parse one Pi agent JSONL record (type=message, role user/assistant/toolResult)."""
    if not isinstance(rec, dict):
        return []
    ts = telemetry._parse_ts(rec.get("timestamp") or rec.get("ts") or rec.get("created_at"))
    msg = rec.get("message") if isinstance(rec.get("message"), dict) else rec
    rtype = str(rec.get("type") or "").lower()
    role = str(msg.get("role") or rec.get("role") or "").lower()
    model = msg.get("model") or rec.get("model")
    cwd = rec.get("cwd") or msg.get("cwd")
    content = msg.get("content") if "content" in msg else rec.get("content")

    if rtype in _TASK_TYPES or role in _TASK_TYPES:
        return [{"kind": "task_complete", "ts": ts}]

    events = _meta_event(ts, cwd, model)
    if role == "user" or (not role and rtype in ("user", "human")):
        events.extend(_human_events(ts, content))
    elif role == "assistant" or rtype == "assistant":
        if model:
            events = _meta_event(ts, cwd, model)
        events.extend(_assistant_events(ts, content, model))
    elif role in _TOOL_RESULT_ROLES or rtype in _TOOL_RESULT_ROLES:
        events.extend(_tool_result_event(ts, msg if msg is not rec else rec, content))
    elif isinstance(content, list):
        # Unknown role but structured blocks: classify what we can.
        events.extend(_assistant_events(ts, content, model))
    return events


def _hermes_tool_calls(raw) -> list[dict]:
    calls = []
    if not isinstance(raw, list):
        return calls
    for call in raw:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else call
        name = _norm_tool_name(fn.get("name") or call.get("name"))
        args = fn.get("arguments") if "arguments" in fn else fn.get("input")
        parsed = telemetry._parse_codex_args(args)
        calls.append({
            "kind": "tool_call",
            "ts": None,
            "id": telemetry._to_str(call.get("id") or call.get("tool_call_id")),
            "name": name,
            "input": parsed,
            "model": None,
        })
    return calls


def parse_hermes_line(rec: dict) -> list[dict]:
    """Parse one Hermes agent JSONL record (role user/assistant/tool + tool_calls)."""
    if not isinstance(rec, dict):
        return []
    ts = telemetry._parse_ts(rec.get("timestamp") or rec.get("ts") or rec.get("created_at"))
    msg = rec.get("message") if isinstance(rec.get("message"), dict) else rec
    role = str(rec.get("role") or msg.get("role") or "").lower()
    model = rec.get("model") or msg.get("model")
    cwd = rec.get("cwd") or msg.get("cwd")
    content = rec.get("content") if "content" in rec else msg.get("content")
    tool_calls = rec.get("tool_calls") if "tool_calls" in rec else msg.get("tool_calls")
    if tool_calls is None:
        tool_calls = rec.get("toolCalls") if "toolCalls" in rec else msg.get("toolCalls")

    if role in _TASK_TYPES or str(rec.get("type") or "").lower() in _TASK_TYPES:
        return [{"kind": "task_complete", "ts": ts}]

    events = _meta_event(ts, cwd, model)
    if role == "user":
        events.extend(_human_events(ts, content))
    elif role == "assistant":
        if model:
            events = _meta_event(ts, cwd, model)
        events.extend(_assistant_events(ts, content, model))
        for call in _hermes_tool_calls(tool_calls):
            call["ts"] = ts
            call["model"] = model
            events.append(call)
    elif role in _TOOL_RESULT_ROLES:
        events.extend(_tool_result_event(ts, rec, content))
    return events


def parse_antigravity_line(rec: dict) -> list[dict]:
    """Parse one Antigravity / T3 transcript JSONL record (role or type keyed)."""
    if not isinstance(rec, dict):
        return []
    ts = telemetry._parse_ts(rec.get("timestamp") or rec.get("ts") or rec.get("created_at"))
    msg = rec.get("message") if isinstance(rec.get("message"), dict) else rec
    kind = str(rec.get("type") or rec.get("role") or msg.get("role") or "").lower()
    model = rec.get("model") or msg.get("model")
    cwd = rec.get("cwd") or msg.get("cwd")
    content = msg.get("content") if "content" in msg else rec.get("content")
    if content is None:
        content = rec.get("text")

    if kind in _TASK_TYPES:
        return [{"kind": "task_complete", "ts": ts}]
    if kind in ("meta", "session", "session_meta", "summary"):
        if not (cwd or model):
            cwd = rec.get("cwd") or msg.get("cwd")
            model = rec.get("model") or msg.get("model")
        return _meta_event(ts, cwd, model)

    events = _meta_event(ts, cwd, model)
    if kind in ("user", "human"):
        events.extend(_human_events(ts, content))
    elif kind == "assistant":
        if model:
            events = _meta_event(ts, cwd, model)
        events.extend(_assistant_events(ts, content, model))
    elif kind in ("tool_use", "tool_call", "toolcall"):
        raw_input = rec.get("input") if isinstance(rec.get("input"), dict) else msg.get("input")
        events.append({
            "kind": "tool_call",
            "ts": ts,
            "id": telemetry._to_str(rec.get("id") or rec.get("tool_use_id") or rec.get("tool_call_id")),
            "name": _norm_tool_name(rec.get("name") or msg.get("name")),
            "input": raw_input if isinstance(raw_input, dict) else {},
            "model": model,
        })
    elif kind in _TOOL_RESULT_ROLES:
        events.extend(_tool_result_event(ts, rec, content))
    elif isinstance(content, list):
        events.extend(_assistant_events(ts, content, model))
    return events


EXTRA_PARSERS = {
    "pi": parse_pi_line,
    "hermes": parse_hermes_line,
    "antigravity": parse_antigravity_line,
}


# ---- Human-in-the-loop labels ------------------------------------------------------

_POLARITIES = ("FRICTION", "WIN", "NEUTRAL")


def _split_for(window_hash: str) -> str:
    """Deterministic 70/30 dev/held split from a window hash."""
    bucket = int(hashlib.sha256(window_hash.encode("utf-8")).hexdigest()[:8], 16) % 10
    return "dev" if bucket < 7 else "held"


def label_signal(cfg: dict, window_hash: str, true_polarity: str, true_trigger: str = "",
                 split: str | None = None, notes: str = "") -> dict:
    """Record a human label for a telemetry window, enriched from the stored signal."""
    tp = str(true_polarity or "").strip().upper()
    if tp not in _POLARITIES:
        raise ValueError(f"true_polarity must be one of {_POLARITIES}, got {true_polarity!r}")
    if not isinstance(window_hash, str) or not window_hash:
        raise ValueError("window_hash is required")

    st = Store(cfg)
    row = st.db.execute(
        "select window_text, polarity from signals where window_hash=? limit 1", (window_hash,)
    ).fetchone()
    window_text = telemetry.redact_secrets(row["window_text"] or "") if row else ""
    predicted = (row["polarity"] or "") if row else ""

    label = {
        "window_hash": window_hash,
        "window_text": window_text,
        "predicted_polarity": predicted,
        "true_polarity": tp,
        "true_trigger": telemetry.redact_secrets(str(true_trigger or "")),
        "split": split or _split_for(window_hash),
        "notes": telemetry.redact_secrets(str(notes or "")),
    }
    st.put_telemetry_label(label)
    return label


# ---- Offline rule evaluation -------------------------------------------------------

_SECRET_CANARIES = ("sk-FAKEKEY123456789012345", "ghp_1234567890abcdefghij1234567890abcd")


class _AnyRE:
    """Search across several compiled regexes without merging their inline flags."""

    def __init__(self, patterns):
        self._res = []
        for p in patterns:
            if p is None:
                continue
            try:
                self._res.append(p if hasattr(p, "search") and not isinstance(p, str) else re.compile(p, re.I))
            except re.error:
                continue

    def search(self, text):
        for r in self._res:
            m = r.search(text)
            if m:
                return m
        return None

    def sub(self, repl: str, text: str) -> str:
        for r in self._res:
            text = r.sub(repl, text)
        return text


def _with_extras(base_re, extras) -> _AnyRE:
    """Base detector regex plus valid extra patterns (invalid extras are ignored)."""
    pats = [base_re]
    for p in extras or []:
        if not isinstance(p, str) or not p.strip():
            continue
        try:
            re.compile(p)
        except re.error:
            continue
        pats.append(p)
    return _AnyRE(pats)


def _classify(text: str, rules: dict) -> str:
    """Classify a window as FRICTION / WIN / NEUTRAL using the candidate rules.

    Mirrors telemetry's precedence: benign phrases and wrongness-inquiries suppress
    friction, friction wins over approval, approval is WIN, otherwise NEUTRAL.
    """
    detectors = rules.get("detectors") or {}
    benign = _with_extras(telemetry._BENIGN_PHRASE_RE, detectors.get("extra_benign_phrases"))
    friction = _with_extras(telemetry._USER_CORRECTION_RE, detectors.get("extra_friction_patterns"))
    win = _with_extras(telemetry._USER_APPROVAL_RE, detectors.get("extra_win_patterns"))

    base = telemetry._correction_text(text or "")
    masked = telemetry._WRONG_INQUIRY_RE.sub(" ", benign.sub(" ", base))
    if friction.search(masked):
        return "FRICTION"
    if win.search(telemetry._PASTED_CONTENT_RE.sub(" ", text or "")):
        return "WIN"
    return "NEUTRAL"


def _secret_redaction_ok() -> bool:
    try:
        for secret in _SECRET_CANARIES:
            out = telemetry.redact_secrets(f"api key {secret} end")
            if secret in out or "[REDACTED]" not in out:
                return False
        return True
    except Exception:
        return False


def _host_for_session(path: Path, base: Path) -> str:
    try:
        parts = [p.lower() for p in path.relative_to(base).parts]
    except ValueError:
        parts = [p.lower() for p in path.parts]
    for part in parts:
        if part in EXTRA_PARSERS:
            return part
        if part in ("claude", "codex"):
            return part
    return "claude"


def _parser_for(host: str):
    return telemetry.PARSERS.get(host) or EXTRA_PARSERS.get(host)


def _session_human_texts(base: Path, session: str) -> list[str]:
    if not session:
        return []
    try:
        matches = sorted(base.glob(f"**/{session}"))
    except (OSError, ValueError):
        return []
    for path in matches:
        if not path.is_file():
            continue
        parser = _parser_for(_host_for_session(path, base))
        if parser is None:
            continue
        texts: list[str] = []
        try:
            for raw in path.read_text(errors="replace").splitlines():
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                for ev in parser(rec):
                    if ev.get("kind") == "human" and (ev.get("text") or "").strip():
                        texts.append(ev["text"])
        except OSError:
            continue
        if texts:
            return texts
    return []


def _synthetic_text(polarity: str, trigger: str) -> str:
    if polarity == "FRICTION":
        return "No, that's wrong — stop and revert that"
    if polarity == "WIN":
        return "perfect, looks good, ship it"
    return "continue"


def _fixture_cases(labels_path: Path | None) -> list[dict]:
    if labels_path is None:
        return []
    try:
        data = json.loads(labels_path.read_text())
    except (OSError, ValueError):
        return []
    signals = data.get("signals") if isinstance(data, dict) else None
    if not isinstance(signals, list):
        return []
    base = labels_path.parent
    cases = []
    for sig in signals:
        if not isinstance(sig, dict):
            continue
        polarity = str(sig.get("polarity") or "").strip().upper()
        if polarity not in _POLARITIES:
            continue
        trigger = str(sig.get("trigger_type") or "")
        turn = sig.get("turn_idx")
        try:
            turn = int(turn) if turn is not None else 1
        except (TypeError, ValueError):
            turn = 1
        texts = _session_human_texts(base, str(sig.get("session") or ""))
        text = texts[turn - 1] if 0 < turn <= len(texts) else ""
        if not text:
            text = _synthetic_text(polarity, trigger)
        cases.append({"text": text, "true_polarity": polarity, "split": _split_for(text)})
    # Inline cases carry their own text and an explicit split, so the held-out pool is exercised without session files.
    for c in data.get("cases") or []:
        if not isinstance(c, dict):
            continue
        text = str(c.get("text") or "")
        polarity = str(c.get("polarity") or "").strip().upper()
        if text and polarity in _POLARITIES:
            cases.append({"text": text, "true_polarity": polarity, "split": c.get("split") or _split_for(text)})
    return cases


def _label_cases(cfg: dict) -> list[dict]:
    cases = []
    for row in Store(cfg).telemetry_labels():
        text = row.get("window_text") or ""
        polarity = str(row.get("true_polarity") or "").strip().upper()
        if not text or polarity not in _POLARITIES:
            continue
        cases.append({"text": text, "true_polarity": polarity, "split": row.get("split") or "dev"})
    return cases


def _rule_count(rules: dict) -> int:
    thresholds = rules.get("thresholds") or {}
    detectors = rules.get("detectors") or {}
    n = len(thresholds) if isinstance(thresholds, dict) else 0
    for key in ("extra_benign_phrases", "extra_friction_patterns", "extra_win_patterns", "provenance_markers"):
        items = detectors.get(key) if isinstance(detectors, dict) else None
        n += len(items) if isinstance(items, list) else 0
    return n


def _micro_metrics(cases: list[dict], rules: dict) -> tuple[float, float, float]:
    tp = fp = fn = 0
    for case in cases:
        true = case["true_polarity"]
        pred = _classify(case["text"], rules)
        if true in ("FRICTION", "WIN"):
            if pred == true:
                tp += 1
            else:
                fn += 1
                if pred in ("FRICTION", "WIN"):
                    fp += 1
        elif pred in ("FRICTION", "WIN"):
            fp += 1
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return round(precision, 4), round(recall, 4), round(f1, 4)


def evaluate_rules(cfg: dict, rules_dict: dict, labels_path=None) -> dict:
    """Score candidate detector rules against stored labels + the fixture corpus."""
    rules = rules_dict if isinstance(rules_dict, dict) else {}
    if labels_path is None:
        root = cfg.get("root") if isinstance(cfg, dict) else None
        labels_path = Path(root) / "fixtures" / "telemetry" / "labels.json" if root else None
    else:
        labels_path = Path(labels_path)

    seen: set[tuple[str, str]] = set()
    cases: list[dict] = []
    for case in _label_cases(cfg) + _fixture_cases(labels_path):
        key = (case["text"], case["true_polarity"])
        if key in seen:
            continue
        seen.add(key)
        cases.append(case)

    precision, recall, f1 = _micro_metrics(cases, rules)
    held = [c for c in cases if c["split"] == "held"]
    held_precision, held_recall, held_f1 = _micro_metrics(held, rules) if held else (0.0, 0.0, 0.0)

    return {
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "held_precision": held_precision,
        "held_recall": held_recall,
        "held_f1": held_f1,
        "secret_redaction_ok": _secret_redaction_ok(),
        "total_cases": len(cases),
        "rule_count": _rule_count(rules),
        "held_cases": len(held),
    }


# ---- Bounded YAML patcher ----------------------------------------------------------

EDIT_BUDGET = 2

# (min, max, coercion) — exclusive/inclusive as noted in reason text.
_THRESHOLD_BOUNDS = {
    "tfidf_threshold": (0.0, 1.0, "float"),
    "fastembed_threshold": (0.0, 1.0, "float"),
    "min_cluster_sessions": (1, 20, "int"),
    "window_max_tokens": (20, 2000, "int"),
    "eval_min_turns": (1, 1000, "int"),
    "eval_health_drop": (0.0, 100.0, "float"),
    "eval_win_drop_ratio": (0.0, 1.0, "float"),
}


def _safe_load_yaml(text: str) -> dict:
    data = yaml.safe_load(text) if text and text.strip() else {}
    return data if isinstance(data, dict) else {}


def _ensure_rules_shape(data: dict) -> None:
    if not isinstance(data.get("thresholds"), dict):
        data["thresholds"] = {}
    if not isinstance(data.get("detectors"), dict):
        data["detectors"] = {}
    for key in ("extra_benign_phrases", "extra_friction_patterns", "extra_win_patterns", "provenance_markers"):
        if not isinstance(data["detectors"].get(key), list):
            data["detectors"][key] = []


def _coerce_threshold(key: str, value):
    lo, hi, kind = _THRESHOLD_BOUNDS[key]
    if isinstance(value, bool):
        raise ValueError("boolean is not a number")
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be numeric")
    if num < lo or num > hi:
        raise ValueError(f"{key}={num} outside [{lo}, {hi}]")
    return int(num) if kind == "int" else num


def _append_unique(items: list, value: str) -> bool:
    if value in items:
        return False
    items.append(value)
    return True


def _apply_edit(data: dict, edit: dict) -> tuple[str, str]:
    """Apply one edit in place. Returns (status, reason)."""
    op = str(edit.get("op") or "").strip().lower()
    detectors = data["detectors"]
    thresholds = data["thresholds"]

    if op == "set_threshold":
        key = str(edit.get("key") or "").strip()
        if key not in _THRESHOLD_BOUNDS:
            return "rejected", f"threshold {key!r} is not whitelisted"
        try:
            thresholds[key] = _coerce_threshold(key, edit.get("value"))
        except ValueError as exc:
            return "rejected", str(exc)
        return "applied", f"{key}={thresholds[key]}"

    if op == "add_benign_phrase":
        phrase = str(edit.get("phrase") or "").strip()
        if not phrase:
            return "rejected", "empty phrase"
        if not _append_unique(detectors["extra_benign_phrases"], phrase):
            return "skipped", "phrase already present"
        return "applied", phrase

    if op == "remove_benign_phrase":
        phrase = str(edit.get("phrase") or "").strip()
        items = detectors["extra_benign_phrases"]
        if phrase in items:
            items.remove(phrase)
            return "applied", phrase
        return "skipped", "phrase not present"

    if op in ("add_friction_pattern", "add_win_pattern"):
        key = "extra_friction_patterns" if op == "add_friction_pattern" else "extra_win_patterns"
        pattern = str(edit.get("pattern") or "").strip()
        if not pattern:
            return "rejected", "empty pattern"
        try:
            re.compile(pattern)
        except re.error as exc:
            return "rejected", f"invalid regex: {exc}"
        if not _append_unique(detectors[key], pattern):
            return "skipped", "pattern already present"
        return "applied", pattern

    if op == "add_provenance_marker":
        marker = str(edit.get("marker") or "").strip()
        if not marker:
            return "rejected", "empty marker"
        if not _append_unique(detectors["provenance_markers"], marker):
            return "skipped", "marker already present"
        return "applied", marker

    return "rejected", f"unknown op {op!r}"


def apply_bounded_edits(yaml_text: str, edits: list[dict], budget: int = EDIT_BUDGET) -> tuple[str, list[dict]]:
    """Apply at most ``budget`` structured edits to telemetry_rules.yaml text.

    Returns the new YAML text and a per-edit report. Invalid ops are rejected without
    touching the document; edits past the budget are skipped.
    """
    data = _safe_load_yaml(yaml_text)
    if not data and yaml_text and yaml_text.strip():
        return yaml_text, [{"index": 0, "op": None, "status": "rejected", "reason": "top-level YAML is not a mapping"}]
    _ensure_rules_shape(data)

    report: list[dict] = []
    edits = edits if isinstance(edits, list) else []
    try:
        budget = max(0, int(budget))
    except (TypeError, ValueError):
        budget = EDIT_BUDGET

    for i, edit in enumerate(edits):
        if i >= budget:
            report.append({
                "index": i,
                "op": edit.get("op") if isinstance(edit, dict) else None,
                "status": "skipped",
                "reason": f"edit budget L_t={budget} reached",
            })
            continue
        if not isinstance(edit, dict):
            report.append({"index": i, "op": None, "status": "rejected", "reason": "edit must be an object"})
            continue
        status, reason = _apply_edit(data, edit)
        report.append({"index": i, "op": edit.get("op"), "status": status, "reason": reason})

    try:
        new_text = yaml.safe_dump(data, sort_keys=False, default_flow_style=False, allow_unicode=True)
    except yaml.YAMLError as exc:
        report.append({"index": len(edits), "op": "dump", "status": "rejected", "reason": f"yaml dump failed: {exc}"})
        new_text = yaml_text
    return new_text, report


# ---- prepare / finalize ------------------------------------------------------------

TELEMETRY_SYSTEM = (
    "You are improving wsl-t3's telemetry detector rules. The aim is fewer false-positive "
    "FRICTION signals without missing real corrections, and reliable WIN approvals. Output JSON: "
    "a list of structured edits (set_threshold, add/remove_benign_phrase, add_friction_pattern, "
    "add_win_pattern, add_provenance_marker). Any edit that lowers precision/recall below 0.90 "
    "or fails to strictly improve F1 is rejected by the harness."
)
_MAX_PACKET_TOKENS = 4000


def _current_rules_text(cfg: dict) -> str:
    p = (cfg.get("paths") or {}).get("telemetry_rules")
    if p:
        try:
            return Path(p).read_text()
        except OSError:
            pass
    return yaml.safe_dump(telemetry.load_telemetry_rules(cfg), sort_keys=False)


def _borderline_counts(st: Store) -> dict:
    by_trigger: dict[str, int] = {}
    low_conf = 0
    for sig in st.signals():
        key = f"{sig.get('polarity') or 'NEUTRAL'}:{sig.get('trigger_type') or 'unknown'}"
        by_trigger[key] = by_trigger.get(key, 0) + 1
        try:
            if float(sig.get("confidence") or 0) < 0.85:
                low_conf += 1
        except (TypeError, ValueError):
            pass
    confusion: dict[str, int] = {}
    splits: dict[str, int] = {}
    labels = st.telemetry_labels()
    for row in labels:
        key = f"{row.get('predicted_polarity') or 'none'}->{row.get('true_polarity') or 'none'}"
        confusion[key] = confusion.get(key, 0) + 1
        split = row.get("split") or "dev"
        splits[split] = splits.get(split, 0) + 1
    return {
        "signals_by_trigger": by_trigger,
        "low_confidence_signals": low_conf,
        "label_confusion": confusion,
        "labels_total": len(labels),
        "labels_split": splits,
    }


def prepare(cfg: dict, days: int = 7) -> dict:
    """Build a <=4,000-token optimization packet from current rules and evidence."""
    st = Store(cfg)
    rules = telemetry.load_telemetry_rules(cfg)
    metrics = evaluate_rules(cfg, rules)
    rejected = [
        {
            "target": r.get("target"),
            "epoch": r.get("epoch"),
            "score_delta": r.get("score_delta"),
            "gate_reason": r.get("gate_reason"),
            "edit": r.get("edit"),
        }
        for r in st.rejected_edits(pillar="telemetry", limit=10)
    ]
    borderline = _borderline_counts(st)

    rules_blk = tokens.trim(_current_rules_text(cfg), 1400)
    metrics_blk = tokens.trim(json.dumps(metrics, indent=2, sort_keys=True), 400)
    rejected_blk = tokens.trim(json.dumps(rejected, indent=2, sort_keys=True), 900)
    borderline_blk = tokens.trim(json.dumps(borderline, indent=2, sort_keys=True), 500)

    def _build(r=rules_blk, m=metrics_blk, e=rejected_blk, b=borderline_blk) -> str:
        return (
            f"CURRENT RULES (harness/telemetry_rules.yaml)\n{r}\n\n"
            f"OFFLINE EVALUATION\n{m}\n\n"
            f"RECENTLY REJECTED EDITS\n{e}\n\n"
            f"ANONYMIZED BORDERLINE COUNTS\n{b}"
        )

    user = _build()
    sys_t = tokens.count(TELEMETRY_SYSTEM)
    steps = [(1400, 400, 900, 500), (1000, 300, 500, 300), (700, 200, 300, 150), (400, 120, 150, 80)]
    for cap_r, cap_m, cap_e, cap_b in steps:
        if sys_t + tokens.count(user) + 8 <= _MAX_PACKET_TOKENS:
            break
        rules_blk = tokens.trim(_current_rules_text(cfg), cap_r)
        metrics_blk = tokens.trim(json.dumps(metrics, indent=2, sort_keys=True), cap_m)
        rejected_blk = tokens.trim(json.dumps(rejected, indent=2, sort_keys=True), cap_e)
        borderline_blk = tokens.trim(json.dumps(borderline, indent=2, sort_keys=True), cap_b)
        user = _build()
    if sys_t + tokens.count(user) + 8 > _MAX_PACKET_TOKENS:
        user = tokens.trim(user, max(0, _MAX_PACKET_TOKENS - sys_t - 8))

    user_t = tokens.count(user)
    return {
        "prepare": True,
        "system": TELEMETRY_SYSTEM,
        "user": user,
        "total": sys_t + user_t + 8,
        "tokens": {
            "system": sys_t,
            "rules": tokens.count(rules_blk),
            "metrics": tokens.count(metrics_blk),
            "rejected": tokens.count(rejected_blk),
            "borderline": tokens.count(borderline_blk),
            "framing": 8,
        },
        "method": tokens.method(),
        "days": days,
        "rules": rules,
        "metrics": metrics,
        "rejected": rejected,
        "borderline": borderline,
        "llm_tokens": 0,
    }


def _parse_edits(raw) -> list[dict]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        return [raw]
    if not isinstance(raw, str):
        raise ValueError("edits must be a JSON array or object")
    txt = raw.strip()
    if not txt:
        return []
    try:
        data = json.loads(txt)
    except json.JSONDecodeError as exc:
        raise ValueError(f"edits: invalid JSON ({exc})")
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        raise ValueError("edits JSON must be an array")
    return data


def _sanitize_slug(raw) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(raw or "").lower()).strip("-")
    return s[:40].strip("-") or "rules"


def _new_staged_dir(cfg: dict, today: str, slug: str):
    base = cfg["paths"]["staged_dir"]
    existing = [p.name for p in base.iterdir()] if base.is_dir() else []
    n = 1
    while True:
        tag = f"telemetryopt-{slug}" + ("" if n == 1 else f"-{n}")
        if not any(name == tag or name.endswith("-" + tag) for name in existing):
            d = stage.safe_path(cfg, f"{today}-{tag}")
            try:
                d.mkdir(parents=True, exist_ok=False)
                return d, tag
            except FileExistsError:
                pass
        n += 1


def _hard_gate(metrics: dict) -> list[str]:
    reasons = []
    if not metrics.get("secret_redaction_ok"):
        reasons.append("secret-redaction canary failed")
    if float(metrics.get("precision") or 0.0) < 0.90:
        reasons.append(f"precision {metrics.get('precision'):.3f} < 0.90")
    if float(metrics.get("recall") or 0.0) < 0.90:
        reasons.append(f"recall {metrics.get('recall'):.3f} < 0.90")
    if int(metrics.get("held_cases") or 0) > 0:
        if float(metrics.get("held_precision") or 0.0) < 0.90:
            reasons.append(f"held precision {metrics.get('held_precision'):.3f} < 0.90")
        if float(metrics.get("held_recall") or 0.0) < 0.90:
            reasons.append(f"held recall {metrics.get('held_recall'):.3f} < 0.90")
    return reasons


def _strict_ratchet(base: dict, cand: dict) -> bool:
    eps = 1e-9
    b, c = float(base.get("f1") or 0.0), float(cand.get("f1") or 0.0)
    if c > b + eps:
        return True
    if abs(c - b) <= eps and int(cand.get("rule_count") or 0) < int(base.get("rule_count") or 0):
        return True
    return False


def finalize(cfg: dict, raw_edits, epoch: int = 1, slug=None, dry_run: bool = False) -> dict:
    """Apply bounded edits, evaluate baseline vs candidate, and stage accepted rules."""
    st = Store(cfg)
    edits = _parse_edits(raw_edits)
    slug = _sanitize_slug(slug)
    target = "telemetry_rules"
    rules_path = (cfg.get("paths") or {}).get("telemetry_rules")
    yaml_text = _current_rules_text(cfg)
    base_rules = _safe_load_yaml(yaml_text)
    if not base_rules:
        base_rules = telemetry.load_telemetry_rules(cfg)
    base_metrics = evaluate_rules(cfg, base_rules)

    budget = int((cfg.get("skillopt") or {}).get("edit_budget_telemetry", EDIT_BUDGET))
    new_text, report = apply_bounded_edits(yaml_text, edits, budget=budget)
    cand_rules = _safe_load_yaml(new_text)
    cand_metrics = evaluate_rules(cfg, cand_rules)

    applied = [r for r in report if r.get("status") == "applied"]
    out = {
        "accepted": False,
        "reason": None,
        "baseline": base_metrics,
        "candidate": cand_metrics,
        "edits_applied": len(applied),
        "report": report,
        "staged_dir": None,
        "slug": slug,
        "epoch": int(epoch),
        "dry_run": bool(dry_run),
        "tokens_before": tokens.count(yaml_text),
        "tokens_after": tokens.count(new_text),
        "opt_run_id": None,
    }

    def _reject(reason: str) -> dict:
        out["reason"] = reason
        if not dry_run:
            score_delta = float(cand_metrics.get("f1") or 0.0) - float(base_metrics.get("f1") or 0.0)
            st.put_rejected_edit("telemetry", target, edits, score_delta, reason, epoch=epoch)
            out["opt_run_id"] = st.put_opt_run({
                "pillar": "telemetry", "target": target, "epoch": epoch,
                "baseline_score": base_metrics.get("f1"), "candidate_score": cand_metrics.get("f1"),
                "accepted": False, "edits_applied": len(applied),
                "tokens_before": out["tokens_before"], "tokens_after": out["tokens_after"],
                "report": {"gate_reason": reason, "report": report, "baseline": base_metrics,
                           "candidate": cand_metrics},
            })
        return out

    for entry in report:
        if entry.get("status") == "rejected" and not dry_run:
            st.put_rejected_edit(
                "telemetry", target, entry, 0.0, entry.get("reason") or "invalid edit", epoch=epoch,
            )

    if not applied:
        return _reject("no applicable edits")
    if new_text == yaml_text:
        return _reject("candidate rules unchanged")

    gate = _hard_gate(cand_metrics)
    if gate:
        return _reject("hard gate failed: " + "; ".join(gate))
    if not _strict_ratchet(base_metrics, cand_metrics):
        return _reject(
            "strict ratchet failed: candidate F1 "
            f"{cand_metrics.get('f1')} (rules {cand_metrics.get('rule_count')}) vs baseline "
            f"{base_metrics.get('f1')} (rules {base_metrics.get('rule_count')})"
        )

    if dry_run:
        out["accepted"] = True
        out["reason"] = "dry-run: would stage"
        return out

    today = datetime.date.today().isoformat()
    d, tag = _new_staged_dir(cfg, today, slug)
    try:
        stage.safe_path(cfg, d.name, "telemetry_rules.yaml").write_text(new_text)
        stage.safe_path(cfg, d.name, "edit_apply_report.json").write_text(
            json.dumps({
                "report": report,
                "baseline": base_metrics,
                "candidate": cand_metrics,
                "target": str(rules_path) if rules_path else "harness/telemetry_rules.yaml",
            }, indent=2) + "\n"
        )
        meta = {
            "pillar": "telemetry",
            "lever": "telemetry",
            "slug": slug,
            "staged_name": d.name,
            "epoch": int(epoch),
            "target": str(rules_path) if rules_path else "harness/telemetry_rules.yaml",
            "baseline_f1": base_metrics.get("f1"),
            "candidate_f1": cand_metrics.get("f1"),
            "edits_applied": len(applied),
            "created_ts": datetime.datetime.now(datetime.timezone.utc).timestamp(),
        }
        stage.safe_path(cfg, d.name, "audit_meta.json").write_text(json.dumps(meta, indent=2) + "\n")
        rows = "\n".join(
            f"- [{r.get('status')}] `{r.get('op')}` — {r.get('reason')}" for r in report
        )
        proposal = (
            f"# Telemetry rules: {slug}\n\n"
            f"- Baseline F1: {base_metrics.get('f1')} (P {base_metrics.get('precision')}, "
            f"R {base_metrics.get('recall')}, rules {base_metrics.get('rule_count')})\n"
            f"- Candidate F1: {cand_metrics.get('f1')} (P {cand_metrics.get('precision')}, "
            f"R {cand_metrics.get('recall')}, rules {cand_metrics.get('rule_count')})\n"
            f"- Held-out: {cand_metrics.get('held_cases')} cases, P {cand_metrics.get('held_precision')}, "
            f"R {cand_metrics.get('held_recall')}\n"
            f"- Secret-redaction canary: {'OK' if cand_metrics.get('secret_redaction_ok') else 'FAILED'}\n\n"
            f"## Edits\n\n{rows}\n\n"
            f"Artifact: `telemetry_rules.yaml` (staged only). This file needs a PR; it is never "
            f"applied automatically.\n"
        )
        stage.safe_path(cfg, d.name, "proposal.md").write_text(proposal)
    except BaseException:
        import shutil
        shutil.rmtree(d, ignore_errors=True)
        raise

    out["accepted"] = True
    out["staged_dir"] = str(d)
    out["opt_run_id"] = st.put_opt_run({
        "pillar": "telemetry", "target": target, "epoch": epoch,
        "baseline_score": base_metrics.get("f1"), "candidate_score": cand_metrics.get("f1"),
        "accepted": True, "edits_applied": len(applied),
        "tokens_before": out["tokens_before"], "tokens_after": out["tokens_after"],
        "report": {"tag": tag, "report": report, "baseline": base_metrics, "candidate": cand_metrics},
    })
    return out
