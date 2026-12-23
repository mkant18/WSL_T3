"""wsl-t3 CLI: ingest | refresh-index | doctor | finalize | log | audit | evaluate."""
import argparse
import contextlib
import datetime
import json
import subprocess
import sys
import time
from pathlib import Path

from . import acquire as acq
from . import apply as applymod
from . import audit, cluster, config, cookies, doctor, enrich, extract, harness, judge, manifest, notion, profiles, prompt_shim, resources, stage, telemetry, tokens
from . import items as items_mod
from .store import Store


def _log(**kw):
    print("wsl-t3: " + " ".join(f"{k}={v}" for k, v in kw.items()), file=sys.stderr)


def _best(children):
    judged = [c for c in children if c.get("verdict")]
    return max(judged, key=lambda c: c["verdict"]["fit"]) if judged else None


def _writable(cfg, c):
    v = c.get("verdict")
    return bool(v) and (v["verdict"] != "skip" or cfg["notion"]["write_skips"] or c["type"] == "practice")  # practices always get a note


def _sync(cfg, st, reel, items, dry_run, no_notion, seen_links=True):
    """Parent note first, then one note per item (children link back). Idempotent: items/reels with a ref are never rewritten."""
    sc = reel["shortcode"]
    children = [dict(it, notion_ref=(st.item(it["key"]) or {}).get("notion_ref")) for it in items]
    pv = st.verdict("reel:" + sc)
    parent_ref = pv["notion_ref"] if pv else None
    out = {"parent": None, "items": {}, "appended": []}
    if no_notion:
        return out, parent_ref
    pp = notion.parent_payload(cfg, reel, children)
    notion.validate_payload(cfg, pp)
    if not parent_ref:
        out["parent"] = notion.write(cfg, pp, dry_run)
        parent_ref = out["parent"].get("ref") or None
    else:
        out["parent"] = {"mode": "exists", "payload": pp, "ref": parent_ref}
    for c in children:
        if not _writable(cfg, c):
            continue
        v = c["verdict"]
        meta = c.get("meta")
        if c.get("notion_ref"):
            if c.get("seen") and seen_links:
                out["appended"].append(notion.append_seen(cfg, c["notion_ref"], f"Seen again in {reel['url']} (parent: {notion.ref_url(parent_ref)})", dry_run))
            continue
        p = notion.item_payload(cfg, reel, c, v, meta, parent_ref, [r for r in st.seen_in(c["key"], sc)])
        w = notion.write(cfg, p, dry_run)
        out["items"][c["key"]] = w
        if w.get("ref"):
            st.set_item(c["key"], notion_ref=w["ref"])
    return out, parent_ref


def _result(cfg, st, reel, items, nres, billed, t0, **kw):
    best = _best(items)
    return {"reel": reel["shortcode"], "llm_tokens": billed, "verdict": best["verdict"] if best else None, "best": best["name"] if best else None,
            "items": [{"key": i["key"], "type": i["type"], "name": i["name"], "status": i["status"], "seen": bool(i.get("seen")),
                       "verdict": (i.get("verdict") or {}).get("verdict"), "fit": (i.get("verdict") or {}).get("fit"),
                       "repos": (i.get("verdict") or {}).get("repos", []), "targets": (i.get("verdict") or {}).get("targets", []),
                       "summary": (i.get("verdict") or {}).get("summary"), "note": (i.get("verdict") or {}).get("note"), "staged": i.get("staged"),
                       "notion": (nres["items"].get(i["key"]) or {}).get("mode") if nres else None} for i in items],
            "candidates": [i["name"] for i in items], "notion": nres["parent"] if nres else None, "notion_items": nres["items"] if nres else {},
            "appended": nres["appended"] if nres else [], "payload": (nres["parent"] or {}).get("payload") if nres else None,
            "staged": [i["staged"] for i in items if i.get("staged")], "elapsed_ms": round((time.time() - t0) * 1000), **kw}


def _load_items(st, sc):
    its = []
    for r in st.reel_items(sc):
        its.append(dict(r, evidence=r["data"].get("evidence", ""), desc=r["data"].get("desc"), verdict=r["verdict"]))
    return its


def _cached(cfg, st, reel, sc, t0, dry_run, no_notion):
    items = _load_items(st, sc)
    nres, parent_ref = _sync(cfg, st, reel, items, dry_run, no_notion, seen_links=False)  # writes only what is still missing (0 tokens)
    pv = st.verdict("reel:" + sc)
    if not dry_run and parent_ref and parent_ref != pv["notion_ref"]:
        st.put_verdict("reel:" + sc, pv["verdict"], 0, parent_ref, pv["staged"])
    return _result(cfg, st, reel, items, nres, 0, t0, cached=True, note="cached")


def _rp(cfg, profs, it):
    """Candidate repos for an item (local, 0 tokens). Practices target the harness, not a repo."""
    return [] if it["type"] == "practice" else profiles.select(cfg, profiles.item_text(it, it.get("meta")), profs)


