"""Repo profiles: local, 0-token. Recently active repos -> {domains, stack, goal, term freqs}; cheap per-item candidate selection.
Cache: state/repo_profiles.json, incremental per repo (git HEAD + README/CLAUDE.md/manifest-file mtimes)."""
import datetime
import json
import math
import re
import subprocess
from collections import Counter
from pathlib import Path

MARKERS = {"pyproject.toml": "py", "package.json": "node", "Cargo.toml": "rs", "go.mod": "go",
           "pubspec.yaml": "dart", "Package.swift": "swift", "build.gradle": "jvm"}
STACK_WORDS = {"py": ["python"], "node": ["typescript", "javascript", "node"], "rs": ["rust"], "go": ["golang"]}
DOCS = ("README.md", "readme.md", "CLAUDE.md")
STOP = set("""this that with from your have will when what which their there about would should could into than then them they these those
also more most some such only other over very just like each both been being were does done make made many much must need needs
using used uses use via per its it's you're can't don't etc the and for are not but all any can has had how may new one our out see
too two way who why yet get got let set run runs running code file files project repo repository tool tools data docs readme install
installation usage example examples http https com github license test tests build builds version""".split())
TOKEN = re.compile(r"[a-z][a-z0-9]{3,}")
FILES = DOCS + tuple(MARKERS)


def tok(text):
    return [w for w in TOKEN.findall(text.lower()) if w not in STOP]


def _stat(p):
    try:
        return f"{p}:{Path(p).stat().st_mtime_ns}"
    except OSError:
        return f"{p}:-"


def git_head(d: Path):
    try:
        return (d / ".git" / "HEAD").read_text().strip() + _stat(d / ".git" / "logs" / "HEAD")
    except OSError:
        return "nogit" + _stat(d)


def project_dirs(cfg):
    root = cfg["paths"]["projects_root"]
    ex = set(cfg["manifest"]["project_exclude"])
    allow = cfg["manifest"]["project_allowlist"]
    ds = [d for d in (sorted(root.iterdir()) if root.is_dir() else []) if d.is_dir() and not d.name.startswith(".") and d.name not in ex]
    return [d for d in ds if d.name in allow] if allow else ds


