"""Offline tests for Pillar 3 SkillOpt core optimizer (bounded edits, strict ratchet, slow fence, rejected buffer)."""
import json

from wsl_t3 import config, skillopt
from wsl_t3.store import Store


def _make_cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WSL_T3_STAGED_DIR", str(tmp_path / "staged"))
    cfg = config.load()
    cfg["root"] = tmp_path
    return cfg


def _write_skill(root, name, body):
    p = root / "skills" / name / "SKILL.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body)
    return p


def _write_corpus(tmp_path, rows):
    p = tmp_path / "corpus.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return p


def test_lint_and_bounded_edits_protect_slow_fence():
    text = (
        "---\nname: demo-skill\ndescription: Helps optimize builds\n---\n\n"
        "## Rules\n- Rule A\n- Rule B\n\n"
        "<!-- skillopt:slow -->\nKeep longitudinal rule.\n<!-- /skillopt:slow -->\n"
    )
    assert skillopt.lint_skill("demo-skill", text)["ok"]

    edits = [
        {"op": "replace", "target": "Keep longitudinal rule.", "content": "HACKED"},
        {"op": "replace", "target": "- Rule A", "content": "- Rule A (tight)"},
        {"op": "add", "section": "## Rules", "content": "- Rule C"},
        {"op": "delete", "target": "- Rule B"},
        {"op": "add", "content": "- Over budget rule"},
    ]
    out, rep = skillopt.apply_bounded_edits(text, edits, budget=3)
    assert "Keep longitudinal rule." in out
    assert "HACKED" not in out
    assert "- Rule A (tight)" in out
    assert "- Rule C" in out
    assert "- Rule B" not in out
    assert "- Over budget rule" not in out
    assert rep[0]["status"] == "skipped" and "protected" in rep[0]["reason"]
    assert rep[-1]["status"] == "skipped" and "budget" in rep[-1]["reason"]


def test_strict_ratchet_shorter_tie_breaker_and_rejected_buffer(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path, monkeypatch)
    base_skill = (
        "---\nname: demo-skill\ndescription: Optimize build pipelines and caching architecture with invariants\n---\n\n"
        "# Demo Skill\n\n"
        "Always check invariants before making changes. This is extra filler text that wastes many tokens.\n"
    )
    _write_skill(tmp_path, "demo-skill", base_skill)
    corpus = _write_corpus(tmp_path, [
        {"skill": "demo-skill", "split": "dev", "prompt": "Optimize build pipelines", "expected_trigger": True, "required_terms": ["invariant"]},
        {"skill": "demo-skill", "split": "held", "prompt": "Design caching architecture for build pipelines", "expected_trigger": True, "required_terms": ["invariant", "gate"]},
        {"skill": "demo-skill", "split": "held", "prompt": "Fix typo in README", "expected_trigger": False, "required_terms": []},
    ])

    # 1. Packet preparation stays <= 4000 tokens and hides held-out prompt text (feedback boundary)
    pkt = skillopt.prepare(cfg, "demo-skill", corpus_path=corpus)
    assert pkt["total"] <= 4000
    assert pkt["llm_tokens"] == 0
    assert "Design caching architecture for build pipelines" not in pkt["user"]

    # 2. Regressing / non-improving edit is rejected and stored in rejected_edits
    bad = skillopt.finalize(
        cfg, "demo-skill",
        [{"op": "add", "content": "Unrelated bloated sentence that adds tokens without fixing anything."}],
        corpus_path=corpus,
    )
    assert not bad["accepted"]
    assert bad["staged_dir"] is None
    st = Store(cfg)
    rej = st.rejected_edits(pillar="skill", target="demo-skill")
    assert len(rej) == 1

    # 3. Improving edit (adds missing required term 'gate') passes strict ratchet & stages proposal
    good = skillopt.finalize(
        cfg, "demo-skill",
        [{"op": "replace", "target": "Always check invariants before making changes.", "content": "Lock invariants and an automated gate."}],
        corpus_path=corpus,
    )
    assert good["accepted"]
    assert good["candidate_score"] > good["baseline_score"]
    assert good["staged_dir"] is not None

    # 4. Shorter-wins tie-breaker accepts a token-reducing edit when held score ties
    _write_skill(tmp_path, "demo-skill", (tmp_path / "staged" / good["staged_dir"].split("/")[-1] / "SKILL.draft.md").read_text())
    shorter = skillopt.finalize(
        cfg, "demo-skill",
        [{"op": "delete", "target": " This is extra filler text that wastes many tokens."}],
        corpus_path=corpus,
    )
    assert shorter["accepted"]
    assert "shorter" in shorter["reason"]
    assert shorter["tokens_after"] < shorter["tokens_before"]


def test_slow_update_writes_meta_skill_and_fence(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path, monkeypatch)
    _write_skill(
        tmp_path, "demo-skill",
        "---\nname: demo-skill\ndescription: Optimize build pipelines\n---\n\n# Demo\n\nCheck invariants.\n",
    )
    corpus = _write_corpus(tmp_path, [
        {"skill": "demo-skill", "split": "held", "prompt": "Optimize build pipelines", "expected_trigger": True, "required_terms": ["invariant", "gate"]},
    ])
    res = skillopt.slow_update(cfg, "demo-skill", "Always lock an automated gate.", corpus_path=corpus)
    assert res["accepted"]
    assert (tmp_path / "state" / "skillopt" / "meta_skill.md").is_file()
    staged_md = (tmp_path / "staged" / res["staged_dir"].split("/")[-1] / "SKILL.draft.md").read_text()
    assert skillopt.SLOW_START in staged_md and skillopt.SLOW_END in staged_md
