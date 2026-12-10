"""wsl-t3 CLI: ingest | refresh-index | doctor | finalize."""
import argparse
import datetime
import json
import sys
import time

from . import acquire as acq
from . import config, cookies, doctor, enrich, extract, judge, manifest, notion, stage, tokens
from .store import Store


def _log(**kw):
    print("wsl-t3: " + " ".join(f"{k}={v}" for k, v in kw.items()), file=sys.stderr)


def _cached_result(sc, cfg, st, t0, rv, note="cached"):
    r = st.verdict("reel:" + sc)
    return {"reel": sc, "cached": True, "note": note, "llm_tokens": 0, "verdict": r["verdict"], "staged": r["staged"],
            "notion_ref": r["notion_ref"], "elapsed_ms": round((time.time() - t0) * 1000)}


def run_ingest(url, cfg, dry_run=False, force=False, backend=None, prepare=False, no_notion=False):
    t0 = time.time()
    st = Store(cfg)
    sc = acq.shortcode(url)
    if not force and st.verdict("reel:" + sc):
        return _cached_result(sc, cfg, st, t0, None)
    reel = st.reel(sc) if not force else None
    if not reel:
        reel = acq.acquire(url, cfg)
        text = reel["caption"] + "\n" + reel["transcript"]
        reel["candidates"] = extract.extract(text)
        st.put_reel(sc, reel["url"], reel)
    cands = reel["candidates"]
    fixture = reel.get("source") == "fixture"
    if not reel.get("resolved"):
        for c in [c for c in cands if c["type"] == "tool"][:12]:
            fn = enrich.resolve_tool(c["name"], st, fixture, strict=c["evidence"] in ("slide heading", "ocr-token"))
            if fn:
                c.update(type="repo", name=fn, url=f"https://github.com/{fn}")
        cands = [c for c in cands if not (c["type"] == "tool" and c["evidence"] == "ocr-token") and c["name"] not in ("Comment",)]
        reel["candidates"] = cands = list({c["name"].lower(): c for c in cands}.values())
        reel["resolved"] = True
        st.put_reel(sc, reel["url"], reel)
    # repo-level idempotency: every concrete candidate already judged -> reuse, 0 tokens
    concrete = [c for c in cands if c["type"] in ("repo", "skill", "mcp", "cli", "tool")]
    known = [st.verdict("cand:" + c["name"].lower()) for c in concrete]
    if not force and concrete and all(known):
        best = max(known, key=lambda k: k["verdict"]["fit"])
        v = best["verdict"]
        payload = notion.build_payload(cfg, reel, v, cands, {})
        st.put_verdict("reel:" + sc, v, 0, best["notion_ref"], best["staged"])
        return {"reel": sc, "cached": True, "note": "all candidates already evaluated", "llm_tokens": 0, "verdict": v,
                "staged": best["staged"], "notion_ref": best["notion_ref"], "payload": payload,
                "elapsed_ms": round((time.time() - t0) * 1000)}
    man, rebuilt = manifest.ensure(cfg)
    metas = {c["name"].lower(): enrich.repo_meta(c["name"], st, fixture) for c in cands if c["type"] == "repo"}
    ov_by = {c["name"]: manifest.overlaps(cfg, c["name"].replace("-", " ").replace("/", " "))
             for c in cands if c["type"] in ("skill", "mcp", "cli", "pattern", "tool", "repo")}
    ov = list(dict.fromkeys(o for v in ov_by.values() for o in v))[:3]
    digest = extract.digest(reel["caption"], reel["transcript"], cands, cfg["llm"]["budget"]["digest"], tokens.count)
    packet = judge.assemble(cfg, man, digest, cands, metas, ov)
    if prepare:
        return {"reel": sc, "prepare": True, "tokens": packet["tokens"], "total": packet["total"],
                "system": packet["system"], "user": packet["user"]}
    be = backend or cfg["llm"]["backend"]
    v, billed, used = judge.judge(cfg, be, packet, man, cands, metas, ov_by)
    return _finish(cfg, st, reel, cands, metas, v, billed, used, packet, dry_run, no_notion, t0, rv_rebuilt=rebuilt)


