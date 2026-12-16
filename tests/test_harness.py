"""Control-plane tests: everything runs in a sandboxed HOME and a throwaway git repo copy; the real config/repo are untouched."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from wsl_t3 import tokens

SRC = Path(__file__).resolve().parents[1]
SKILL = "---\nname: fixture-skill\ndescription: fixture\n---\n\n# fixture\n"


def sh(*a, cwd, env=None, ok=True):
    r = subprocess.run(a, cwd=cwd, env=env, capture_output=True, text=True)
    assert not ok or r.returncode == 0, r.stdout + r.stderr
    return r


@pytest.fixture
def sb(tmp_path):
    home, repo = tmp_path / "home", tmp_path / "repo"
    for d in (".agents/skills", ".claude/skills", ".codex/skills", ".pi/agent/skills", ".hermes/skills/productivity", ".local/bin"):
        (home / d).mkdir(parents=True)
    old = home / ".claude/skills/delusional-amplifier"
    old.mkdir()
    (old / "SKILL.md").write_text("OLD")
    (home / ".claude/CLAUDE.md").write_text("# mine\n")
    for rel in ("skills", "harness", ".githooks", "config.yaml", ".gitignore"):
        s = SRC / rel
        shutil.copytree(s, repo / rel) if s.is_dir() else shutil.copy(s, repo / rel)
    (repo / "scripts").mkdir()
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("WSL_T3_")}, "HOME": str(home), "WSL_T3_HOME": str(repo),
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "WSL_T3_VERIFY_CMD": "test -f skills/fixture-skill/SKILL.md"}
    sh("git", "init", "-q", "-b", "main", cwd=repo, env=env)
    sh("git", "add", "-A", cwd=repo, env=env)
    sh("git", "commit", "-qm", "init", cwd=repo, env=env)
    st = repo / "staged/2026-01-01-fixture-skill"
    st.mkdir(parents=True)
    (st / "SKILL.draft.md").write_text(SKILL)

    class S:
        pass
    s = S()
    s.home, s.repo, s.env = home, repo, env
    s.run = lambda *a, ok=True, **e: sh(sys.executable, "-m", "wsl_t3.cli", *a, cwd=tmp_path, env={**env, **e}, ok=ok)
    s.git = lambda *a: sh("git", *a, cwd=repo, env=env).stdout.strip()
    return s


def test_token_gates():
    assert tokens.count((SRC / "harness/instructions/wsl_t3_self.md").read_text()) <= 150
    assert tokens.count((SRC / "skills/delusional-amplifier/SKILL.md").read_text()) <= 400


def test_install_sandbox(sb):
    h = sb.home
    before = sorted(str(p) for p in h.rglob("*"))
    assert "would link" in sb.run("install", "--dry-run").stdout
    assert before == sorted(str(p) for p in h.rglob("*")), "dry-run must not touch anything"
    sb.run("install")
    for skill in ("wsl-t3-ingest", "delusional-amplifier"):
        canon = h / ".agents/skills" / skill
        assert (canon / "SKILL.md").is_symlink() and (canon / "SKILL.md").resolve() == (sb.repo / "skills" / skill / "SKILL.md").resolve()
        for host in (".claude/skills", ".codex/skills", ".pi/agent/skills", ".hermes/skills/productivity"):
            assert (h / host / skill).is_symlink() and (h / host / skill / "SKILL.md").read_text() == (sb.repo / "skills" / skill / "SKILL.md").read_text()
    for host in (".claude", ".codex", ".pi/agent", ".hermes"):
        assert (h / host / "wsl_t3_self.md").resolve() == (sb.repo / "harness/instructions/wsl_t3_self.md").resolve()
    md = (h / ".claude/CLAUDE.md").read_text()
    assert "# mine" in md and "@wsl_t3_self.md" in md
    bk = list((h / ".local/state/wsl_t3/backups").rglob("*"))
    assert any(p.is_file() and p.read_text() == "OLD" for p in bk), "old skill must be backed up"
    assert any(p.is_file() and p.read_text() == "# mine\n" for p in bk), "old CLAUDE.md must be backed up"
    assert os.access(h / ".local/bin/wsl-t3", os.X_OK)
    assert sb.git("config", "core.hooksPath") == ".githooks"
    again = sb.run("install").stdout
    assert "link" not in again and "back up" not in again, "second install must be a no-op"
    rows = [l for l in sb.run("doctor", "--offline", ok=False).stdout.splitlines() if "harness" in l]
    assert rows and all(l.split()[0] == "ok" for l in rows), rows


def test_hook_merge_status_without_manifest(sb):
    """Hooks installed but no managed_hooks.json (fresh/legacy state) must not spuriously warn;
    install still migrates legacy hooks and adopts them into the manifest on the next run."""
    settings = sb.home / ".claude" / "settings.json"
    # precise filter: the tmp_path column contains the test name, so match the check name only
    hook_rows = lambda: [l for l in sb.run("doctor", "--offline", ok=False).stdout.splitlines()
                         if "harness hook_merge" in l]

    # nothing installed at all -> warn
    assert hook_rows()[0].split()[0] == "warn"

    # legacy state: old-form telemetry hook + current web-fallback + prompt-shim hooks, no manifest -> ok
    settings.write_text(json.dumps({"hooks": {
        "SessionEnd": [{"hooks": [{"type": "command",
                                   "command": "python3 -m wsl_t3.cli log sync --quiet || true"},
                                  {"type": "command", "command": f'[ -x "{sb.repo}/.venv/bin/python" ] && "{sb.repo}/.venv/bin/python" -I -m wsl_t3.cli resources resume || true'}]}],
        "PostToolUse": [{"matcher": "WebFetch|WebSearch",
                         "hooks": [{"type": "command", "command": "python3 ~/.local/bin/web_fallback.py"}]}],
        "UserPromptSubmit": [{"matcher": "",
                              "hooks": [{"type": "command",
                                         "command": f'[ -x "{sb.repo}/.venv/bin/python" ] && "{sb.repo}/.venv/bin/python" -I -m wsl_t3.prompt_shim --host claude || true'}]}],
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
                                                      "command": f'[ -f "{sb.repo}/harness/hooks/guard_destructive.py" ] && python3 -I "{sb.repo}/harness/hooks/guard_destructive.py"'}]}],
        "Stop": [{"hooks": [{"type": "command",
                             "command": f'[ -f "{sb.repo}/harness/hooks/stop_verify.py" ] && python3 -I "{sb.repo}/harness/hooks/stop_verify.py"'}]}],
        "SessionStart": [{"matcher": "*", "hooks": [{"type": "command",
                                                     "command": f'[ -x "{sb.repo}/.venv/bin/python" ] && "{sb.repo}/.venv/bin/python" -I -m wsl_t3.cli log notice || true'}]}],
    }}))
    assert hook_rows()[0].split()[0] == "ok"

    # Missing the new resume hook must warn, even if legacy telemetry is present.
    old_settings = json.loads(settings.read_text())
    old_settings["hooks"]["SessionEnd"][0]["hooks"].pop()
    settings.write_text(json.dumps(old_settings))
    assert hook_rows()[0].split()[0] == "warn"

    # the next install still performs the migration/adoption (install uses the strict check)
    assert "merge hooks" in sb.run("install").stdout
    cmds = [h["command"] for g in json.loads(settings.read_text())["hooks"]["SessionEnd"] for h in g["hooks"]]
    assert any("-I -m wsl_t3.cli log sync" in c for c in cmds), cmds
    assert "python3 -m wsl_t3.cli log sync --quiet || true" not in cmds
    assert (sb.repo / "state" / "managed_hooks.json").is_file()
    assert hook_rows()[0].split()[0] == "ok"


def test_apply_and_rollback_local(sb):
    main0, tree0 = sb.git("rev-parse", "main"), sb.git("rev-parse", "main^{tree}")
    sb.run("apply", "fixture-skill", "--local-only")
    assert sb.git("rev-parse", "main") == main0 and sb.git("rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert not (sb.repo / "skills/fixture-skill").exists(), "main checkout must stay untouched"
    assert sb.git("show", "upgrade/fixture-skill:skills/fixture-skill/SKILL.md") == SKILL.strip()
    assert sb.run("apply", "fixture-skill", "--local-only", ok=False).returncode != 0, "second apply refuses"
    sb.run("rollback", "fixture-skill", "--local-only")
    assert sb.git("rev-parse", "main") == main0 and sb.git("rev-parse", "main^{tree}") == tree0
    assert sb.git("branch", "--list").replace("*", "").split() == ["main"]
    assert len(sb.git("worktree", "list").splitlines()) == 1 and sb.git("status", "--porcelain") == ""


def test_apply_failures_leave_no_trace(sb):
    assert sb.run("apply", "nope", "--local-only", ok=False).returncode != 0
    assert sb.run("apply", "fixture-skill", "--local-only", WSL_T3_VERIFY_CMD="false", ok=False).returncode != 0
    assert sb.git("rev-parse", "--verify", "main") and not (sb.repo / "skills/fixture-skill").exists()
    sb.run("rollback", "fixture-skill")
    assert sb.git("branch", "--list").replace("*", "").split() == ["main"]


def test_rollback_merged_creates_revert_branch(sb):
    base_tree = sb.git("rev-parse", "main^{tree}")
    sb.run("apply", "fixture-skill", "--local-only")
    sb.git("merge", "--no-ff", "-qm", "merge pr", "upgrade/fixture-skill")
    assert (sb.repo / "skills/fixture-skill/SKILL.md").exists()
    sb.run("rollback", "fixture-skill", "--local-only", WSL_T3_VERIFY_CMD="true")
    assert sb.git("rev-parse", "rollback/fixture-skill^{tree}") == base_tree
    assert (sb.repo / "skills/fixture-skill/SKILL.md").exists(), "main itself is not modified by rollback"


def test_sync_pulls_main_and_verifies(sb, tmp_path):
    bare = tmp_path / "origin.git"
    sh("git", "init", "-q", "--bare", "-b", "main", str(bare), cwd=tmp_path)
    sb.git("remote", "add", "origin", str(bare))
    sb.git("push", "-q", "-u", "origin", "main")
    sh("git", "clone", "-q", str(bare), str(tmp_path / "other"), cwd=tmp_path, env=sb.env)
    (tmp_path / "other/NEW").write_text("x")
    sh("git", "add", "-A", cwd=tmp_path / "other", env=sb.env)
    sh("git", "commit", "-qm", "c", cwd=tmp_path / "other", env=sb.env)
    sh("git", "push", "-q", "origin", "main", cwd=tmp_path / "other", env=sb.env)
    sb.run("install")
    assert sb.run("sync").returncode == 0 and (sb.repo / "NEW").exists()


def test_prepush_hook_blocks_main(sb):
    hook = sb.repo / ".githooks/pre-push"
    def push(ref, env=sb.env):
        return subprocess.run(["bash", str(hook)], input=f"refs/heads/x a {ref} b\n", capture_output=True, text=True, env=env)
    assert push("refs/heads/main").returncode == 1 and "blocked" in push("refs/heads/main").stderr
    assert push("refs/heads/upgrade/x").returncode == 0
    assert push("refs/heads/main", {**sb.env, "WSL_T3_ALLOW_MAIN": "1"}).returncode == 0


def test_ci_and_protect_script():
    wf = yaml.safe_load((SRC / ".github/workflows/verify.yml").read_text())
    assert "verify" in wf["jobs"] and {"pull_request", "push"} <= set(wf[True] if True in wf else wf["on"])
    assert any("scripts/verify.sh" in s.get("run", "") for s in wf["jobs"]["verify"]["steps"])
    script = SRC / "scripts/protect_main.sh"
    sh("bash", "-n", str(script), cwd=SRC)
    rs = json.loads(sh("bash", str(script), "--dry-run", cwd=SRC).stdout)
    rules = {r["type"]: r.get("parameters") for r in rs["rules"]}
    assert {"deletion", "non_fast_forward", "pull_request", "required_status_checks"} <= set(rules)
    assert rules["pull_request"]["required_approving_review_count"] == 0
    assert rules["required_status_checks"]["required_status_checks"] == [{"context": "verify"}]
    assert rs["bypass_actors"] == [] and rs["enforcement"] == "active"


def test_install_registers_guardrail_hooks_and_keeps_user_hooks(sb):
    settings = sb.home / ".claude" / "settings.json"
    mine = {"matcher": "Bash", "hooks": [{"type": "command", "command": "my-guard.sh"}]}
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [mine]}}))
    sb.run("install")
    hooks = json.loads(settings.read_text())["hooks"]
    pre = [h["command"] for g in hooks["PreToolUse"] for h in g["hooks"]]
    stop = [h["command"] for g in hooks["Stop"] for h in g["hooks"]]
    assert "my-guard.sh" in pre and any(f"{sb.repo}/harness/hooks/guard_destructive.py" in c for c in pre)
    assert any(f"{sb.repo}/harness/hooks/stop_verify.py" in c for c in stop)
    before = settings.read_text()
    assert "merge hooks" not in sb.run("install").stdout and settings.read_text() == before, "idempotent"


def _mp_skill(root, name, body="b"):
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Use when {name}\n---\n{body}\n")


def test_install_links_cached_mattpocock_skills_without_shadowing_repo_skills(sb):
    cache = sb.repo / "state" / "mattpocock_skills"
    _mp_skill(cache, "tdd")
    _mp_skill(cache, "grill-me", "UPSTREAM")  # name owned by the repo: repo wins
    sb.run("install")
    for host in (".agents/skills", ".claude/skills", ".codex/skills"):
        assert (sb.home / host / "tdd" / "SKILL.md").read_text().startswith("---\nname: tdd")
    assert "UPSTREAM" not in (sb.home / ".claude/skills/grill-me/SKILL.md").read_text()
    assert (sb.home / ".claude/skills/grill-me/SKILL.md").resolve() == (sb.repo / "skills/grill-me/SKILL.md").resolve()
    again = sb.run("install").stdout.splitlines()
    assert all(l.startswith("ok ") for l in again), "second install is a no-op"


def test_sync_mattpocock_step_is_offline_safe(sb, tmp_path):
    sb.run("install")
    base = sb.run("sync")  # default: no opt-in, no network attempt, no mention
    assert "mattpocock/skills" not in base.stdout + base.stderr and not (sb.repo / "state/mattpocock_skills").exists()
    up = tmp_path / "up"
    _mp_skill(up / "skills/engineering", "tdd")
    _mp_skill(up / "skills/in-progress", "wip")
    sh("git", "init", "-q", "-b", "main", cwd=up, env=sb.env)
    sh("git", "add", "-A", cwd=up, env=sb.env)
    sh("git", "commit", "-qm", "u", cwd=up, env=sb.env)
    on = {"WSL_T3_MATTPOCOCK_SYNC": "1", "WSL_T3_MATTPOCOCK_URL": "file://" + str(up)}
    out = sb.run("sync", **on).stdout
    assert "cached 1 skills" in out and (sb.home / ".claude/skills/tdd/SKILL.md").is_file()
    assert not (sb.home / ".claude/skills/wip").exists()
    down = sb.run("sync", WSL_T3_MATTPOCOCK_SYNC="1", WSL_T3_MATTPOCOCK_URL="file://" + str(tmp_path / "gone"))
    assert "using cache (1 skills)" in down.stdout and (sb.home / ".claude/skills/tdd/SKILL.md").is_file()


def test_mattpocock_find_skips_symlinked_skill_entries(tmp_path):
    from wsl_t3 import harness
    outside = tmp_path / "outside"
    _mp_skill(outside, "secret", "SECRET")
    src = tmp_path / "checkout"
    _mp_skill(src / "skills/eng", "good")
    (src / "skills/eng/linked").mkdir()
    (src / "skills/eng/linked/SKILL.md").symlink_to(outside / "secret/SKILL.md")  # file symlink escaping the checkout
    (src / "skills/eng/dirlink").symlink_to(outside / "secret")  # directory symlink escaping the checkout
    found = harness._mattpocock_find(src, include_in_progress=False)
    assert sorted(found) == ["good"]


def test_fetch_mattpocock_never_copies_content_through_symlinks(sb, tmp_path):
    from wsl_t3 import harness
    outside = tmp_path / "outside-secret.md"
    outside.write_text("TOP-SECRET-HOST-FILE")
    up = tmp_path / "up"
    _mp_skill(up / "skills/eng", "tdd")
    (up / "skills/eng/tdd/notes.md").symlink_to(outside)
    (up / "skills/eng/tdd/SKILL.md").unlink()
    (up / "skills/eng/tdd/SKILL.md").symlink_to(outside)  # SKILL.md itself points outside the checkout
    _mp_skill(up / "skills/eng", "ok-skill")
    sh("git", "init", "-q", "-b", "main", cwd=up, env=sb.env)
    sh("git", "add", "-A", cwd=up, env=sb.env)
    sh("git", "commit", "-qm", "up", cwd=up, env=sb.env)
    cfg = {"paths": {"state_dir": sb.repo / "state"}}
    names, err = harness.fetch_mattpocock(cfg, url=str(up))
    assert err is None and names == ["ok-skill"]
    cache = sb.repo / "state/mattpocock_skills"
    leaked = [p for p in cache.rglob("*") if p.is_file() and "TOP-SECRET" in p.read_text(errors="ignore")]
    assert leaked == []


def test_security_skill_apply_is_isolated(sb):
    staged = sb.repo / 'staged/2026-12-16-musketeer-security-review'
    staged.mkdir()
    (staged / 'SKILL.draft.md').write_text((SRC / 'skills/musketeer-security-review/SKILL.md').read_text())
    shutil.rmtree(sb.repo / 'skills/musketeer-security-review')
    sb.git('add', '-A'); sb.git('commit', '-qm', 'before security skill')
    before = sb.git('rev-parse', 'main')
    sb.run('apply', 'musketeer-security-review', '--local-only',
           WSL_T3_VERIFY_CMD='test -f skills/musketeer-security-review/SKILL.md')
    assert sb.git('rev-parse', 'main') == before
    assert sb.git('branch', '--show-current') == 'main'
    assert not (sb.repo / 'skills/musketeer-security-review').exists()
