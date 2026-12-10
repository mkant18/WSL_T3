import copy
import json
import time

import pytest

from wsl_t3 import acquire, cli, extract, judge, manifest, notion, stage, tokens
from wsl_t3 import items as items_mod

FIX = ["fixture://markitdown", "fixture://changelog_skill"]
MULTI, PRAC, TEN = "fixture://multi_items", "fixture://practice_only", "fixture://ten_items"


def test_extract_repo_skill_mcp():
    t = acquire.acquire("fixture://markitdown", {})
    names = {c["name"] for c in extract.extract(t["caption"] + t["transcript"])}
    assert "microsoft/markitdown" in names
    t = acquire.acquire("fixture://changelog_skill", {})
    cs = {(c["type"], c["name"]) for c in extract.extract(t["caption"] + t["transcript"])}
    assert ("skill", "changelog-writer") in cs and ("mcp", "github") in cs


def test_manifest_cap(cfg):
    text, _ = manifest.ensure(cfg, force=True)
    assert tokens.count(text) <= 800
    _, rebuilt = manifest.ensure(cfg)
    assert rebuilt is False  # stat-only refresh when nothing changed


@pytest.mark.parametrize("url", FIX)
def test_token_budget(cfg, url):
    r = cli.run_ingest(url, cfg, prepare=True)
    assert r["total"] <= 3000
    assert tokens.count(r["system"]) + tokens.count(r["user"]) <= 3000


def test_budget_holds_under_stress_10_items(cfg):
    """10 items with huge READMEs/descriptions/overlaps + oversized manifest/digest -> still <= 3,000 tokens TOTAL."""
    big = "word " * 20000
    rows = []
    for i in range(10):
        it = {"type": "repo" if i % 2 else "practice", "name": f"a/b{i}", "key": f"repo:a/b{i}", "evidence": big[:900], "desc": big[:900]}
        m = {"full_name": f"a/b{i}", "readme": big, "description": big[:500], "stars": 1, "topics": []} if i % 2 else None
        rows.append({"id": i + 1, "item": it, "meta": m, "ov": ["o: " + big[:300]] * 3})
    p = judge.assemble(cfg, big, big, rows)
    assert p["total"] <= 3000 and p["tokens"]["rows"] == 10
    assert tokens.count(p["system"]) + tokens.count(p["user"]) <= 3000


@pytest.mark.parametrize("url", FIX)
def test_duplicate_zero_tokens_fast(cfg, url):
    first = cli.run_ingest(url, cfg, dry_run=True, backend="mock")
    assert first["llm_tokens"] > 0
    t = time.perf_counter()
    second = cli.run_ingest(url, cfg, dry_run=True, backend="mock")
    ms = (time.perf_counter() - t) * 1000
    assert second["cached"] and second["llm_tokens"] == 0 and ms < 500


def test_known_repo_in_new_reel_is_free(cfg, monkeypatch):
    cli.run_ingest("fixture://markitdown", cfg, dry_run=True, backend="mock")
    real = acquire.acquire

    def other(url, c):
        r = copy.deepcopy(real("fixture://markitdown", c))
        r["shortcode"], r["url"] = "OTHERREEL1", "https://www.instagram.com/reel/OTHERREEL1/"
        return r
    monkeypatch.setattr(acquire, "acquire", other)
    r = cli.run_ingest("https://www.instagram.com/reel/OTHERREEL1/", cfg, dry_run=True, backend="mock")
    assert r["cached"] and r["llm_tokens"] == 0
    assert all(i["seen"] for i in r["items"] if i["type"] != "practice" or True)  # every item is a "seen again" link


