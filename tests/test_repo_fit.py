import json
import subprocess

import pytest

from wsl_t3 import cli, doctor, judge, manifest, notion, profiles, tokens

LEGAL = "fixture://legal_tool"
ROW = lambda i, rp: {"id": i, "item": {"type": "repo", "name": f"a/b{i}", "key": f"repo:a/b{i}"}, "meta": None, "ov": [], "rp": rp}


def test_profiles_domains_clusters_and_cache(cfg, monkeypatch):
    ps = profiles.ensure(cfg)
    assert {p["name"] for p in ps} == {"contract-redliner", "brief-assistant", "nda-triage", "storefront", "infra-kit"}
    cl = profiles.clusters(ps)
    assert sorted(cl["legal"]) == ["brief-assistant", "contract-redliner", "nda-triage"] and cl["web"] == ["storefront"]
    monkeypatch.setattr(profiles, "_profile", lambda *a: (_ for _ in ()).throw(AssertionError("re-profiled an unchanged repo")))
    assert profiles.ensure(cfg) == ps  # incremental: stat-only when nothing changed


def test_window_and_exclude(cfg):
    cfg["manifest"]["project_exclude"] = ["storefront"]
    cfg["profiles"]["max_repos"] = 3
    assert len(profiles.ensure(cfg)) == 3 and "storefront" not in {p["name"] for p in profiles.ensure(cfg)}
    cfg["profiles"]["window_days"] = -1
    assert profiles.ensure(cfg) == []


def test_select_ranks_domain_and_rejects_noise(cfg):
    ps = profiles.ensure(cfg)
    top = profiles.select(cfg, "clause diff contract drafts legal review for lawyers", ps)
    assert len(top) == 3 and {c["repo"] for c in top} == {"contract-redliner", "brief-assistant", "nda-triage"}
    assert profiles.select(cfg, "terraform docker deploy pipeline", ps)[0]["repo"] == "infra-kit"
    assert profiles.select(cfg, "quantum origami zeppelin", ps) == [] and profiles.select(cfg, "", ps) == []


def test_domain_bonus_scales_with_cluster_size(cfg):
    ps = profiles.ensure(cfg)
    one = profiles.select(cfg, "legal", [p for p in ps if p["name"] in ("nda-triage", "storefront")])
    many = profiles.select(cfg, "legal", ps)
    assert many[0]["score"] > one[0]["score"]


def test_status_flags_stale_repo(cfg):
    profiles.ensure(cfg)
    n, doms, age, stale = profiles.status(cfg)
    assert n == 5 and doms["legal"] == 3 and stale == []
    d = cfg["paths"]["projects_root"] / "storefront"
    (d / "README.md").write_text("# storefront\n\nnow a legal contract app with clauses\n")
    assert profiles.status(cfg)[3] == ["storefront"]
    rows = {n: (s, dt) for n, s, dt in doctor.checks(cfg, offline=True)}
    assert rows["repo profiles"][0] == "warn" and "stale: storefront" in rows["repo profiles"][1]
    profiles.ensure(cfg)
    assert doctor.checks(cfg, offline=True) and {n: s for n, s, _ in doctor.checks(cfg, offline=True)}["repo profiles"] == "ok"


def test_manifest_lists_repos_within_cap(cfg):
    text, _ = manifest.ensure(cfg, force=True)
    assert "# REPOS" in text and "nda-triage|legal|node|" in text and "domains: legal×3" in text and tokens.count(text) <= 800
    cfg["profiles"]["send_goals"] = False
    text, _ = manifest.ensure(cfg, force=True)
    assert "nda-triage|legal|node|" in text and "Triage incoming" not in text


def test_heuristic_apply_project_names_repos_with_fit(cfg):
    r = cli.run_ingest(LEGAL, cfg, dry_run=True, backend="heuristic")
    it = next(i for i in r["items"] if i["name"] == "acme/clause-diff")
    v = {**it, "verdict": it["verdict"]}
    assert v["verdict"] == "apply_project" and len(v["repos"]) >= 2 and "storefront" not in v["targets"]
    assert all(0 <= x["fit"] <= 75 and x["how"] for x in v["repos"]) and v["targets"] == [x["repo"] for x in v["repos"]]
    w = r["notion_items"][it["key"]]
    assert notion.validate_payload(cfg, w["payload"]) and w["payload"]["repos"] == v["repos"]
    body = notion.body_full(w["payload"])
    assert "## Per-repo fit" in body and f"- {v['repos'][0]['repo']}: fit {v['repos'][0]['fit']}" in body
    tags = [w["command"][i + 1] for i, a in enumerate(w["command"]) if a == "--tag"]
    assert f"project-{v['repos'][0]['repo']}" in tags and sum(t.startswith("project-") for t in tags) <= 3


def test_staged_proposal_lists_repo_fit(cfg):
    from pathlib import Path
    r = cli.run_ingest(LEGAL, cfg, dry_run=True, backend="heuristic")
    assert "## Per-repo fit" in (Path(r["staged"][0]) / "proposal.md").read_text()