def run_ingest(url, cfg, dry_run=False, force=False, backend=None, prepare=False, no_notion=False):
    t0 = time.time()
    st = Store(cfg)
    sc = acq.shortcode(url)
    reel = st.reel(sc) if not force else None
    if not force and reel and st.verdict("reel:" + sc) and st.reel_items(sc):  # processed under the v2 (multi-item) schema
        return _cached(cfg, st, reel, sc, t0, dry_run, no_notion)
    if not reel:
        reel = acq.acquire(url, cfg)
        reel["candidates"] = extract.extract(reel["caption"] + "\n" + reel["transcript"])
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
    legacy = st.verdict("reel:" + sc)  # pre-v2 single-verdict record: keep its Notion note as the parent
    items = items_mod.build(reel)
    pending = []
    for it in items:
        row = st.item(it["key"])
        it["seen"] = bool(row) and row["first_reel"] != sc
        if not row:
            st.put_item(it, sc)
        it["known"] = bool(row and row["verdict"]) and not force
        if it["status"] == "new" and not it["known"]:
            pending.append(it)
    fixture_meta = lambda it: enrich.repo_meta(it["name"], st, fixture) if it["type"] == "repo" and it["status"] == "new" else None
    for it in items:
        it["meta"] = fixture_meta(it)
    man, rebuilt = manifest.ensure(cfg) if pending else ("", False)
    profs = profiles.ensure(cfg) if pending else []
    rows = []
    for n, it in enumerate(pending, 1):
        from .items import SYN
        text = (it["name"] + " " + SYN.get(it["name"], "")) if it["type"] == "practice" else it["name"].replace("-", " ").replace("/", " ")
        rows.append({"id": n, "item": it, "meta": it["meta"], "ov": manifest.overlaps(cfg, text), "rp": _rp(cfg, profs, it)})
    named = [{"type": i["type"], "name": i["name"]} for i in items if i["type"] != "practice"]
    digest = extract.digest(reel["caption"], reel["transcript"], named, cfg["llm"]["budget"]["digest"], tokens.count) if pending else ""
    packet = judge.assemble(cfg, man, digest, rows) if pending else {"system": "", "user": "", "tokens": {}, "total": 0, "method": tokens.method()}
    if prepare:
        return {"reel": sc, "prepare": True, "tokens": packet["tokens"], "total": packet["total"], "system": packet["system"], "user": packet["user"],
                "ids": {r["id"]: r["item"]["key"] for r in rows}, "candidates": {r["id"]: [c["repo"] for c in r["rp"]] for r in rows}}
    be = backend or cfg["llm"]["backend"]
    verdicts, billed, used = judge.judge(cfg, be, packet, man, rows)
    return _finish(cfg, st, reel, items, verdicts, billed, used, packet, dry_run, no_notion, t0, legacy, rebuilt,
                   cached=not pending, note="all items already evaluated (0 tokens)" if not pending else "")


def _finish(cfg, st, reel, items, verdicts, billed, used, packet, dry_run, no_notion, t0, legacy=None, rebuilt=False, cached=False, note=""):
    sc, today = reel["shortcode"], datetime.date.today().isoformat()
    for it in items:
        v = verdicts.get(it["key"])
        if v:
            it["verdict"], it["status"] = v, "judged"
            st.set_item(it["key"], status="judged", verdict=v, llm_tokens=0)
        elif it["known"]:
            it["verdict"], it["status"] = st.item(it["key"])["verdict"], "judged"
        else:
            st.set_item(it["key"], status=it["status"])
        it["staged"] = (st.item(it["key"]) or {}).get("staged")
        if v and not it["staged"]:
            p = notion.item_payload(cfg, reel, it, v, it.get("meta"), None, ())
            notion.validate_payload(cfg, p)
            it["staged"] = stage.stage(cfg, reel, it, v, it.get("meta"), p, today)
            if it["staged"]:
                st.set_item(it["key"], staged=it["staged"])
    # parent record BEFORE linking so a crash mid-way re-processes the reel (idempotent)
    best = _best(items) or {"verdict": judge.validate({"verdict": "park", "fit": 0, "summary": "no judged items"}, cfg), "staged": None}
    st.put_verdict("reel:" + sc, best["verdict"], billed, (legacy or {}).get("notion_ref"), best.get("staged"))
    for it in items:
        st.link(sc, it["key"], it["pos"], it["seen"])
    nres, parent_ref = _sync(cfg, st, reel, items, dry_run, no_notion)
    if parent_ref:
        st.put_verdict("reel:" + sc, best["verdict"], billed, parent_ref, best.get("staged"))
    return _result(cfg, st, reel, items, nres, billed, t0, cached=cached, note=note, backend=used, prompt_tokens=packet["total"],
                   token_breakdown=packet["tokens"], tokenizer=packet["method"], manifest_rebuilt=rebuilt)


