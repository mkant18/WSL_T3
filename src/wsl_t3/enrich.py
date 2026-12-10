"""GitHub metadata + README head via gh (deterministic, cached). Fixtures under fixtures/gh/."""
import json
import re
import subprocess
from urllib.parse import quote as urllib_quote

from .config import ROOT


def _clean_readme(t: str, limit_chars=1800) -> str:
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)
    t = re.sub(r"\[!\[.*?\]\(.*?\)\]\(.*?\)", "", t)
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"[#>*_|-]{2,}|^#+\s*", " ", t, flags=re.M)
    return re.sub(r"\s+", " ", t).strip()[:limit_chars]


def _gh(args):
    r = subprocess.run(["gh", "api", *args], capture_output=True, text=True, timeout=20)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[:200])
    return r.stdout


def resolve_tool(name: str, store, fixture=False, strict=False):
    """Deterministic name->repo lookup via GitHub search; accepts only a normalised exact-name match."""
    norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
    key = "search:" + ("s:" if strict else "") + norm(name)
    hit = store.repo(key, ttl=30 * 86400)
    if hit is not None:
        return hit.get("full_name")
    full = None
    if not fixture:
        try:
            q = urllib_quote(name.replace(" ", "-"))
            items = json.loads(_gh([f"search/repositories?q={q}+in:name&sort=stars&per_page=5"])).get("items", [])
            ok = lambda i: not strict or re.search(r"claude|skill|agent|mcp|llm|codex|prompt|writing|\bai\b", ((i.get("description") or "") + " ".join(i.get("topics", []))).lower())
            full = next((i["full_name"] for i in items if norm(i["name"]) in (norm(name), norm(name) + "skill", norm(name) + "skills") and ok(i)), None)
        except Exception:
            return None
    store.put_repo(key, {"full_name": full})
    return full


def repo_meta(full_name: str, store, fixture=False) -> dict:
    key = full_name.lower()
    hit = store.repo(key)
    if hit:
        return hit
    fx = ROOT / "fixtures" / "gh" / (full_name.replace("/", "__") + ".json")
    if fixture and fx.exists():
        meta = json.loads(fx.read_text())
    else:
        try:
            j = json.loads(_gh([f"repos/{full_name}"]))
            try:
                rd = _gh([f"repos/{full_name}/readme", "-H", "Accept: application/vnd.github.raw"])
            except Exception:
                rd = ""
            meta = {"full_name": j["full_name"], "description": j.get("description") or "",
                    "stars": j.get("stargazers_count", 0), "language": j.get("language"),
                    "topics": j.get("topics", [])[:6], "license": (j.get("license") or {}).get("spdx_id"),
                    "pushed_at": (j.get("pushed_at") or "")[:10], "archived": j.get("archived", False),
                    "readme": _clean_readme(rd)}
        except Exception as e:
            meta = {"full_name": full_name, "error": str(e)[:120], "readme": "", "description": ""}
    store.put_repo(key, meta)
    return meta
