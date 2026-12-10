"""wsl-t3 doctor: verifies local deps, env, Notion connectivity, T3 skill path."""
import os
import shutil
import subprocess
from pathlib import Path

from . import tokens
from .config import ROOT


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
        w = _which(c) or (str(ROOT / ".venv/bin/yt-dlp") if c == "yt-dlp" and (ROOT / ".venv/bin/yt-dlp").exists() else None)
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
    add("ANTHROPIC_API_KEY", bool(os.environ.get("ANTHROPIC_API_KEY")), "set" if os.environ.get("ANTHROPIC_API_KEY") else "unset -> heuristic judge (0 tokens); set for LLM verdicts", warn=True)
    for k in ("projects_root", "skill_index", "claude_dir", "t3_dir"):
        add(f"path {k}", p[k].exists(), str(p[k]), warn=(k == "t3_dir"))
    sk = ROOT / "skills" / "wsl-t3-ingest"
    link = p["skill_install_dir"] / "wsl-t3-ingest"
    add("T3 skill source", (sk / "SKILL.md").exists(), str(sk))
    add("T3 skill installed", link.exists() and link.resolve() == sk.resolve(), str(link) + ("" if link.exists() else "  (run: wsl-t3 doctor --install-skill)"), warn=True)
    if not offline:
        rc, o = _run(["gh", "auth", "status"], 15)
        add("gh auth", rc == 0, o.splitlines()[0][:70] if o else "", warn=True)
        rc, o = _run(list(cfg["notion"]["wrapper"]) + ["nsb", "search", "--json", "--limit", "1", "wsl-t3-doctor-probe"], 40)
        add("Notion (nsb read probe)", rc == 0, "read ok" if rc == 0 else o[-120:], warn=True)
    return out


def install_skill(cfg):
    """Canonical link in ~/.agents/skills, then one link per agent host pointing at it. Never overwrites."""
    src = ROOT / "skills" / "wsl-t3-ingest"
    canon = cfg["paths"]["skill_install_dir"] / "wsl-t3-ingest"
    msgs = []
    if not canon.exists() and not canon.is_symlink() and canon.parent.is_dir():
        # real dir + symlinked SKILL.md: skillindex.py's os.walk does not follow directory symlinks
        canon.mkdir()
        (canon / "SKILL.md").symlink_to(src / "SKILL.md")
        msgs.append(f"created  {canon}/SKILL.md -> {src}/SKILL.md")
    for dst, tgt in [(h / "wsl-t3-ingest", canon) for h in cfg["paths"].get("skill_hosts", [])]:
        if dst.is_symlink() or dst.exists():
            msgs.append(f"present  {dst}")
        elif not dst.parent.is_dir():
            msgs.append(f"skipped  {dst.parent} (no such host dir)")
        else:
            dst.symlink_to(tgt, target_is_directory=True)
            msgs.append(f"linked   {dst} -> {tgt}")
    return "\n".join(msgs)