def cmd_finalize(args, cfg):
    """Record verdicts produced by the calling model (T3 thread) from the --prepare packet. No extra LLM call."""
    t0 = time.time()
    st = Store(cfg)
    sc = args.shortcode
    reel = st.reel(sc)
    if not reel:
        raise SystemExit("unknown reel; run ingest --prepare first")
    raw = json.loads(sys.stdin.read() if args.verdict == "-" else args.verdict)
    items = items_mod.build(reel)
    ids = {int(k): v for k, v in (json.loads(args.ids) if args.ids else {}).items()}
    pending = [i for i in items if i["status"] == "new" and not (st.item(i["key"]) or {}).get("verdict")]
    ids = ids or {n: i["key"] for n, i in enumerate(pending, 1)}
    for it in items:
        row = st.item(it["key"])
        it["seen"] = bool(row) and row["first_reel"] != sc
        it["known"] = bool(row and row["verdict"])
        if not row:
            st.put_item(it, sc)
        it["meta"] = enrich.repo_meta(it["name"], st, reel.get("source") == "fixture") if it["type"] == "repo" and it["status"] == "new" else None
    profs, by_key, verdicts = profiles.ensure(cfg), {i["key"]: i for i in items}, {}
    for x in raw:  # same deterministic candidate set the --prepare packet offered
        key = ids.get(int(x.get("i", -1)))
        if key in by_key:
            verdicts[key] = judge.validate(x, cfg, by_key[key]["name"], judge.cands({"rp": _rp(cfg, profs, by_key[key])}))
    return _finish(cfg, st, reel, items, verdicts, args.billed, "external", {"total": args.billed, "tokens": {}, "method": "caller"},
                   args.dry_run, args.no_notion, t0, st.verdict("reel:" + sc))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="wsl-t3", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    j = sub.add_parser("journey", help="opt-in real journey evidence capture and freshness check")
    js = j.add_subparsers(dest="journey_cmd", required=True)
    jr = js.add_parser("run", help="capture one real argv execution; never evaluates a shell")
    jr.add_argument("--contract", required=True)
    jr.add_argument("--receipt", required=True)
    jr.add_argument("--phase", choices=["base", "red", "sensitivity", "green"], default="green")
    jr.add_argument("--timeout", type=float, default=300)
    jr.add_argument("--base", default=None, help="baseline commit (new receipt: HEAD; subsequent runs: pinned base)")
    jr.add_argument("argv", nargs=argparse.REMAINDER)
    jc = js.add_parser("check", help="validate evidence without running commands")
    jc.add_argument("--receipt", required=True)
    jc.add_argument("--tier", choices=["tier1", "tier2"])
    a = sub.add_parser("ingest", help="ingest an Instagram Reel URL (or fixture://name)")
    a.add_argument("url")
    a.add_argument("--dry-run", action="store_true", help="no Notion writes; prints payload + nsb command")
    a.add_argument("--force", action="store_true")
    a.add_argument("--json", action="store_true")
    a.add_argument("--backend", choices=["auto", *judge.PRESETS, *judge.OFFLINE])
    a.add_argument("--prepare", action="store_true", help="emit the <=3k-token judging packet only (for a calling model)")
    a.add_argument("--no-notion", action="store_true")
    f = sub.add_parser("finalize", help="record a verdict JSON for a prepared reel")
    f.add_argument("shortcode")
    f.add_argument("verdict", help="JSON or - for stdin")
    f.add_argument("--ids", help="JSON {row id: item key} from the --prepare packet (default: pending items in order)")
    f.add_argument("--billed", type=int, default=0, help="input tokens the caller spent")
    f.add_argument("--dry-run", action="store_true")
    f.add_argument("--no-notion", action="store_true")
    r = sub.add_parser("refresh-index", help="rebuild context_manifest.md if sources changed")
    r.add_argument("--force", action="store_true")
    k = sub.add_parser("cookies", help="export Instagram cookies from the dedicated Windows Chrome profile")
    k.add_argument("--login", action="store_true", help="open the profile once to log in")
    i = sub.add_parser("install", help="put wsl-t3 on PATH and symlink managed skills/instructions into agent hosts")
    i.add_argument("--dry-run", action="store_true")
    sub.add_parser("sync", help="git pull --ff-only main, refresh manifest, relink, verify")
    ap_ = sub.add_parser("apply", help="staged/<date>-<slug> -> upgrade/<slug> worktree -> verify.sh -> PR")
    ap_.add_argument("slug")
    ap_.add_argument("--pr", action="store_true", help="push + gh pr create (default)")
    ap_.add_argument("--local-only", action="store_true", help="no push, no PR")
    rb = sub.add_parser("rollback", help="drop an unmerged apply, or open a revert branch/PR for a merged one")
    rb.add_argument("ref", help="slug or commit")
    rb.add_argument("--local-only", action="store_true")
    d = sub.add_parser("doctor", help="verify local dependencies")
    d.add_argument("--offline", action="store_true")
    d.add_argument("--install-skill", action="store_true", help="alias of: wsl-t3 install")
    lg = sub.add_parser("log", help="telemetry sync, status, and clustering")
    lg_sub = lg.add_subparsers(dest="log_cmd", required=True)
    ls = lg_sub.add_parser("sync", help="incrementally sync session JSONL telemetry")
    ls.add_argument("--quiet", action="store_true")
    ls.add_argument("--json", action="store_true")
    lst = lg_sub.add_parser("status", help="show telemetry health score, skill ROI, and candidate clusters")
    lst.add_argument("--days", type=int, default=7)
    lst.add_argument("--json", action="store_true")
    lc = lg_sub.add_parser("cluster", help="embed and cluster telemetry signals")
    lc.add_argument("--embedder", choices=["auto", "fastembed", "tfidf"], default=None)
    lc.add_argument("--threshold", type=float, default=None)
    lc.add_argument("--json", action="store_true")
    ll = lg_sub.add_parser("label", help="record ground-truth polarity label for a telemetry window_hash")
    ll.add_argument("window_hash")
    ll.add_argument("polarity", choices=["FRICTION", "WIN", "NEUTRAL"])
    ll.add_argument("--trigger", default="")
    ll.add_argument("--split", choices=["dev", "held"], default=None)
    ll.add_argument("--notes", default="")
    ll.add_argument("--json", action="store_true")
    lg_sub.add_parser("notice", help="print 1-line SessionStart notice if a patch is DEGRADED or audit is due")
    au = sub.add_parser("audit", help="prepare or run weekly harness telemetry audit")
    au.add_argument("--prepare", action="store_true")
    au.add_argument("--days", type=int, default=7)
    au.add_argument("--backend", choices=["auto", *judge.PRESETS, *judge.OFFLINE], default="auto")
    au.add_argument("--embedder", choices=["auto", "fastembed", "tfidf"], default=None)
    au.add_argument("--dry-run", action="store_true")
    au.add_argument("--no-notion", action="store_true")
    au.add_argument("--json", action="store_true")
    af = sub.add_parser("audit-finalize", help="validate and stage audit proposals JSON")
    af.add_argument("proposals", help="JSON array string or - for stdin")
    af.add_argument("--billed", type=int, default=0)
    af.add_argument("--days", type=int, default=7)
    af.add_argument("--dry-run", action="store_true")
    af.add_argument("--no-notion", action="store_true")
    ad = sub.add_parser("audit-dismiss", help="dismiss a candidate friction cluster")
    ad.add_argument("cluster_id", type=int)
    ad.add_argument("--reason", default="")
    ev = sub.add_parser("evaluate", help="evaluate pre/post health for a merged audit patch")
    ev.add_argument("slug")
    ev.add_argument("--since", default=None)
    ev.add_argument("--min-turns", type=int, default=None)
    ev.add_argument("--json", action="store_true")
    sh = sub.add_parser("shim", help="prompt best-practices shim: test, run, list, enable/disable, clear-cache")
    sh_sub = sh.add_subparsers(dest="shim_cmd", required=True)
    sh_t = sh_sub.add_parser("test", help="dry-run the prompt shim on a prompt")
    sh_t.add_argument("prompt", help="prompt text (or - to read stdin)")
    sh_t.add_argument("--offline", action="store_true", help="skip Layer-2 Jev classification")
    sh_t.add_argument("--mode", choices=["fallback", "augment", "off"], default=None, help="override Jev mode")
    sh_t.add_argument("--no-cache", action="store_true", help="bypass L2 Jev cache")
    sh_t.add_argument("--json", action="store_true")
    sh_r = sh_sub.add_parser("run", help="run as a host hook (reads JSON/text from stdin)")
    sh_r.add_argument("--host", choices=["claude", "codex", "antigravity", "hermes", "pi", "raw"], default="claude")
    sh_r.add_argument("--offline", action="store_true")
    sh_l = sh_sub.add_parser("list", help="list configured intents and practices")
    sh_l.add_argument("--json", action="store_true")
    sh_en = sh_sub.add_parser("enable", help="enable a practice or intent in prompt_practices.yaml")
    sh_en.add_argument("name")
    sh_di = sh_sub.add_parser("disable", help="disable a practice or intent in prompt_practices.yaml")
    sh_di.add_argument("name")
    sh_rv = sh_sub.add_parser("review", help="deterministic shim review: budget, corpus replay, injection log, per-practice effect")
    sh_rv.add_argument("--days", type=int, default=14)
    sh_rv.add_argument("--candidate", default=None, help="staged candidate rules YAML to gate instead of the live rules")
    sh_rv.add_argument("--corpus", default=None, help="labeled JSONL (default fixtures/shim_corpus/shim_corpus.jsonl)")
    sh_rv.add_argument("--json", action="store_true")
    sh_vr = sh_sub.add_parser("verify", help="verify 100%% element coverage, cwd/ponytail rules, and all 5 host adapters")
    sh_vr.add_argument("--corpus", default=None)
    sh_vr.add_argument("--json", action="store_true")
    sh_ut = sh_sub.add_parser("utilization", help="show per-element firing, silent host hook gaps, and behavioral adherence")
    sh_ut.add_argument("--days", type=int, default=14)
    sh_ut.add_argument("--json", action="store_true")
    sh_sub.add_parser("clear-cache", help="clear the L2 Jev prompt-shim SQLite cache")
    mem = sub.add_parser("memory", help="shared local SQLite + FTS5 knowledge graph memory (L0/L1/L2)")
    mem_sub = mem.add_subparsers(dest="mem_cmd", required=True)
    m_st = mem_sub.add_parser("stats", help="show entity, relation, and observation counts")
    m_st.add_argument("--json", action="store_true")
    m_se = mem_sub.add_parser("search", help="L0 compact entity search")
    m_se.add_argument("query", nargs="?", default="")
    m_se.add_argument("--scope", default=None)
    m_se.add_argument("--type", dest="entity_type", default=None)
    m_se.add_argument("--limit", type=int, default=10)
    m_se.add_argument("--json", action="store_true")
    m_ov = mem_sub.add_parser("overview", help="L1 entity overview (1-hop relations + top facts)")
    m_ov.add_argument("entity_id")
    m_ov.add_argument("--json", action="store_true")
    m_tr = mem_sub.add_parser("traverse", help="L2 multi-hop graph traversal (1..3 hops)")
    m_tr.add_argument("entity_id")
    m_tr.add_argument("--depth", type=int, default=2)
    m_tr.add_argument("--direction", choices=["out", "in", "both"], default="both")
    m_tr.add_argument("--json", action="store_true")
    m_pr = mem_sub.add_parser("prune", help="archive stale unreferenced entities")
    m_pr.add_argument("--stale-days", type=int, default=90)
    m_pr.add_argument("--dry-run", action="store_true")
    m_pr.add_argument("--json", action="store_true")
    m_im = mem_sub.add_parser("import", help="one-way import of local host markdown memory notes")
    m_im.add_argument("--from", dest="src", choices=["claude", "hermes"], required=True)
    m_im.add_argument("--dir", dest="src_dir", default=None)
    m_im.add_argument("--json", action="store_true")
    sh_opt = sh_sub.add_parser("opt", help="closed-loop bounded prompt-shim optimizer (prepare / finalize)")
    sh_opt_sub = sh_opt.add_subparsers(dest="shim_opt_cmd", required=True)
    sho_p = sh_opt_sub.add_parser("prepare", help="build <=4k-token shim optimization packet")
    sho_p.add_argument("--days", type=int, default=14)
    sho_p.add_argument("--corpus", default=None)
    sho_f = sh_opt_sub.add_parser("finalize", help="apply bounded shim edits, gate, and stage")
    sho_f.add_argument("edits", help="JSON array string or - for stdin")
    sho_f.add_argument("--days", type=int, default=14)
    sho_f.add_argument("--epoch", type=int, default=1)
    sho_f.add_argument("--slug", default=None)
    sho_f.add_argument("--corpus", default=None)
    sho_f.add_argument("--dry-run", action="store_true")

    sko = sub.add_parser("skillopt", help="SkillOpt bounded text-space skill optimizer")
    sko_sub = sko.add_subparsers(dest="skillopt_cmd", required=True)
    sko_p = sko_sub.add_parser("prepare", help="build <=4k-token SkillOpt packet for a skill")
    sko_p.add_argument("skill")
    sko_p.add_argument("--days", type=int, default=14)
    sko_p.add_argument("--epoch", type=int, default=1)
    sko_p.add_argument("--corpus", default=None)
    sko_f = sko_sub.add_parser("finalize", help="apply bounded edits, run strict ratchet gate, and stage")
    sko_f.add_argument("skill")
    sko_f.add_argument("edits", help="JSON array string or - for stdin")
    sko_f.add_argument("--epoch", type=int, default=1)
    sko_f.add_argument("--corpus", default=None)
    sko_f.add_argument("--dry-run", action="store_true")
    sko_l = sko_sub.add_parser("lint", help="zero-cost static skill lint")
    sko_l.add_argument("skill")
    sko_e = sko_sub.add_parser("eval", help="evaluate a skill against the dev/held skill corpus")
    sko_e.add_argument("skill")
    sko_e.add_argument("--corpus", default=None)
    sko_s = sko_sub.add_parser("slow", help="epoch-end slow/meta update for a skill")
    sko_s.add_argument("skill")
    sko_s.add_argument("guidance", help="longitudinal guidance text or - for stdin")
    sko_s.add_argument("--epoch", type=int, default=1)
    sko_s.add_argument("--corpus", default=None)
    sko_s.add_argument("--dry-run", action="store_true")

    topt = sub.add_parser("telemetry-opt", help="self-improving telemetry detector & threshold optimizer")
    topt_sub = topt.add_subparsers(dest="topt_cmd", required=True)
    topt_p = topt_sub.add_parser("prepare", help="build <=4k-token telemetry optimization packet")
    topt_p.add_argument("--days", type=int, default=7)
    topt_e = topt_sub.add_parser("eval", help="evaluate current telemetry_rules.yaml precision/recall")
    topt_e.add_argument("--labels", default=None)
    topt_f = topt_sub.add_parser("finalize", help="apply bounded telemetry rule edits, gate, and stage")
    topt_f.add_argument("edits", help="JSON array string or - for stdin")
    topt_f.add_argument("--epoch", type=int, default=1)
    topt_f.add_argument("--slug", default=None)
    topt_f.add_argument("--dry-run", action="store_true")

    slp = sub.add_parser("sleep", help="unified SkillOpt-Sleep self-improvement loop across all 4 pillars")
    slp.add_argument("--pillar", choices=["all", "skill", "shim", "harness", "telemetry"], default="all")
    slp.add_argument("--skill", default=None)
    slp.add_argument("--days", type=int, default=14)
    slp.add_argument("--epoch", type=int, default=1)
    slp.add_argument("--prepare", action="store_true", help="build <=4k-token combined sleep packet (default)")
    slp.add_argument("--no-issues", action="store_true", help="skip filing GitHub issues for DEGRADED patches")
    slp.add_argument("--dry-run", action="store_true")
    slp.add_argument("--json", action="store_true")
    for parser in (ls, lc, au, slp):
        parser.add_argument("--background", action="store_true", help="queue optional work during memory pressure; foreground is always allowed")
    rs = sub.add_parser("resources", help="bounded memory diagnostics, deferred work, and safe scratch storage")
    rs_sub = rs.add_subparsers(dest="resources_cmd", required=True)
    rs_status = rs_sub.add_parser("status")
    rs_status.add_argument("--kernel", action="store_true", help="include recent kernel warnings (2s timeout; no sudo)")
    rs_resume = rs_sub.add_parser("resume", help="retry at most one queued optional job")
    rs_resume.add_argument("--force", action="store_true", help="explicitly bypass pressure and retry backoff")
    rs_sub.add_parser("cleanup", help="remove old, unlocked owned scratch artifacts")
    pl = sub.add_parser("plugins", help="third-party host plugins from harness/plugins.yaml: status (read-only) or install via each host's native manager")
    pl.add_argument("action", choices=["status", "install"])
    pl.add_argument("--only", help="one plugin name")
    pl.add_argument("--host", choices=["claude", "codex", "antigravity"])
    sec = sub.add_parser("security", help="local, diff-bound security checks (no model calls)")
    sec_sub = sec.add_subparsers(dest="security_cmd", required=True)
    for command in ("assess", "check", "validate"):
        parser = sec_sub.add_parser(command)
        parser.add_argument("--repo", type=Path, default=Path.cwd())
        parser.add_argument("--base", default="HEAD")
        parser.add_argument("--head", default=None, help="committed target; otherwise working tree")
        parser.add_argument("--staged", action="store_true", help="scan index blobs, not working files")
        parser.add_argument("--task", default="")
        parser.add_argument("--tier", choices=("tier0", "tier1", "tier2"))
        parser.add_argument("--audit", action="store_true", help="allow existing native dependency auditor/network, never install")
        if command == "check":
            parser.add_argument("--deterministic-only", action="store_true",
                                help="CI lightweight gate; missing LLM review remains incomplete in output")
        if command == "assess":
            parser.add_argument("--packet", action="store_true", help="include bounded sanitized review context")
        if command == "validate":
            parser.add_argument("report", help="independent reviewer JSON")
            parser.add_argument("--waiver", help="explicit human waiver JSON, at most 7 days")
    args = ap.parse_args(argv)
    if args.cmd == "journey":
        from . import journey
        try:
            if args.journey_cmd == "check":
                code, result = journey.check(args.receipt, tier=args.tier)
            else:
                command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
                code, result = journey.run(args.receipt, args.contract, command, phase=args.phase,
                                           timeout=args.timeout, base=args.base)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as e:
            code, result = 2, {"status": "blocked", "error": str(e)}
        print(json.dumps(result, indent=2))
        return code
    if args.cmd == "security":
        from . import security_review as security
        options = dict(task=args.task, tier=args.tier, base=args.base, head=args.head, staged=args.staged, audit=args.audit)
        try:
            if args.security_cmd == "validate":
                result = security.validate(args.repo, security.load_report(args.report),
                                           waiver=security.load_report(args.waiver) if args.waiver else None, **options)
            else:
                result = security.assess(args.repo, **options)
                if args.security_cmd == "assess" and args.packet and result.get("tree_digest"):
                    security.add_packet(args.repo, result, base=args.base, head=args.head, staged=args.staged)
        except security.Incomplete as exc:
            result = {"status": "incomplete", "coverage_gaps": [str(exc)]}
        print(security.safe_json(result))
        lightweight = (args.security_cmd == "check" and args.deterministic_only and
                       result.get("tree_digest") and result["status"] != "blocked" and
                       set(result.get("coverage_gaps", [])) <= {"independent-security-review-required", "dependency-audit-unavailable"})
        return 0 if result["status"] in ("pass", "skipped", "waived") or args.security_cmd == "assess" or lightweight else 1
    cfg = config.load()
    if getattr(args, "background", False):
        raw = list(sys.argv[1:] if argv is None else argv)
        raw = [a for a in raw if not (a.startswith("--") and "--background".startswith(a))]
        result = resources.run_optional(cfg, raw, main)
        print(json.dumps(result), file=sys.stderr)
        return 0
    if args.cmd == "resources":
        from . import safe_temp
        if args.resources_cmd == "status":
            result = {"sample": resources.status(cfg), "pending": resources.pending(cfg)}
            if args.kernel:
                result["kernel"] = resources.kernel_warnings(cfg)
        elif args.resources_cmd == "resume":
            with contextlib.redirect_stdout(sys.stderr):
                result = resources.resume(cfg, main, force=args.force)
        elif args.resources_cmd == "cleanup":
            result = {"removed": safe_temp.cleanup(cfg)}
        print(json.dumps(result, indent=2))
        return 0
    if args.cmd == "ingest":
        res = run_ingest(args.url, cfg, args.dry_run, args.force, args.backend, args.prepare, args.no_notion)
    elif args.cmd == "finalize":
        res = cmd_finalize(args, cfg)
    elif args.cmd == "cookies":
        print(cookies.login(cfg) if args.login else json.dumps(cookies.export(cfg)))
        return 0
    elif args.cmd == "install":
        print(harness.install(cfg, args.dry_run))
        return 0
    elif args.cmd == "sync":
        return harness.sync(cfg)
    elif args.cmd == "plugins":
        from . import plugins
        try:
            lines = plugins.run_plugins(cfg, apply=args.action == "install", only=args.only, host=args.host)
        except ValueError as e:
            raise SystemExit(str(e))
        print("\n".join(lines))
        return 1 if any(" FAILED:" in x for x in lines) else 0
    elif args.cmd == "apply":
        return applymod.apply(cfg, args.slug, args.local_only)
    elif args.cmd == "rollback":
        return applymod.rollback(cfg, args.ref, args.local_only)
    elif args.cmd == "refresh-index":
        t0 = time.time()
        text, rebuilt = manifest.ensure(cfg, args.force)
        print(text)
        n, doms, age, stale = profiles.status(cfg)
        print(f"# profiles: {n} repos, domains {doms}, oldest {age}d, stale {len(stale)}")
        _log(manifest_tokens=tokens.count(text), rebuilt=rebuilt, elapsed_ms=round((time.time() - t0) * 1000))
        return 0
    elif args.cmd == "log":
        if args.log_cmd == "sync":
            res = telemetry.sync(cfg, quiet=(args.quiet and not args.json))
            if args.json:
                print(json.dumps(res, indent=2, default=str))
            elif not args.quiet:
                print(f"sync: files_read={res['files_read']} bytes={res['bytes_read']} signals_added={res['signals_added']}")
                for n in res.get("notices") or []:
                    print(f"notice: {n}")
                _log(files_read=res["files_read"], bytes_read=res["bytes_read"], signals=res["signals_added"],
                     llm_tokens=0, elapsed_ms=res["elapsed_ms"])
        elif args.log_cmd == "status":
            res = telemetry.status(cfg, days=args.days)
            if args.json:
                print(json.dumps(res, indent=2, default=str))
            else:
                print(
                    f"Health Score ({res['days']}d): {res['health_score']} | "
                    f"sessions={res['sessions']} turns={res['turns']} "
                    f"tool_error_rate={res['tool_error_rate']:.4f} "
                    f"friction/100={res['friction_per_100']:.2f} win/100={res['win_per_100']:.2f}"
                )
                if res.get("skill_roi"):
                    print("Skill ROI:")
                    for r in res["skill_roi"][:8]:
                        delta_s = f" delta={r['delta']:+.1f}" if r.get("delta") is not None else ""
                        print(f"  {r['skill']}: sessions={r['sessions']} health={r['health_with']}{delta_s}")
                cands = [c for c in (res.get("clusters") or []) if c.get("status") == "candidate"]
                if cands:
                    print("Top candidate clusters:")
                    for c in cands[:5]:
                        ex = c.get("exemplar") or {}
                        print(
                            f"  #{c['id']} impact={c.get('impact_score', 0):.1f} "
                            f"sess={c.get('session_count', 0)} cnt={c.get('count', 0)} "
                            f"[{ex.get('recommended_lever', 'skill')}] {ex.get('title', '')[:60]}"
                        )
                for n in res.get("notices") or []:
                    print(f"notice: {n}")
        elif args.log_cmd == "cluster":
            t0 = time.time()
            res = cluster.cluster_signals(cfg, Store(cfg), embedder=args.embedder, threshold=args.threshold)
            elapsed_ms = round((time.time() - t0) * 1000)
            if args.json:
                print(json.dumps(res, indent=2, default=str))
            else:
                print(
                    f"cluster: embedder={res['embedder']} threshold={res['threshold']} "
                    f"embedded={res['embedded_count']} total={res['clusters_total']} "
                    f"candidates={res['candidates']} anchors={res['anchors']} noise={res['noise']}"
                )
            _log(embedder=res["embedder"], candidates=res["candidates"], anchors=res["anchors"],
                 llm_tokens=0, elapsed_ms=elapsed_ms)
        elif args.log_cmd == "label":
            from . import telemetry_opt
            res = telemetry_opt.label_signal(
                cfg, args.window_hash, args.polarity,
                true_trigger=args.trigger, split=args.split, notes=args.notes,
            )
            print(json.dumps(res, indent=2, default=str) if args.json else f"labeled {res['window_hash']} -> {res['true_polarity']} ({res['split']})")
        elif args.log_cmd == "notice":
            from . import sleep as sleepmod
            msg = sleepmod.session_notice(cfg)
            if msg:
                print(msg)
        return 0
    elif args.cmd == "audit":
        if args.prepare:
            with contextlib.redirect_stdout(sys.stderr):  # sync notices etc. must not pollute the JSON packet
                res = audit.prepare(cfg, days=args.days, embedder=args.embedder)
            print(json.dumps(res, indent=2, default=str))
            _log(audit_prepare=True, total_tokens=res["total"], candidates=len(res["candidates"]), llm_tokens=0)
        else:
            res = audit.run_audit(cfg, days=args.days, backend=args.backend, embedder=args.embedder,
                                  dry_run=args.dry_run, no_notion=args.no_notion)
            if args.json:
                print(json.dumps(res, indent=2, default=str))
            else:
                slugs = [s["slug"] for s in res.get("staged", [])]
                print(
                    f"audit #{res['audit_id']}: health_score={res['health_score']} "
                    f"staged={slugs} rejected={len(res.get('rejected', []))}"
                )
            _log(audit_id=res["audit_id"], staged=len(res["staged"]), llm_tokens=res.get("llm_tokens", 0))
        return 0
    elif args.cmd == "audit-finalize":
        raw = sys.stdin.read() if args.proposals == "-" else args.proposals
        res = audit.finalize(cfg, raw, billed=args.billed, days=args.days,
                             dry_run=args.dry_run, no_notion=args.no_notion)
        print(json.dumps(res, indent=2, default=str))
        return 0
    elif args.cmd == "audit-dismiss":
        res = audit.dismiss(cfg, args.cluster_id, reason=args.reason)
        print(json.dumps({"dismissed": res["id"], "status": res["status"], "fingerprint": res["fingerprint"]},
                         indent=2, default=str))
        return 0
    elif args.cmd == "evaluate":
        res = audit.evaluate(cfg, args.slug, since=args.since, min_turns=args.min_turns)
        if args.json:
            print(json.dumps(res, indent=2, default=str))
        else:
            print(res["display"])
            if "post_health" in res:
                print(
                    f"  health: {res['pre_health']} -> {res['post_health']} | "
                    f"cluster_rate: {res['pre_cluster_rate']} -> {res['post_cluster_rate']} | "
                    f"win_rate: {res['pre_win_rate']} -> {res['post_win_rate']}"
                )
            elif res.get("pre_health") is not None:
                print(f"  pre_health: {res['pre_health']}")
        return 0
    elif args.cmd == "shim":
        rpath = prompt_shim.rules_path(cfg)
        if args.shim_cmd == "test":
            text = sys.stdin.read() if args.prompt == "-" else args.prompt
            rules = prompt_shim.load_rules(rpath)
            res = prompt_shim.evaluate(text, rules=rules, offline=args.offline, mode_override=args.mode, no_cache=args.no_cache)
            if args.json:
                print(json.dumps(res, indent=2, default=str))
            else:
                print(
                    f"source={res['source']} intents={res['intents']} "
                    f"active={res['active_practices']} suppressed={res['suppressed_practices']} "
                    f"tokens={res['tokens']} elapsed_ms={res['elapsed_ms']}"
                )
                if res["text"]:
                    print(res["text"])
            return 0
        if args.shim_cmd == "run":
            rules = prompt_shim.load_rules(rpath)
            out = prompt_shim.handle_host_payload(args.host, sys.stdin.read(), rules=rules, offline=args.offline)
            if out:
                print(json.dumps(out))
            elif args.host == "antigravity":
                print("{}")
            return 0
        if args.shim_cmd == "list":
            summary = prompt_shim.list_summary(rpath)
            if args.json:
                print(json.dumps(summary, indent=2, default=str))
            else:
                print(f"rules: {summary['path']} (hash={summary['hash']}, max_tokens={summary['max_injected_tokens']}, jev={summary['jev']['mode']})")
                print("intents:")
                for i in summary["intents"]:
                    st_str = "on " if i["enabled"] else "off"
                    print(f"  [{st_str}] {i['id']:<18} patterns={i['patterns']} practices={i['practices']}")
                print("practices:")
                for pr in summary["practices"]:
                    st_str = "on " if pr["enabled"] else "off"
                    print(f"  [{st_str}] {pr['id']:<26} {pr['title']} ({pr['tokens']} tok, {pr['opt_outs']} opt-outs)")
            return 0
        if args.shim_cmd in ("enable", "disable"):
            try:
                res = prompt_shim.set_enabled(args.name, args.shim_cmd == "enable", path=rpath)
            except KeyError as e:
                raise SystemExit(str(e))
            print(f"{res['section']}.{res['name']} -> enabled={res['enabled']} ({res['path']})")
            return 0
        if args.shim_cmd == "review":
            from . import shim_review
            res = shim_review.review(cfg, days=args.days, rules_path=Path(args.candidate) if args.candidate else None,
                                     corpus=Path(args.corpus) if args.corpus else None)
            print(json.dumps(res, indent=2, default=str) if args.json else shim_review.render_text(res))
            return 0
        if args.shim_cmd == "verify":
            from . import shim_review
            rules = prompt_shim.load_rules(rpath)
            res = shim_review.coverage_audit(rules, corpus_path=Path(args.corpus) if args.corpus else None)
            if args.json:
                print(json.dumps(res, indent=2, default=str))
            else:
                status = "OK" if res["ok"] else "FAIL"
                print(
                    f"shim verify: {status} (intents={res['enabled_intents']} practices={res['enabled_practices']} "
                    f"missing_pos={res['missing_corpus_pos']} missing_neg={res['missing_corpus_neg']} "
                    f"orphans={res['orphan_practices']} cwd_fail={res['cwd_failures']} "
                    f"ponytail_fail={res['ponytail_failures']} host_fail={res['host_adapter_failures']})"
                )
            return 0 if res["ok"] else 1
        if args.shim_cmd == "utilization":
            from . import shim_review
            res = shim_review.utilization(cfg, days=args.days)
            print(json.dumps(res, indent=2, default=str) if args.json else shim_review.render_utilization(res))
        if args.shim_cmd == "opt":
            from . import shim_opt
            if args.shim_opt_cmd == "prepare":
                res = shim_opt.prepare(cfg, days=args.days, corpus_path=Path(args.corpus) if args.corpus else None)
            else:
                raw = sys.stdin.read() if args.edits == "-" else args.edits
                res = shim_opt.finalize(
                    cfg, raw, days=args.days, epoch=args.epoch, slug=args.slug,
                    corpus_path=Path(args.corpus) if args.corpus else None, dry_run=args.dry_run,
                )
            print(json.dumps(res, indent=2, default=str))
            return 0
        if args.shim_cmd == "clear-cache":
            res = prompt_shim.clear_cache()
            print(f"cleared {res['removed']} rows from {res['path']}")
            return 0
    elif args.cmd == "skillopt":
        from . import skillopt
        if args.skillopt_cmd == "prepare":
            res = skillopt.prepare(cfg, args.skill, days=args.days, epoch=args.epoch,
                                   corpus_path=Path(args.corpus) if args.corpus else None)
        elif args.skillopt_cmd == "finalize":
            raw = sys.stdin.read() if args.edits == "-" else args.edits
            res = skillopt.finalize(cfg, args.skill, raw, epoch=args.epoch, dry_run=args.dry_run,
                                    corpus_path=Path(args.corpus) if args.corpus else None)
        elif args.skillopt_cmd == "lint":
            sp = skillopt.skill_path(cfg, args.skill)
            res = skillopt.lint_skill(args.skill, sp.read_text(), max_tokens=skillopt.skill_token_cap(cfg, args.skill))
        elif args.skillopt_cmd == "eval":
            sp = skillopt.skill_path(cfg, args.skill)
            res = skillopt.evaluate_skill(args.skill, sp.read_text(),
                                          corpus_path=Path(args.corpus) if args.corpus else None,
                                          max_tokens=skillopt.skill_token_cap(cfg, args.skill))
        else:
            guid = sys.stdin.read() if args.guidance == "-" else args.guidance
            res = skillopt.slow_update(cfg, args.skill, guid, epoch=args.epoch, dry_run=args.dry_run,
                                       corpus_path=Path(args.corpus) if args.corpus else None)
        print(json.dumps(res, indent=2, default=str))
        return 0
    elif args.cmd == "telemetry-opt":
        from . import telemetry_opt
        if args.topt_cmd == "prepare":
            res = telemetry_opt.prepare(cfg, days=args.days)
        elif args.topt_cmd == "eval":
            rules = telemetry.load_telemetry_rules(cfg)
            res = telemetry_opt.evaluate_rules(cfg, rules, labels_path=Path(args.labels) if args.labels else None)
        else:
            raw = sys.stdin.read() if args.edits == "-" else args.edits
            res = telemetry_opt.finalize(cfg, raw, epoch=args.epoch, slug=args.slug, dry_run=args.dry_run)
        print(json.dumps(res, indent=2, default=str))
        return 0
    elif args.cmd == "sleep":
        from . import sleep as sleepmod
        res = sleepmod.prepare_sleep(
            cfg, pillar=args.pillar, skill_name=args.skill, days=args.days, epoch=args.epoch,
            dry_run=args.dry_run, file_issues=not args.no_issues,
        )
        print(json.dumps(res, indent=2, default=str))
        return 0
    elif args.cmd == "memory":
        from . import memory as mem_mod
        g = mem_mod.MemoryGraph()
        if args.mem_cmd == "stats":
            res = g.stats()
            print(json.dumps(res, indent=2) if args.json else f"memory ({res['db_path']}): entities={res['entities']} relations={res['relations']} observations={res['observations']} superseded={res['superseded_observations']}")
        elif args.mem_cmd == "search":
            res = g.search(args.query, scope=args.scope, entity_type=args.entity_type, limit=args.limit)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                for r in res:
                    print(f"[{r['type']}] {r['id']}  {r['name']} — {r['summary']} (rels={r['rel_count']}, obs={r['obs_count']})")
                if not res:
                    print("(no matches)")
        elif args.mem_cmd == "overview":
            try:
                res = g.overview(args.entity_id)
            except KeyError as e:
                print(f"error: {e.args[0]}", file=sys.stderr)
                return 1
            print(json.dumps(res, indent=2))
        elif args.mem_cmd == "traverse":
            try:
                res = g.traverse(args.entity_id, depth=args.depth, direction=args.direction)
            except KeyError as e:
                print(f"error: {e.args[0]}", file=sys.stderr)
                return 1
            print(json.dumps(res, indent=2))
        elif args.mem_cmd == "prune":
            res = g.prune(stale_days=args.stale_days, dry_run=args.dry_run)
            print(json.dumps(res, indent=2))
        elif args.mem_cmd == "import":
            default_dir = Path.home() / (".claude/projects" if args.src == "claude" else ".hermes/memories")
            res = g.import_markdown_dir(Path(args.src_dir) if args.src_dir else default_dir, source_host=args.src)
            print(json.dumps(res, indent=2))
        return 0
    elif args.cmd == "doctor":
        if args.install_skill:
            print(harness.install(cfg))
        rows = doctor.checks(cfg, args.offline)
        for n, s, dt in rows:
            print(f"{s:>4}  {n:<26} {dt}")
        return 1 if any(s == "FAIL" for _, s, _ in rows) else 0
    if getattr(args, "json", False) or args.cmd == "finalize" or res.get("prepare"):
        print(json.dumps(res, indent=2, default=str))
    else:
        print(f"reel {res['reel']}: {len(res['items'])} items" + ("  (cached)" if res.get("cached") else ""))
        for i in res["items"]:
            print(f"  [{i['type']:<8}] {i['name'][:42]:<42} {judge.LABELS.get(i['verdict'], i['status']):<16} fit={i['fit']}" + ("  seen-again" if i["seen"] else ""))
        if res.get("staged"):
            print("staged:", *res["staged"], sep="\n  ")
        if res.get("notion"):
            print("notion parent:", res["notion"]["mode"])
    _log(reel=res["reel"], cached=str(res.get("cached")).lower(), llm_tokens=res.get("llm_tokens", 0),
         elapsed_ms=res.get("elapsed_ms", 0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