def _finish(cfg, st, reel, cands, metas, v, billed, used, packet, dry_run, no_notion, t0, rv_rebuilt=False):
    sc = reel["shortcode"]
    payload = notion.build_payload(cfg, reel, v, cands, metas)
    notion.validate_payload(cfg, payload)
    staged = stage.stage(cfg, reel, v, cands, metas, payload, datetime.date.today().isoformat())
    nres = None
    if not no_notion and (v["verdict"] != "skip" or cfg["notion"]["write_skips"]):
        nres = notion.write(cfg, payload, dry_run=dry_run)
    ref = (nres or {}).get("ref")  # dry-run still caches locally; Notion is untouched
    st.put_verdict("reel:" + sc, v, billed, ref, staged)
    for c in cands:
        if c["type"] in ("repo", "skill", "mcp", "cli"):
            st.put_verdict("cand:" + c["name"].lower(), v, billed, ref, staged)
    return {"reel": sc, "cached": False, "backend": used, "llm_tokens": billed, "prompt_tokens": packet["total"],
            "token_breakdown": packet["tokens"], "tokenizer": packet["method"], "candidates": [c["name"] for c in cands],
            "verdict": v, "payload": payload, "notion": nres, "staged": staged, "manifest_rebuilt": rv_rebuilt,
            "elapsed_ms": round((time.time() - t0) * 1000)}


def cmd_finalize(args, cfg):
    """Record a verdict produced by the calling model (T3 thread) from the --prepare packet. No extra LLM call."""
    t0 = time.time()
    st = Store(cfg)
    sc = args.shortcode
    reel = st.reel(sc)
    if not reel:
        raise SystemExit("unknown reel; run ingest --prepare first")
    raw = sys.stdin.read() if args.verdict == "-" else args.verdict
    v = judge.validate(json.loads(raw), cfg)
    cands = reel["candidates"]
    metas = {c["name"].lower(): enrich.repo_meta(c["name"], st, reel.get("source") == "fixture") for c in cands if c["type"] == "repo"}
    return _finish(cfg, st, reel, cands, metas, v, args.billed, "external", {"total": args.billed, "tokens": {}, "method": "caller"},
                   args.dry_run, args.no_notion, t0)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="wsl-t3", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ingest", help="ingest an Instagram Reel URL (or fixture://name)")
    a.add_argument("url")
    a.add_argument("--dry-run", action="store_true", help="no Notion writes; prints payload + nsb command")
    a.add_argument("--force", action="store_true")
    a.add_argument("--json", action="store_true")
    a.add_argument("--backend", choices=["auto", "anthropic", "heuristic", "mock"])
    a.add_argument("--prepare", action="store_true", help="emit the <=3k-token judging packet only (for a calling model)")
    a.add_argument("--no-notion", action="store_true")
    f = sub.add_parser("finalize", help="record a verdict JSON for a prepared reel")
    f.add_argument("shortcode")
    f.add_argument("verdict", help="JSON or - for stdin")
    f.add_argument("--billed", type=int, default=0, help="input tokens the caller spent")
    f.add_argument("--dry-run", action="store_true")
    f.add_argument("--no-notion", action="store_true")
    r = sub.add_parser("refresh-index", help="rebuild context_manifest.md if sources changed")
    r.add_argument("--force", action="store_true")
    k = sub.add_parser("cookies", help="export Instagram cookies from the dedicated Windows Chrome profile")
    k.add_argument("--login", action="store_true", help="open the profile once to log in")
    d = sub.add_parser("doctor", help="verify local dependencies")
    d.add_argument("--offline", action="store_true")
    d.add_argument("--install-skill", action="store_true", help="symlink the T3 skill into ~/.agents/skills")
    args = ap.parse_args(argv)
    cfg = config.load()
    if args.cmd == "ingest":
        res = run_ingest(args.url, cfg, args.dry_run, args.force, args.backend, args.prepare, args.no_notion)
    elif args.cmd == "finalize":
        res = cmd_finalize(args, cfg)
    elif args.cmd == "cookies":
        print(cookies.login(cfg) if args.login else json.dumps(cookies.export(cfg)))
        return 0
    elif args.cmd == "refresh-index":
        t0 = time.time()
        text, rebuilt = manifest.ensure(cfg, args.force)
        print(text)
        _log(manifest_tokens=tokens.count(text), rebuilt=rebuilt, elapsed_ms=round((time.time() - t0) * 1000))
        return 0
    else:
        if args.install_skill:
            print(doctor.install_skill(cfg))
        rows = doctor.checks(cfg, args.offline)
        for n, s, dt in rows:
            print(f"{s:>4}  {n:<26} {dt}")
        return 1 if any(s == "FAIL" for _, s, _ in rows) else 0
    if getattr(args, "json", False) or args.cmd == "finalize" or res.get("prepare"):
        print(json.dumps(res, indent=2, default=str))
    else:
        v = res["verdict"]
        print(f"{judge.LABELS[v['verdict']]}  fit={v['fit']}  {v['primary']}\n{v['summary']}")
        if res.get("staged"):
            print("staged:", res["staged"])
        if res.get("notion"):
            print("notion:", res["notion"]["mode"])
    _log(reel=res["reel"], cached=str(res.get("cached")).lower(), llm_tokens=res.get("llm_tokens", 0),
         elapsed_ms=res.get("elapsed_ms", 0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