def last_commit(d: Path):
    try:
        r = subprocess.run(["git", "-C", str(d), "log", "-1", "--format=%cs"], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() or None
    except Exception:
        return None


def _fp(d: Path):
    return git_head(d) + "|" + "|".join(_stat(d / f) for f in FILES)


def _text(d: Path):
    parts = []
    for n in DOCS:
        f = d / n
        if f.exists():
            parts.append(f.read_text(errors="ignore")[:6000])
    try:
        pj = json.loads((d / "package.json").read_text())
        parts.append(f"{pj.get('description', '')} {' '.join(pj.get('keywords', []))}")
    except Exception:
        pass
    try:
        m = re.search(r'^description\s*=\s*"([^"]*)"', (d / "pyproject.toml").read_text(), re.M)
        parts.append(m.group(1) if m else "")
    except Exception:
        pass
    return "\n".join(parts)


def _goal(text, n=100):
    for line in text.splitlines()[:80]:
        s = line.strip()
        if len(s) > 25 and not s.startswith(("#", "!", "[", "`", "<", "|", "-", "*", ">", "---")):
            return re.sub(r"[*_`]", "", s)[:n]
    return ""


def domains_of(words, lex):
    """Domain tags whose lexicon has >=2 distinct hits in words (a set/Counter of terms)."""
    return sorted(dom for dom, ws in lex.items() if len({w for w in ws if w in words}) >= 2)


def _profile(d: Path, cfg, today):
    text = _text(d)
    tf = Counter(tok(d.name.replace("-", " ").replace("_", " ")) * 3 + tok(text))
    top = dict(tf.most_common(cfg["profiles"]["terms_per_repo"]))
    return {"name": d.name, "stack": ",".join(v for k, v in MARKERS.items() if (d / k).exists()) or "-", "last": last_commit(d) or "",
            "goal": _goal(text), "tf": top, "domains": domains_of(tf, cfg["profiles"]["domains"]), "fp": _fp(d), "at": today}


def _cache(cfg):
    return cfg["paths"]["state_dir"] / "repo_profiles.json"


def _load(cfg):
    try:
        return json.loads(_cache(cfg).read_text())
    except Exception:
        return {}


def ensure(cfg):
    """Profiles of recently active repos, newest first, <= max_repos. Re-reads only repos whose fingerprint changed."""
    P = cfg["profiles"]
    old, new, today = _load(cfg), {}, datetime.date.today().isoformat()
    for d in project_dirs(cfg):
        c = old.get(d.name)
        new[d.name] = c if c and c["fp"] == _fp(d) and c.get("v") == 1 else dict(_profile(d, cfg, today), v=1)
    if new != old:
        _cache(cfg).write_text(json.dumps(new))
    cut = (datetime.date.today() - datetime.timedelta(days=P["window_days"])).isoformat()
    live = sorted((p for p in new.values() if p["last"] and p["last"] >= cut), key=lambda p: (p["last"], p["name"]), reverse=True)
    return live[: P["max_repos"]]


def clusters(profs):
    out = {}
    for p in profs:
        for dom in p["domains"] or ["general"]:
            out.setdefault(dom, []).append(p["name"])
    return out


def status(cfg):
    """Read-only freshness report for doctor: (profiled repos, domain counts, oldest profile age days, stale repos)."""
    old = _load(cfg)
    dirs = {d.name: d for d in project_dirs(cfg)}
    today = datetime.date.today()
    cut = (today - datetime.timedelta(days=cfg["profiles"]["window_days"])).isoformat()
    live = sorted((p for p in old.values() if p["last"] and p["last"] >= cut and p["name"] in dirs), key=lambda p: (p["last"], p["name"]), reverse=True)[: cfg["profiles"]["max_repos"]]
    stale = [p["name"] for p in live if p["fp"] != _fp(dirs[p["name"]])]
    age = max((today - datetime.date.fromisoformat(p["at"])).days for p in live) if live else 0
    return len(live), {k: len(v) for k, v in clusters(live).items()}, age, stale


def line(p):
    return f"{p['name']}|{','.join(p['domains']) or '-'}|{p['stack']}|{' '.join(p['goal'].split()[:12])}"


def item_text(it, meta=None):
    m = meta or {}
    return " ".join([it["name"].replace("-", " ").replace("/", " "), it.get("desc") or "", it.get("evidence") or "", m.get("description") or "",
                     " ".join(m.get("topics") or []), (m.get("readme") or "")[:1500]])


def select(cfg, text, profs, n=None):
    """Top-N candidate repos for an item: IDF-weighted term overlap + domain bonus scaled by cluster size + stack hint.
    -> [{repo, score, fit, shared[<=4], domains}] best first; [] when nothing clears profiles.min_score."""
    P = cfg["profiles"]
    words = set(tok(text))
    if not words or not profs:
        return []
    N = len(profs)
    df = Counter(w for p in profs for w in p["tf"])
    idf = lambda w: math.log(1 + N / df[w])
    idom = set(domains_of(words, P["domains"])) | {dom for dom, ws in P["domains"].items() if len(words & set(ws)) >= 1}
    size = {k: len(v) for k, v in clusters(profs).items()}
    out = []
    for p in profs:
        shared = sorted((w for w in words if w in p["tf"]), key=lambda w: -idf(w) * min(p["tf"][w], 3))
        sc = sum(idf(w) * (1 + math.log(min(p["tf"][w], 5))) for w in shared)
        dm = [d for d in p["domains"] if d in idom]
        sc += sum(P["domain_bonus"] * (1 + math.log(size.get(d, 1))) for d in dm)
        sc += sum(1 for s in p["stack"].split(",") for w in STACK_WORDS.get(s, []) if w in words)
        if sc >= P["min_score"]:
            out.append({"repo": p["name"], "score": round(sc, 2), "fit": max(20, min(75, round(20 + 6 * sc))), "shared": shared[:4], "domains": dm})
    out.sort(key=lambda x: (-x["score"], x["repo"]))
    return out[: n or P["top_n"]]
