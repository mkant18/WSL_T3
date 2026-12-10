import copy
import time

import pytest

from wsl_t3 import acquire, cli, extract, judge, manifest, notion, stage, tokens

FIX = ["fixture://markitdown", "fixture://changelog_skill"]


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


def test_budget_holds_under_stress(cfg):
    big = "word " * 20000
    c = [{"type": "repo", "name": "a/b", "url": "u", "evidence": "x"}]
    m = {"a/b": {"full_name": "a/b", "readme": big, "description": big[:500], "stars": 1, "topics": []}}
    p = judge.assemble(cfg, big, big, c * 4, m, ["o: " + big[:300]] * 3)
    assert p["total"] <= 3000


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


def test_e2e_dry_run_payload_and_staging(cfg, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("dry-run must not call nsb/doppler")
    monkeypatch.setattr(notion, "_run", boom)
    r = cli.run_ingest("fixture://changelog_skill", cfg, dry_run=True, backend="heuristic")
    assert notion.validate_payload(cfg, r["payload"])
    assert r["notion"]["mode"] == "dry-run" and "--dry-run" in r["notion"]["command"]
    if r["verdict"]["verdict"] in ("upgrade_harness", "apply_project"):
        from pathlib import Path
        d = Path(r["staged"])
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