def _replay(cfg, tmp_path, monkeypatch, reply):
    f = tmp_path / "reply.json"
    f.write_text(json.dumps(reply))
    monkeypatch.setenv("WSL_T3_REPLAY", str(f))
    return cli.run_ingest(LEGAL, cfg, dry_run=True, backend="replay")


def test_llm_repos_validated_against_candidates(cfg, tmp_path, monkeypatch):
    reply = [{"i": 1, "v": "a", "f": 80, "c": "Repo", "s": "clause diff helps legal repos",
              "r": [{"n": "Contract-Redliner", "f": 91, "h": "same diff problem"}, {"n": "ghost-repo", "f": 99, "h": "x"}, {"n": "storefront", "f": 50, "h": "x"}]}]
    v = _replay(cfg, tmp_path, monkeypatch, reply)["items"][0]
    assert v["verdict"] == "apply_project" and v["repos"] == [{"repo": "contract-redliner", "fit": 91, "how": "same diff problem"}] and v["targets"] == ["contract-redliner"]


def test_llm_apply_without_valid_repo_downgrades_to_park(cfg, tmp_path, monkeypatch):
    v = _replay(cfg, tmp_path, monkeypatch, [{"i": 1, "v": "a", "f": 90, "c": "Repo", "s": "x", "r": [{"n": "ghost", "f": 90, "h": "x"}]}])["items"][0]
    assert v["verdict"] == "park" and v["fit"] <= 35 and v["repos"] == []


def test_validate_drops_hallucinated_targets(cfg):
    v = judge.validate({"v": "a", "t": ["ghost-repo"], "r": [{"n": "real", "f": 80, "h": "x"}]}, cfg, "item", {"real": "real"})
    assert v["verdict"] == "apply_project" and v["targets"] == ["real"]


def test_validate_no_valid_repo_parks_with_empty_targets(cfg):
    v = judge.validate({"v": "a", "t": ["ghost-repo"], "r": [{"n": "ghost", "f": 80, "h": "x"}]}, cfg, "item", {"real": "real"})
    assert v["verdict"] == "park" and v["targets"] == [] and v["repos"] == []


def test_validate_back_compat_without_repos(cfg):
    v = judge.validate({"verdict": "apply_project", "fit": 60, "summary": "s", "targets": ["old-proj"]}, cfg)  # pre-#3 shape, no candidates
    assert v["verdict"] == "apply_project" and v["repos"] == [] and v["targets"] == ["old-proj"]
    assert notion.body_full({"summary": "s", "source_url": "u", "item_type": "repo", "tool_url": "t", "category": "Repo", "fit_score": 1,
                             "verdict": "park", "target": "-", "key": "k"})


def test_prepare_offers_candidates_and_finalize_enforces_them(cfg):
    p = cli.run_ingest(LEGAL, cfg, prepare=True)
    assert p["total"] <= 3000 and "|rp:" in p["user"] and "# REPOS" in p["user"]
    cands = p["candidates"]["1"] if "1" in p["candidates"] else p["candidates"][1]
    assert len(cands) >= 2 and "storefront" not in cands
    raw = [{"i": 1, "v": "a", "f": 80, "c": "Repo", "s": "x", "r": [{"n": cands[0], "f": 80, "h": "ok"}, {"n": "storefront", "f": 70, "h": "no"}]}]
    import argparse
    a = argparse.Namespace(shortcode=p["reel"], verdict=json.dumps(raw), ids=None, billed=1, dry_run=True, no_notion=False)
    res = cli.cmd_finalize(a, cfg)
    assert [x["repo"] for x in res["items"][0]["repos"]] == [cands[0]]


def test_ten_item_fixture_keeps_baseline_detail(cfg):
    p = cli.run_ingest("fixture://ten_items", cfg, prepare=True)
    assert p["total"] <= 3000 and p["tokens"]["rows"] == 10 and p["tokens"]["detail_level"] <= 1, p["tokens"]  # pre-#3 baseline: level 1, 2127 tokens


def test_budget_with_12_repos_and_10_items(cfg):
    big = "word " * 500
    rp = [{"repo": f"repo-number-{k}", "fit": 60, "shared": [], "domains": [], "score": 5} for k in range(3)]
    rows = [{**ROW(i + 1, rp), "item": {"type": "repo", "name": f"a/b{i}", "key": f"repo:a/b{i}", "evidence": big[:900]},
             "meta": {"readme": big, "description": big[:500], "stars": 1, "topics": []}} for i in range(10)]
    man = "# REPOS\n" + "\n".join(f"repo-number-{k}|legal,web|py|{'goal ' * 12}" for k in range(12))
    p = judge.assemble(cfg, man + "\n" + big, big, rows)
    assert p["total"] <= 3000 and p["tokens"]["rows"] == 10  # worst case: huge READMEs everywhere, ladder degrades but never overflows
    assert all("|rp:repo-number-0,repo-number-1,repo-number-2" in l for l in p["user"].split("ITEMS")[1].splitlines()[2:])