def test_e2e_dry_run_payload_and_staging(cfg, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("dry-run must not call nsb/doppler")
    monkeypatch.setattr(notion, "_run", boom)
    r = cli.run_ingest("fixture://changelog_skill", cfg, dry_run=True, backend="heuristic")
    assert notion.validate_payload(cfg, r["payload"])
    assert r["notion"]["mode"] == "dry-run" and "--dry-run" in r["notion"]["command"]
    assert r["staged"]
    from pathlib import Path
    for s in r["staged"]:
        d = Path(s)
        assert (d / "proposal.md").exists() and (d / "payload.json").exists()


def test_payload_validation_rejects_bad(cfg):
    p = {"title": "t", "source_url": "nope", "tool_url": "https://x", "category": "Repo", "fit_score": 101,
         "target": "-", "summary": "s", "status": "Staged"}
    with pytest.raises(ValueError):
        notion.validate_payload(cfg, p)


def test_stage_guard_blocks_escape(cfg):
    with pytest.raises(PermissionError):
        stage.safe_path(cfg, "..", "..", "etc", "passwd")
    with pytest.raises(PermissionError):
        stage.safe_path(cfg, "/etc/passwd")


# ---------------------------------------------------------------- v2: multi-item reels
def _ingest(cfg, url, **kw):
    return cli.run_ingest(url, cfg, dry_run=kw.pop("dry_run", True), backend=kw.pop("backend", "heuristic"), **kw)


def test_one_reel_many_items_each_own_record(cfg):
    r = _ingest(cfg, MULTI)
    its = r["items"]
    assert len(its) >= 6
    assert {"repo", "skill", "mcp", "cli", "practice"} <= {i["type"] for i in its}
    assert len({i["key"] for i in its}) == len(its)                       # own dedupe key per item
    assert all(i["verdict"] for i in its if i["status"] == "judged")      # own verdict per item
    ps = r["notion_items"]
    assert len(ps) == len([i for i in its if i["verdict"]])               # own Notion note per item
    titles = [w["payload"]["title"] for w in ps.values()]
    assert len(set(titles)) == len(titles)
    assert all(w["payload"]["parent_key"] == "reel:fx_multi_items" for w in ps.values())
    kids = r["payload"]["children"]                                       # parent lists its children
    assert len(kids) == len(its) and r["payload"]["item_type"] == "reel"


def test_multi_item_reel_single_batched_prompt_under_3000(cfg):
    r = _ingest(cfg, MULTI, backend="mock")
    assert r["prompt_tokens"] <= 3000 and r["token_breakdown"]["rows"] == len(r["items"])
    assert r["llm_tokens"] == r["prompt_tokens"]                          # ONE call for all items, billed once


def test_ten_item_reel_prepare_under_3000(cfg):
    p = cli.run_ingest(TEN, cfg, prepare=True)
    assert p["tokens"]["rows"] == 10 and p["total"] <= 3000
    assert tokens.count(p["system"]) + tokens.count(p["user"]) <= 3000
    assert len(p["ids"]) == 10


def test_item_seen_in_other_reel_costs_zero_and_is_linked(cfg):
    _ingest(cfg, "fixture://markitdown", backend="mock")
    p = cli.run_ingest(MULTI, cfg, prepare=True)
    assert not any("markitdown" in k for k in p["ids"].values())          # known item is not re-judged / not in the prompt
    r = _ingest(cfg, MULTI, backend="mock")
    mk = next(i for i in r["items"] if i["name"] == "microsoft/markitdown")
    assert mk["seen"] and mk["verdict"]                                    # reused verdict + "seen again" link
    assert len(r["items"]) - 1 == r["token_breakdown"]["rows"]


def test_reingest_item_set_is_free_and_fast(cfg):
    first = _ingest(cfg, MULTI, backend="mock")
    assert first["llm_tokens"] > 0
    t = time.perf_counter()
    again = _ingest(cfg, MULTI, backend="mock")
    assert again["cached"] and again["llm_tokens"] == 0 and (time.perf_counter() - t) * 1000 < 500
    assert [i["key"] for i in again["items"]] == [i["key"] for i in first["items"]]


def test_practices_are_first_class_with_why_or_how_note(cfg):
    r = _ingest(cfg, PRAC)
    pr = [i for i in r["items"] if i["type"] == "practice"]
    assert len(pr) >= 2 and all(i["status"] == "judged" for i in pr)
    for i in pr:
        assert i["note"] and i["note"].split(":")[0].startswith(("HOW", "WHY NOT")), i
        w = r["notion_items"][i["key"]]
        assert "## Why / How to integrate" in notion.body_full(w["payload"])
        assert w["payload"]["item_type"] == "practice"
    staged = [i for i in pr if i["verdict"] in ("upgrade_harness", "apply_project")]
    assert staged and all(i["staged"] for i in staged)                    # plausible integration -> draft in staged/
    from pathlib import Path
    base = cfg["paths"]["staged_dir"].resolve()
    for i in staged:
        files = {p.name for p in Path(i["staged"]).iterdir()}
        assert files & {"CLAUDE.md.snippet", "SKILL.draft.md", "hook.settings.snippet.json", "command.draft.md", "workflow.md"}
        assert base in Path(i["staged"]).resolve().parents


def test_skipped_practice_still_gets_note_with_reason(cfg):
    r = _ingest(cfg, PRAC)
    sk = [i for i in r["items"] if i["type"] == "practice" and i["verdict"] == "skip"]
    for i in sk:
        assert i["summary"] and i["note"].startswith("WHY NOT") and i["key"] in r["notion_items"]


def test_skip_requires_written_reason(cfg):
    with pytest.raises(ValueError):
        judge.validate({"verdict": "skip", "fit": 3}, cfg)
    assert judge.validate({"v": "s", "f": 3, "n": "duplicate of installed skill x"}, cfg)["verdict"] == "skip"


def test_no_named_tool_never_yields_zero_items():
    reel = {"caption": "Tip of the day.", "transcript": "Always write the failing test before you ask the agent to fix the bug. That keeps the agent honest.", "candidates": []}
    its = items_mod.build(reel)
    assert its and its[0]["type"] == "practice"


def test_unresolved_items_are_kept_not_dropped():
    reel = {"caption": "c", "transcript": "t", "candidates": [{"type": "tool", "name": "Quiron Most", "url": None, "evidence": "slide heading"},
                                                              {"type": "repo", "name": "a/b", "url": "https://github.com/a/b", "evidence": "x"}]}
    its = {i["name"]: i for i in items_mod.build(reel)}
    assert its["Quiron Most"]["status"] == "needs_resolution" and its["a/b"]["status"] == "new"


def test_overflow_items_are_deferred_not_dropped():
    cands = [{"type": "repo", "name": f"a/r{i}", "url": f"https://github.com/a/r{i}", "evidence": ""} for i in range(14)]
    its = items_mod.build({"caption": "", "transcript": "", "candidates": cands, "practices": []})
    assert len(its) == 14 and sum(i["status"] == "new" for i in its) == 10 and sum(i["status"] == "deferred" for i in its) == 4


def test_migration_from_v1_db_keeps_legacy_parent_ref(cfg):
    from wsl_t3.store import Store
    st = Store(cfg)
    reel = acquire.acquire("fixture://markitdown", cfg)
    reel["candidates"] = extract.extract(reel["caption"] + reel["transcript"])
    st.put_reel(reel["shortcode"], reel["url"], reel)
    st.put_verdict("reel:" + reel["shortcode"], judge.validate({"verdict": "park", "fit": 10, "summary": "old"}, cfg), 0, '{"url": "https://n/legacy"}', None)
    r = _ingest(cfg, "fixture://markitdown")                              # v1 verdict but no reel_items -> reprocessed as v2
    assert not r["cached"] and len(r["items"]) >= 1
    assert Store(cfg).verdict("reel:" + reel["shortcode"])["notion_ref"] == '{"url": "https://n/legacy"}'
    assert r["notion"]["mode"] == "exists"                                # legacy note is the parent; not duplicated


class _Fake:
    def __init__(self, out="[]"):
        self.returncode, self.stdout, self.stderr = 0, out, ""


def test_live_write_order_parent_first_children_link_back_and_no_duplicates(cfg, monkeypatch):
    calls = []

    def fake(cmd, timeout=60):
        if "search" in cmd:
            return _Fake("[]")
        calls.append(cmd)
        n = len(calls)
        return _Fake(json.dumps({"id": f"id{n}", "url": f"https://n/{n}"}))
    monkeypatch.setattr(notion, "_run", fake)
    r = cli.run_ingest(MULTI, cfg, dry_run=False, backend="heuristic")
    saves = [c for c in calls if "save" in c]
    assert "reel-parent" in saves[0] and len(saves) == 1 + len(r["notion_items"])
    assert all("Parent reel note: https://n/1" in c[c.index("--content") + 1] for c in saves[1:])
    assert all("Why / How" in c[c.index("--content") + 1] for c in saves[1:] if "practice" in c)
    n0 = len(calls)
    again = cli.run_ingest(MULTI, cfg, dry_run=False, backend="heuristic")  # duplicate: nothing written
    assert again["llm_tokens"] == 0 and len(calls) == n0


def test_dry_run_then_live_writes_missing_notes_for_free(cfg, monkeypatch):
    cli.run_ingest(MULTI, cfg, dry_run=True, backend="heuristic")
    calls = []
    monkeypatch.setattr(notion, "_run", lambda cmd, timeout=60: (calls.append(cmd) or _Fake("[]" if "search" in cmd else '{"id":"i","url":"https://n/i"}')))
    r = cli.run_ingest(MULTI, cfg, dry_run=False, backend="heuristic")
    assert r["cached"] and r["llm_tokens"] == 0 and any("save" in c for c in calls)
