"""Plumbing regressions: hook merge/manifest, merge_hook script, config, doctor, notion payloads, apply/rollback bookkeeping."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from wsl_t3 import apply, config, doctor, harness, notion
from wsl_t3.store import Store

SRC = Path(__file__).resolve().parents[1]
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def snip(tmp, name, cmd="{root}/x.sh", event="Stop"):
    p = Path(tmp) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"hooks": {event: [{"hooks": [{"type": "command", "command": cmd}]}]}}))
    return p


@pytest.fixture(autouse=True)
def no_git_config(monkeypatch):
    monkeypatch.setattr(harness, "git", lambda *a, **k: ".githooks")  # install() would set core.hooksPath on a non-repo root


def hcfg(tmp_path):
    (tmp_path / "claude").mkdir(exist_ok=True)
    return {"root": tmp_path / "repo", "paths": {
        "claude_dir": tmp_path / "claude", "state_dir": tmp_path / "state", "backup_dir": tmp_path / "bak",
        "skill_install_dir": tmp_path / "skills", "skill_hosts": [], "instruction_hosts": [],
        "claude_md": tmp_path / "CLAUDE.md", "shim": tmp_path / "shim"}}


def cmds(settings, event="Stop"):
    return [h["command"] for g in settings["hooks"].get(event, []) for h in g["hooks"]]


def test_install_invalid_settings_json_is_untouched(tmp_path):
    cfg = hcfg(tmp_path)
    (tmp_path / "state").mkdir()
    snip(cfg["root"], "harness/hooks/a.json")
    s = tmp_path / "claude/settings.json"
    s.write_text("{not json, permissions: [")
    out = harness.install(cfg)
    assert "hook merge skipped" in out and s.read_text() == "{not json, permissions: ["
    s.write_text("[1, 2]")
    assert "hook merge skipped" in harness.install(cfg) and s.read_text() == "[1, 2]"
    s.write_text('{"hooks": ["oops"], "env": {"A": "1"}}')
    assert "hook merge skipped" in harness.install(cfg) and json.loads(s.read_text())["env"] == {"A": "1"}


def test_install_writes_through_symlinked_settings(tmp_path):
    cfg = hcfg(tmp_path)
    (tmp_path / "state").mkdir()
    snip(cfg["root"], "harness/hooks/a.json")
    real = tmp_path / "dotfiles/settings.json"
    real.parent.mkdir()
    real.write_text('{"permissions": {"allow": ["x"]}}')
    link = tmp_path / "claude/settings.json"
    link.symlink_to(real)
    harness.install(cfg)
    assert link.is_symlink() and link.resolve() == real.resolve()
    data = json.loads(real.read_text())
    assert data["permissions"] == {"allow": ["x"]} and cmds(data) == [f"{cfg['root']}/x.sh"]


def test_rollback_removes_managed_hook_only(tmp_path):
    cfg = hcfg(tmp_path)
    (tmp_path / "state").mkdir()
    s = tmp_path / "claude/settings.json"
    s.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "user-hook"}]}]}}))
    a = snip(cfg["root"], "harness/hooks/a.json")
    snip(cfg["root"], "harness/hooks/b.json", cmd="{root}/b.sh")
    harness.install(cfg)
    assert cmds(json.loads(s.read_text())) == ["user-hook", f"{cfg['root']}/x.sh", f"{cfg['root']}/b.sh"]
    assert all(s == "ok" for n, s, _ in harness.status(cfg) if "hook_merge" in n)
    a.unlink()  # snippet reverted (rollback)
    assert any(st == "warn" for n, st, _ in harness.status(cfg) if "settings.json" in n)
    harness.install(cfg)
    assert cmds(json.loads(s.read_text())) == ["user-hook", f"{cfg['root']}/b.sh"]
    for f in (cfg["root"] / "harness/hooks").glob("*.json"):
        f.unlink()
    harness.install(cfg)  # last snippet gone: still cleaned up, user hook stays
    assert cmds(json.loads(s.read_text())) == ["user-hook"]


def test_repo_move_replaces_stale_managed_hook(tmp_path):
    cfg = hcfg(tmp_path)
    (tmp_path / "state").mkdir()
    snip(cfg["root"], "harness/hooks/a.json")
    harness.install(cfg)
    old = f"{cfg['root']}/x.sh"
    cfg["root"] = tmp_path / "moved"
    snip(cfg["root"], "harness/hooks/a.json")
    harness.install(cfg)
    got = cmds(json.loads((tmp_path / "claude/settings.json").read_text()))
    assert got == [f"{tmp_path / 'moved'}/x.sh"] and old not in got


def test_merge_hooks_migrates_legacy_telemetry_sync(tmp_path):
    cfg = hcfg(tmp_path)
    (tmp_path / "state").mkdir()
    root = cfg["root"]
    new = '[ -x "{root}/.venv/bin/python" ] && "{root}/.venv/bin/python" -I -m wsl_t3.cli log sync --quiet || true'
    old = '[ -x "{root}/.venv/bin/python" ] && "{root}/.venv/bin/python" -m wsl_t3.cli log sync --quiet || true'
    snip(root, "harness/hooks/telemetry-sync.json", cmd=new, event="SessionEnd")
    s = tmp_path / "claude/settings.json"
    s.write_text(json.dumps({"hooks": {"SessionEnd": [
        {"matcher": "*", "hooks": [{"type": "command", "command": old.format(root=root), "timeout": 5}]},
        {"matcher": "gh-axi", "hooks": [{"type": "command", "command": "echo gh-axi"}]},
    ]}}))
    harness.install(cfg)  # legacy install: empty manifest, old-form entry pre-existing
    assert cmds(json.loads(s.read_text()), "SessionEnd") == ["echo gh-axi", new.format(root=root)]
    harness.install(cfg)  # idempotent: still exactly one telemetry entry, now managed
    assert cmds(json.loads(s.read_text()), "SessionEnd") == ["echo gh-axi", new.format(root=root)]
    assert all(st == "ok" for n, st, _ in harness.status(cfg) if "hook_merge" in n)


def test_merge_hooks_legacy_telemetry_variants_removed_user_hooks_kept(tmp_path):
    root = tmp_path
    old_forms = [
        f'[ -x "{root}/.venv/bin/python" ] && "{root}/.venv/bin/python" -m wsl_t3.cli log sync --quiet || true',
        f'[ -x "{root}/.venv/bin/python" ] && "{root}/.venv/bin/python" -m wsl_t3.cli log sync || true',
        "python3 -m wsl_t3.cli log sync --quiet || true",
        "python3 -m wsl_t3.cli log sync",
    ]
    old_forms.append(f'[ -x "{root}/.venv/bin/python" ] && "{root}/.venv/bin/python" -I -m wsl_t3.cli log sync --quiet || true')
    user_cmds = ["echo keep-me", "python3 -m wsl_t3.cli log sync --verbose || true", "gh axi hook"]
    settings = {"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": c} for c in old_forms + user_cmds]}]}}
    new = f'[ -x "{root}/.venv/bin/python" ] && "{root}/.venv/bin/python" -I -m wsl_t3.cli log sync --quiet --background || true'
    snip_path = snip(tmp_path, "telemetry-sync.json", cmd=new.replace(str(root), "{root}"), event="SessionEnd")
    managed = {}
    out = harness.merge_hooks(settings, [snip_path], root, managed=managed)
    assert cmds(out, "SessionEnd") == user_cmds + [new]  # legacy gone, user hooks untouched, new -I form added
    assert managed == {"telemetry-sync.json": [["SessionEnd", new]]}


def test_merge_hooks_does_not_adopt_unmanaged_same_command(tmp_path):
    cfg = hcfg(tmp_path)
    (tmp_path / "state").mkdir()
    s = tmp_path / "claude/settings.json"
    a = snip(cfg["root"], "harness/hooks/a.json")
    snip(cfg["root"], "harness/hooks/b.json", cmd="{root}/b.sh")
    s.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": f"{cfg['root']}/x.sh"}]}]}}))
    harness.install(cfg)  # user added the exact command before any manifest existed
    assert cmds(json.loads(s.read_text())) == [f"{cfg['root']}/x.sh", f"{cfg['root']}/b.sh"]  # not duplicated, not adopted
    managed = json.loads((cfg["paths"]["state_dir"] / "managed_hooks.json").read_text())
    assert managed == {"b.json": [["Stop", f"{cfg['root']}/b.sh"]]}
    for f in (cfg["root"] / "harness/hooks").glob("*.json"):
        f.unlink()
    harness.install(cfg)  # snippets removed: managed b.sh is cleaned, the user's unmanaged x.sh copy survives
    assert cmds(json.loads(s.read_text())) == [f"{cfg['root']}/x.sh"]


def test_merge_hooks_skips_malformed_snippet_groups(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"hooks": {"Stop": "nope", "Pre": ["str", {"hooks": [{"command": "ok"}]}]}}))
    notjson = tmp_path / "nj.json"
    notjson.write_text("{")
    warns = []
    out = harness.merge_hooks({}, [bad, notjson], tmp_path, warn=warns.append)
    assert cmds(out, "Pre") == ["ok"] and "Stop" not in out["hooks"] and len(warns) == 3


def test_merge_hook_script(tmp_path):
    script, settings = SRC / "scripts/merge_hook.py", tmp_path / "s.json"
    sn = snip(tmp_path, "snip.json")
    run = lambda *a: subprocess.run([sys.executable, str(script), str(sn), "--settings", str(settings), "--root", "/r", *a], capture_output=True, text=True)
    settings.write_text("{broken")
    r = run()
    assert r.returncode != 0 and "Traceback" not in r.stderr and settings.read_text() == "{broken"
    settings.write_text('{"env": {"A": "1"}}')
    assert "added 1" in run().stdout and json.loads(settings.read_text())["env"] == {"A": "1"}
    assert "already present" in run().stdout  # genuine idempotent case: valid snippet, hooks already in
    # fail-closed: a broken snippet must never look like "already present" (exit status is the check)
    sn.write_text(json.dumps({"hooks": {"Stop": "bad"}}))
    r = run()
    assert r.returncode != 0 and "already present" not in r.stdout and "no usable hook groups" in r.stderr
    sn.write_text("{broken")
    r = run()
    assert r.returncode != 0 and "already present" not in r.stdout and "cannot read/parse" in r.stderr
    sn.write_text(json.dumps({"nope": 1}))
    r = run()
    assert r.returncode != 0 and "no 'hooks' object" in r.stderr
    sn = snip(tmp_path, "snip.json")  # restore the valid snippet: still the idempotent case
    r = run()
    assert r.returncode == 0 and "already present" in r.stdout


def test_config_bad_env_and_empty_telemetry(tmp_path, monkeypatch):
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WSL_T3_TELEMETRY_SOURCES_JSON", "{nope")
    with pytest.raises(SystemExit, match="WSL_T3_TELEMETRY_SOURCES_JSON"):
        config.load()
    monkeypatch.delenv("WSL_T3_TELEMETRY_SOURCES_JSON")
    cfg = {"telemetry": None}
    config._apply_telemetry_defaults_and_env(cfg)
    assert cfg["telemetry"]["sources"] and "/tmp/*" in cfg["telemetry"]["exclude_globs"]
    cfg = {"telemetry": {"sources": None}}
    config._apply_telemetry_defaults_and_env(cfg)
    assert cfg["telemetry"]["sources"]


def test_config_yaml_excludes_tmp():
    import yaml
    assert "/tmp/*" in yaml.safe_load((SRC / "config.yaml").read_text())["telemetry"]["exclude_globs"]


def test_doctor_embedder_and_corrupt_db(tmp_path, monkeypatch):
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    cfg = config.load()
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda n: None)
    cfg["telemetry"]["embedder"] = "fastembed"
    rows = {n: (s, d) for n, s, d in doctor.checks(cfg, offline=True)}
    assert rows["telemetry embedder"][0] == "warn"
    cfg["telemetry"]["embedder"] = "auto"
    assert {n: s for n, s, _ in doctor.checks(cfg, offline=True)}["telemetry embedder"] == "ok"
    (cfg["paths"]["state_dir"] / "wsl_t3.db").write_bytes(b"this is not a sqlite database" * 50)
    rows = {n: s for n, s, _ in doctor.checks(cfg, offline=True)}
    assert rows["telemetry store"] == "FAIL"


def test_doctor_counts_without_loading_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    cfg = config.load()
    Store(cfg)
    monkeypatch.setattr(Store, "signals", lambda *a, **k: pytest.fail("signals() loads every row"), raising=True)
    d = {n: det for n, _, det in doctor.checks(cfg, offline=True)}
    assert "signals=0" in d["telemetry store"] and "cursors=0" in d["telemetry store"]


def test_doctor_surfaces_telemetry_notices(tmp_path, monkeypatch):
    """DEGRADED-patch notices must surface in doctor (cheap variant: stored verdicts only, no clustering)."""
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    cfg = config.load()
    st = Store(cfg)
    st.put_patch_eval({"slug": "p1", "verdict": "DEGRADED"})
    rows = {n: (s, det) for n, s, det in doctor.checks(cfg, offline=True)}
    assert rows["telemetry notices"][0] == "warn"
    assert "p1" in rows["telemetry notices"][1] and "DEGRADED" in rows["telemetry notices"][1]
    # no degraded patches -> no notices row at all
    st.db.execute("delete from patch_evals")
    st.commit()
    assert "telemetry notices" not in {n for n, _, _ in doctor.checks(cfg, offline=True)}


def prop(**kw):
    return {"lever": "hook", "title": "T", "summary": "s", **kw}


def test_audit_payload_confidence_coercion(cfg):
    cl = {"fingerprint": "fp", "id": 1}
    conf = lambda v: notion.audit_payload(cfg, prop(confidence=v), cl, {})["fit_score"]
    assert conf(0.85) == 85 and conf(90) == 90 and conf("high") == 85 and conf("low") == 25 and conf("85%") == 85
    assert conf("garbage") == 50 and conf(None) == 50 and conf(250) == 100
    p = notion.audit_payload(cfg, prop(), cl, {})
    assert p["fit_score"] < cfg["notion"]["confidence"]["high"]
    assert notion.validate_payload(cfg, p)


def test_audit_scheme_only_for_audit_items(cfg):
    p = notion.audit_payload(cfg, prop(confidence=70), {"fingerprint": "fp", "id": 1}, {})
    notion.validate_payload(cfg, p)
    p["item_type"] = "repo"
    with pytest.raises(ValueError, match="must be a URL"):
        notion.validate_payload(cfg, p)


@pytest.fixture
def repo_cfg(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "skills").mkdir(parents=True)
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True, env={**os.environ})
    git("init", "-q", "-b", "main")
    (repo / "README").write_text("x")
    (repo / "config.yaml").write_text((SRC / "config.yaml").read_text())
    git("add", "-A")
    git("commit", "-qm", "init")
    monkeypatch.setenv("WSL_T3_VERIFY_CMD", "true")
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WSL_T3_STAGED_DIR", str(tmp_path / "staged"))
    monkeypatch.setattr(config, "ROOT", repo)
    monkeypatch.setenv("WSL_T3_HOME", str(repo))
    c = config.load()
    return c, git, tmp_path


def stage(tmp_path, slug="my-skill", meta=None, raw_meta=None):
    d = tmp_path / "staged" / f"2026-01-01-{slug}"
    d.mkdir(parents=True)
    (d / "SKILL.draft.md").write_text(f"---\nname: {slug}\ndescription: d\n---\n\n# x\n")
    if meta is not None or raw_meta is not None:
        (d / "audit_meta.json").write_text(raw_meta if raw_meta is not None else json.dumps(meta))
    return d


def seed_cluster(cfg):
    st = Store(cfg)
    cid = st.upsert_cluster({"polarity": "FRICTION", "embedder": "tfidf", "fingerprint": "fp1", "count": 2, "session_count": 2,
                             "impact_score": 1.0, "first_ts": time.time(), "last_ts": time.time(), "centroid": None, "status": "staged"})
    return st, cid


def test_apply_bad_audit_meta_fails_before_worktree(repo_cfg):
    cfg, git, tmp = repo_cfg
    stage(tmp, raw_meta="{oops")
    with pytest.raises(SystemExit, match="invalid JSON"):
        apply.apply(cfg, "my-skill", local_only=True)
    assert "upgrade/my-skill" not in git("branch", "--list").stdout
    assert not (cfg["paths"]["state_dir"] / "worktrees").exists()


def test_apply_publish_failure_records_nothing(repo_cfg, monkeypatch):
    cfg, git, tmp = repo_cfg
    st, cid = seed_cluster(cfg)
    stage(tmp, meta={"cluster_id": cid, "fingerprint": "fp1", "lever": "skill"})
    monkeypatch.setattr(apply, "_publish", lambda *a: 1)
    assert apply.apply(cfg, "my-skill") == 1
    assert st.patch_eval("my-skill") is None and st.cluster(cid)["status"] == "staged"


def test_apply_local_only_not_marked_applied_and_publish_marks(repo_cfg, monkeypatch):
    cfg, git, tmp = repo_cfg
    st, cid = seed_cluster(cfg)
    stage(tmp, meta={"cluster_id": cid, "fingerprint": "fp1", "lever": "skill"})
    assert apply.apply(cfg, "my-skill", local_only=True) == 0
    assert st.patch_eval("my-skill")["verdict"] == "PENDING_MERGE" and st.cluster(cid)["status"] == "staged"
    apply.rollback(cfg, "my-skill")  # drops the unmerged branch
    monkeypatch.setattr(apply, "_publish", lambda *a: 0)
    assert apply.apply(cfg, "my-skill") == 0
    assert st.cluster(cid)["status"] == "applied"


def test_rollback_records_only_after_publish_and_by_sha(repo_cfg, monkeypatch):
    cfg, git, tmp = repo_cfg
    st, cid = seed_cluster(cfg)
    stage(tmp, meta={"cluster_id": cid, "fingerprint": "fp1", "lever": "skill"})
    assert apply.apply(cfg, "my-skill", local_only=True) == 0
    git("merge", "--no-ff", "-qm", "merge it", "upgrade/my-skill")
    sha = git("rev-parse", "HEAD").stdout.strip()
    (cfg["paths"]["state_dir"] / "apply" / "my-skill.json").unlink()  # rollback by bare SHA, no record
    monkeypatch.setattr(apply, "_publish", lambda *a: 1)
    assert apply.rollback(cfg, sha) == 1
    assert st.patch_eval("my-skill")["verdict"] == "PENDING_MERGE"
    git("worktree", "remove", "--force", str(cfg["paths"]["state_dir"] / "worktrees" / f"rollback-{sha[:7]}"))
    git("branch", "-D", f"rollback/{sha[:7]}")
    monkeypatch.setattr(apply, "_publish", lambda *a: 0)
    assert apply.rollback(cfg, sha) == 0
    assert st.patch_eval("my-skill")["verdict"] == "ROLLED_BACK" and st.cluster(cid)["status"] == "candidate"


def test_rollback_local_only_does_not_record_rollback(repo_cfg, monkeypatch):
    cfg, git, tmp = repo_cfg
    st, cid = seed_cluster(cfg)
    stage(tmp, meta={"cluster_id": cid, "fingerprint": "fp1", "lever": "skill"})
    assert apply.apply(cfg, "my-skill", local_only=True) == 0
    git("merge", "--no-ff", "-qm", "merge it", "upgrade/my-skill")
    (cfg["paths"]["state_dir"] / "apply" / "my-skill.json").unlink()  # rollback by bare SHA, no record
    sha = git("rev-parse", "HEAD").stdout.strip()
    monkeypatch.setattr(apply, "_publish", lambda *a: 0)
    assert apply.rollback(cfg, sha, local_only=True) == 0
    assert st.patch_eval("my-skill")["verdict"] == "PENDING_MERGE"  # local-only revert never reached main: patch still live
    assert st.cluster(cid)["status"] == "staged"
    git("worktree", "remove", "--force", str(cfg["paths"]["state_dir"] / "worktrees" / f"rollback-{sha[:7]}"))
    git("branch", "-D", f"rollback/{sha[:7]}")
    assert apply.rollback(cfg, sha) == 0  # a real rollback still records
    assert st.patch_eval("my-skill")["verdict"] == "ROLLED_BACK" and st.cluster(cid)["status"] == "candidate"


@pytest.mark.parametrize("argv", [["--help"], ["shim", "--help"], ["shim", "verify", "--help"]])
def test_cli_help_renders_without_traceback(argv):
    # Regression: an unescaped '%' in an argparse help string crashes --help on Python 3.14 (and TypeErrors on 3.12).
    r = subprocess.run([sys.executable, "-m", "wsl_t3.cli", *argv], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "Traceback" not in r.stderr
