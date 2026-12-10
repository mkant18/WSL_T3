"""context_manifest.md: <=800-token digest of harness + active projects. Read-only on sources; stat-based refresh."""
import hashlib
import json
import re
import subprocess
from collections import Counter
from pathlib import Path

from . import tokens

MARKERS = {"pyproject.toml": "py", "package.json": "node", "Cargo.toml": "rs", "go.mod": "go",
           "pubspec.yaml": "dart", "Package.swift": "swift", "build.gradle": "jvm"}


def _stat(p):
    try:
        return f"{p}:{Path(p).stat().st_mtime_ns}"
    except OSError:
        return f"{p}:-"


def _git_head(d: Path):
    h = d / ".git" / "HEAD"
    try:
        return h.read_text().strip() + _stat(d / ".git" / "logs" / "HEAD")
    except OSError:
        return "nogit" + _stat(d)


def _project_dirs(cfg):
    root = cfg["paths"]["projects_root"]
    ex = set(cfg["manifest"]["project_exclude"])
    allow = cfg["manifest"]["project_allowlist"]
    ds = [d for d in (sorted(root.iterdir()) if root.is_dir() else []) if d.is_dir() and not d.name.startswith(".") and d.name not in ex]
    return [d for d in ds if d.name in allow] if allow else ds


def fingerprint(cfg) -> str:
    p = cfg["paths"]
    parts = [_stat(p["skill_index"]), _stat(p["skill_sync"]), _stat(p["claude_dir"] / "settings.json"),
             _stat(p["claude_dir"] / "CLAUDE.md"), _stat(p["claude_json"]), str(cfg["manifest"])]
    parts += [d.name + _git_head(d) for d in _project_dirs(cfg)]
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def _jload(p):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return {}


def _last_commit(d: Path):
    try:
        r = subprocess.run(["git", "-C", str(d), "log", "-1", "--format=%cs"], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() or None
    except Exception:
        return None


def _purpose(d: Path) -> str:
    for n in ("README.md", "readme.md", "CLAUDE.md"):
        f = d / n
        if f.exists():
            for line in f.read_text(errors="ignore").splitlines()[:40]:
                s = line.strip()
                if len(s) > 25 and not s.startswith(("#", "!", "[", "`", "<", "|", "-", "*", ">")):
                    return re.sub(r"[*_`]", "", s)[:80]
    return ""


def _projects(cfg):
    rows = []
    for d in _project_dirs(cfg):
        date = _last_commit(d) or ""
        stack = ",".join(v for k, v in MARKERS.items() if (d / k).exists()) or "-"
        rows.append((date, d.name, stack, _purpose(d)))
    rows.sort(reverse=True)
    return rows[: cfg["manifest"]["max_projects"]]


def build(cfg) -> str:
    p = cfg["paths"]
    idx = _jload(p["skill_index"])
    names = [s["name"] for s in idx.get("skills", [])]
    sync = _jload(p["skill_sync"])
    fam = Counter(re.split(r"[-:_]", n)[0] for n in names)
    families = ",".join(f"{k}×{v}" for k, v in fam.most_common(14) if v > 1)
    cj = _jload(p["claude_json"])
    st = _jload(p["claude_dir"] / "settings.json")
    plug = sorted(d.name for d in (p["claude_dir"] / "plugins" / "data").glob("*") if d.is_dir())[:10]
    conv = []
    cm = p["claude_dir"] / "CLAUDE.md"
    if cm.exists():
        conv = [re.sub(r"[#*`]", "", l).strip()[:50] for l in cm.read_text().splitlines() if l.startswith("# ")][:4]
    lines = [  # (priority high=keep, text)
        (9, "# HARNESS (T3 Code + Claude Code, WSL)"),
        (9, f"skills[{len(names)} indexed; ~/.agents/skills]. core: {','.join(sync.get('tier1', [])[:15])}"),
        (6, f"skill families: {families}"),
        (8, f"mcp: {','.join(sorted(cj.get('mcpServers', {})))}; plugins: {','.join(plug)}"),
        (5, f"hooks: {','.join(sorted(st.get('hooks', {})))}; model: {st.get('model', '?')}"),
        (4, "claude.md sections: " + " | ".join(conv)),
        (9, "# ACTIVE PROJECTS (name|stack|last commit|purpose)"),
    ]
    for date, name, stack, purpose in _projects(cfg):
        lines.append((7, f"{name}|{stack}|{date}|{purpose}"))
    cap = cfg["manifest"]["max_tokens"]
    while tokens.count("\n".join(t for _, t in lines)) > cap:
        i = min(range(len(lines)), key=lambda j: (lines[j][0], -j))  # lowest priority, latest first
        if lines[i][0] >= 9:
            break
        lines.pop(i)
    text = "\n".join(t for _, t in lines)
    return tokens.trim(text, cap)


def ensure(cfg, force=False) -> tuple[str, bool]:
    """Returns (manifest_text, rebuilt). Stat-only when nothing changed."""
    sd = cfg["paths"]["state_dir"]
    f, meta = sd / "context_manifest.md", sd / "manifest.fp"
    fp = fingerprint(cfg)
    if not force and f.exists() and meta.exists() and meta.read_text() == fp:
        return f.read_text(), False
    text = build(cfg)
    f.write_text(text)
    meta.write_text(fp)
    return text, True


def overlaps(cfg, text: str, k=3) -> list[str]:
    """Local, zero-token: existing skills most similar to a candidate (name/desc word overlap)."""
    idx = _jload(cfg["paths"]["skill_index"]).get("skills", [])
    stop = {"with", "that", "this", "from", "your", "have", "will", "when", "use", "using", "into", "claude", "skill", "writer", "maker", "helper", "tool", "tools", "builder", "generator", "agent"}
    words = {w for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in stop}
    if not words:
        return []
    scored = []
    for s in idx:
        nm = set(re.findall(r"[a-z]{4,}", s["name"].lower()))
        ds = set(re.findall(r"[a-z]{4,}", s.get("description", "").lower()))
        sc = 4 * len(words & nm) + len(words & ds)
        if (nm & words) or len(words & ds) >= 3:
            scored.append((sc, s["name"], s.get("description", "")[:70]))
    scored.sort(reverse=True)
    return [f"{n}: {d}" for _, n, d in scored[:k]]
