"""wsl-t3 doctor: verifies local deps, env, Notion connectivity, harness symlinks."""
import importlib.util
import os
import shutil
import subprocess
import time
from pathlib import Path

from . import harness, judge, profiles, prompt_shim, telemetry, tokens
from .store import Store


def _which(c):
    return shutil.which(c)


def _run(cmd, t=25):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=t)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as e:
        return 99, str(e)


def checks(cfg, offline=False):
    p = cfg["paths"]
    out = []

    def add(name, ok, detail="", warn=False):
        out.append((name, "ok" if ok else ("warn" if warn else "FAIL"), detail))

    add("python", True, os.sys.version.split()[0])
    for c, req in [("yt-dlp", True), ("ffmpeg", True), ("gh", True), ("doppler", True), ("nsb", True), ("git", True)]:
        w = _which(c) or (str(cfg["root"] / ".venv/bin/yt-dlp") if c == "yt-dlp" and (cfg["root"] / ".venv/bin/yt-dlp").exists() else None)
        add(c, bool(w), w or "missing", warn=not req)
    try:
        import faster_whisper  # noqa
        add("faster-whisper", True, "installed")
    except ImportError:
        add("faster-whisper", False, "missing -> uv sync --extra gpu (caption-only until then)", warn=True)
    rc, o = _run(["nvidia-smi", "-L"], 5)
    add("gpu", rc == 0, o.splitlines()[0][:60] if rc == 0 else "no CUDA (whisper runs on CPU)", warn=True)
    add("tokenizer", True, tokens.method())
    cf = cfg["acquire"]["cookies_file"]
    add("instagram cookies", cf.exists() if hasattr(cf, "exists") else bool(cf), str(cf) + ("" if getattr(cf, "exists", lambda: True)() else "  (optional: wsl-t3 cookies --login, then wsl-t3 cookies)"), warn=True)
    try:
        import rapidocr_onnxruntime  # noqa
        add("ocr (carousels)", True, "rapidocr")
    except ImportError:
        add("ocr (carousels)", False, "missing -> uv sync", warn=True)
    try:
        b = judge.resolve(cfg)
        if b["name"] in judge.PRESETS:
            add("judge backend", True, f"{b['name']}:{b['model']} via {b['base_url']}")
            if b["key_env"] and not b["key"]:
                add("judge api key", False, f"{b['key_env']} unset -> falls back to heuristic", warn=True)
        else:
            auto = (cfg["llm"].get("backend") or "auto") == "auto"
            add("judge backend", not (auto and b["name"] == "heuristic"),
                f"{b['name']} (0 tokens)" + ("; set OPENROUTER_API_KEY or ANTHROPIC_API_KEY, or llm.backend, for LLM verdicts" if auto else ""), warn=True)
    except ValueError as e:
        add("judge backend", False, str(e))
    n, doms, age, stale = profiles.status(cfg)
    add("repo profiles", n > 0 and not stale, f"{n} profiled, domains {doms}, oldest {age}d" + (f", stale: {', '.join(stale[:4])} (run wsl-t3 refresh-index)" if stale else "")
        + ("" if n else " (none: no repo active in the last %dd; run wsl-t3 refresh-index)" % cfg["profiles"]["window_days"]), warn=True)
    for k in ("projects_root", "skill_index", "claude_dir", "t3_dir"):
        add(f"path {k}", p[k].exists(), str(p[k]), warn=(k == "t3_dir"))
    out += harness.status(cfg)
    try:
        sh_rules = prompt_shim.load_rules(prompt_shim.rules_path(cfg))
        en_i = sum(1 for i in sh_rules["intents"].values() if i["enabled"])
        en_p = sum(1 for pr in sh_rules["practices"].values() if pr["enabled"])
        jev_key_ok = bool(prompt_shim.jev_api_key())
        cs = prompt_shim.cache_stats()
        add(
            "prompt shim",
            True,
            f"intents={en_i} practices={en_p} jev={sh_rules['jev']['mode']} "
            f"jev_key={'ok' if jev_key_ok else 'missing'} cache_rows={cs['rows']} max_tok={sh_rules['max_injected_tokens']}",
        )
    except Exception as e:
        add("prompt shim", False, f"invalid rules: {str(e)[:120]}")
    want = (cfg.get("telemetry") or {}).get("embedder", "auto")
    have_fe = importlib.util.find_spec("fastembed") is not None  # find_spec: importing loads onnxruntime
    if have_fe:
        add("telemetry embedder", True, f"fastembed (onnx), configured={want}")
    elif want == "fastembed":
        add("telemetry embedder", False, "embedder: fastembed but not installed -> uv sync --extra telemetry (or set embedder: auto|tfidf)", warn=True)
    else:
        add("telemetry embedder", True, "tfidf fallback (optional: uv sync --extra telemetry)")
    db_path = p["state_dir"] / "wsl_t3.db"
    if db_path.exists():
        try:
            st = Store(cfg)
            la = st.last_audit()
            audit_str = f"last_audit={round((time.time() - la['ts']) / 86400, 1)}d" if la else "last_audit=never"
            add("telemetry store", True,
                f"cursors={st.count_cursors()} signals={st.count_signals()} "
                f"candidates={len(st.clusters(status='candidate'))} {audit_str}")
            # surface DEGRADED-patch / audit-due notices here too (cheap variant: stored verdicts only,
            # never re-evaluates, so it stays offline-safe); fail-open like every other doctor check
            try:
                notices = telemetry.check_notices(cfg, st, cheap=True)
            except Exception:
                notices = []
            if notices:
                add("telemetry notices", False, "; ".join(notices)[:160], warn=True)
        except Exception as e:  # locked / corrupt DB must not crash doctor
            add("telemetry store", False, f"db unreadable: {str(e)[:100]}")
    else:
        add("telemetry store", False, "no sessions synced yet -> wsl-t3 log sync", warn=True)
    if not offline:
        rc, o = _run(["gh", "auth", "status"], 15)
        add("gh auth", rc == 0, o.splitlines()[0][:70] if o else "", warn=True)
        rc, o = _run(list(cfg["notion"]["wrapper"]) + ["nsb", "search", "--json", "--limit", "1", "wsl-t3-doctor-probe"], 40)
        add("Notion (nsb read probe)", rc == 0, "read ok" if rc == 0 else o[-120:], warn=True)
    return out
