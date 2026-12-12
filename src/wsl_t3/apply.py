"""Safe effectuation loop: staged proposal -> upgrade/<slug> worktree (main checkout never touched) -> verify -> PR; rollback."""
import json
import os
import re
import shlex
import subprocess
import time

from . import manifest, tokens
from .harness import git

SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
MAX_INSTRUCTION_TOKENS = 150


def _staged(cfg, slug):
    base = cfg["paths"]["staged_dir"]
    hits = [d for d in sorted(base.glob("*")) if d.is_dir() and (d.name == slug or d.name.endswith("-" + slug))] if base.is_dir() else []
    if len(hits) != 1:
        raise SystemExit(f"{len(hits)} staged proposals match '{slug}' in {base}" + ("".join(f"\n  {h.name}" for h in hits)))
    return hits[0]


def _changes(d, slug, cfg=None):
    """Staged artifact -> [(repo-relative path, text)].

    Supports skill, instruction, hook, prompt_practices.yaml, and telemetry_rules.yaml drafts.
    """
    out = []
    if (d / "SKILL.draft.md").exists():
        t = (d / "SKILL.draft.md").read_text()
        m = re.search(r"^name:\s*(\S+)", t, re.M)
        if not m or not SLUG.match(m.group(1)):
            raise SystemExit("SKILL.draft.md needs a frontmatter name: matching [a-z0-9-]+")
        out.append((f"skills/{m.group(1)}/SKILL.md", t))
    if (d / "CLAUDE.md.snippet").exists():
        t = (d / "CLAUDE.md.snippet").read_text()
        if tokens.count(t) > MAX_INSTRUCTION_TOKENS:
            raise SystemExit(f"instruction snippet is {tokens.count(t)} tokens (> {MAX_INSTRUCTION_TOKENS}); make it a skill or shrink it")
        out.append((f"harness/instructions/{slug}.md", t))
    if (d / "hook.settings.snippet.json").exists():
        t = (d / "hook.settings.snippet.json").read_text()
        from . import audit  # local import: the same validator audit-finalize uses, so an unsafe hook
        # proposal is rejected here before it ever reaches ~/.claude/settings.json via a worktree
        try:
            audit._check_hook_artifact(json.loads(t))
        except ValueError as e:
            raise SystemExit(f"hook snippet rejected as unsafe: {e}")
        out.append((f"harness/hooks/{slug}.json", t))
    if (d / "prompt_practices.yaml").exists():
        t = (d / "prompt_practices.yaml").read_text()
        import yaml
        try:
            parsed = yaml.safe_load(t)
        except Exception as e:
            raise SystemExit(f"prompt_practices.yaml invalid YAML: {e}")
        if not isinstance(parsed, dict) or not isinstance(parsed.get("practices"), dict):
            raise SystemExit("prompt_practices.yaml must contain a 'practices' mapping")
        if cfg is not None:
            from . import shim_review
            rev = shim_review.review(cfg, rules_path=d / "prompt_practices.yaml")
            b = rev.get("budget") or {}
            if b.get("over") or b.get("over_cap_intents") or b.get("over_cap_pairs") or b.get("ellipsis"):
                raise SystemExit(f"prompt_practices.yaml failed shim budget lint: {b}")
        out.append(("harness/prompt_practices.yaml", t))
    if (d / "telemetry_rules.yaml").exists():
        t = (d / "telemetry_rules.yaml").read_text()
        import yaml
        try:
            parsed = yaml.safe_load(t)
        except Exception as e:
            raise SystemExit(f"telemetry_rules.yaml invalid YAML: {e}")
        if not isinstance(parsed, dict) or not isinstance(parsed.get("thresholds"), dict):
            raise SystemExit("telemetry_rules.yaml must contain a 'thresholds' mapping")
        out.append(("harness/telemetry_rules.yaml", t))
    if not out:
        raise SystemExit(
            f"{d.name}: no auto-applicable artifact (need SKILL.draft.md, CLAUDE.md.snippet, "
            "hook.settings.snippet.json, prompt_practices.yaml or telemetry_rules.yaml); apply it manually"
        )
    return out


def _audit_meta(d):
    f = d / "audit_meta.json"
    if not f.is_file():
        return None
    try:
        meta = json.loads(f.read_text())
    except ValueError as e:
        raise SystemExit(f"{f}: invalid JSON ({e}); fix or delete it")
    if not isinstance(meta, dict):
        raise SystemExit(f"{f}: expected a JSON object")
    return meta


def _rec(cfg, slug):
    return cfg["paths"]["state_dir"] / "apply" / f"{slug}.json"


def _worktree(cfg, branch, base="main"):
    wt = cfg["paths"]["state_dir"] / "worktrees" / branch.replace("/", "-")
    git(cfg["root"], "worktree", "add", "-q", "-b", branch, str(wt), base)
    return wt


def _verify(wt):
    cmd = os.environ.get("WSL_T3_VERIFY_CMD", "bash scripts/verify.sh")
    env = {k: v for k, v in os.environ.items() if k not in ("WSL_T3_HOME", "WSL_T3_STATE_DIR", "WSL_T3_STAGED_DIR")}
    r = subprocess.run(shlex.split(cmd), cwd=wt, env=env, capture_output=True, text=True)
    print("--- verify (last lines) ---\n" + "\n".join((r.stdout + r.stderr).strip().splitlines()[-12:]))
    print(f"--- verify {'PASSED' if r.returncode == 0 else 'FAILED'} (exit {r.returncode}) ---")
    return r.returncode == 0


def _publish(wt, branch, title, body, local_only):
    if local_only:
        print(f"local-only: branch {branch} at {wt} (nothing pushed)")
        return 0
    git(wt, "push", "-q", "-u", "origin", branch)
    r = subprocess.run(["gh", "pr", "create", "--base", "main", "--head", branch, "--title", title, "--body", body], cwd=wt)
    return r.returncode


def apply(cfg, slug, local_only=False):
    root = cfg["root"]
    if not SLUG.match(slug):
        raise SystemExit("slug must match [a-z0-9-]+")
    d = _staged(cfg, slug)
    changes = _changes(d, slug, cfg=cfg)
    meta = _audit_meta(d)  # fail before any worktree/branch exists
    branch = f"upgrade/{slug}"
    if not git(root, "rev-parse", "--verify", "-q", "main", check=False):
        raise SystemExit("no 'main' branch")
    if git(root, "rev-parse", "--verify", "-q", branch, check=False):
        raise SystemExit(f"{branch} exists; 'wsl-t3 rollback {slug}' drops it")
    base = git(root, "rev-parse", "main")
    wt = _worktree(cfg, branch)
    assert git(wt, "rev-parse", "--abbrev-ref", "HEAD") == branch != "main"
    for rel, text in changes:
        (wt / rel).parent.mkdir(parents=True, exist_ok=True)
        (wt / rel).write_text(text)
    git(wt, "add", "-A")
    if not git(wt, "status", "--porcelain"):
        git(root, "worktree", "remove", "--force", str(wt))
        git(root, "branch", "-D", branch)
        raise SystemExit("nothing to apply: harness already matches the proposal")
    git(wt, "commit", "-q", "-m", f"wsl-t3 apply: {slug}\n\nStaged proposal: {d.name}")
    commit = git(wt, "rev-parse", "HEAD")
    rec = _rec(cfg, slug)
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(json.dumps({"slug": slug, "branch": branch, "base": base, "commit": commit, "worktree": str(wt)}))
    manifest.ensure(cfg, True)
    print(git(wt, "diff", "--stat", f"{base}..{branch}"))
    print(git(wt, "diff", f"{base}..{branch}"))
    if not _verify(wt):
        print(f"branch kept at {wt} for inspection; 'wsl-t3 rollback {slug}' drops it")
        return 1
    rc = _publish(wt, branch, f"wsl-t3 apply: {slug}", f"Applies staged proposal `{d.name}` (verify.sh passed locally).\n\nRollback: `wsl-t3 rollback {slug}`", local_only)
    if meta is not None and rc == 0:  # only record once the branch/PR actually exists
        from .store import Store
        st = Store(cfg)
        st.put_patch_eval({
            "slug": slug,
            "applied_ts": time.time(),
            "effective_ts": None,
            "cluster_id": meta.get("cluster_id"),
            "fingerprint": meta.get("fingerprint"),
            "lever": meta.get("lever"),
            "pre_health": meta.get("pre_health"),
            "pre_cluster_rate": meta.get("pre_cluster_rate"),
            "pre_win_rate": meta.get("pre_win_rate"),
            "verdict": "PENDING_MERGE",
        })
        if meta.get("cluster_id") and not local_only:  # a local-only branch is not an applied patch
            st.set_cluster_status(meta["cluster_id"], "applied")
    return rc


def _is_ancestor(root, sha):
    return subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", sha, "main"], capture_output=True).returncode == 0


def _merged_commit(root, rec, ref):
    """The commit on main that carries the change (merge commit, squash commit, or the apply commit itself), else None."""
    if rec and _is_ancestor(root, rec["commit"]):
        m = git(root, "rev-list", "--ancestry-path", "--merges", "--reverse", f"{rec['commit']}..main").splitlines()
        return m[0] if m else rec["commit"]
    if SLUG.match(ref):
        g = git(root, "log", "main", "-n1", "--format=%H", "--fixed-strings", f"--grep=wsl-t3 apply: {ref}")
        if g:
            return g
    sha = git(root, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False)
    return sha if sha and _is_ancestor(root, sha) else None


def _slug_for_sha(root, sha):
    """Slug of the apply a commit (or merge commit) carries, read from its message / parents' messages."""
    parents = git(root, "rev-list", "--parents", "-n1", sha).split()[1:]
    for c in [sha, *parents]:
        m = re.search(r"wsl-t3 apply: ([a-z0-9][a-z0-9-]*)|upgrade/([a-z0-9][a-z0-9-]*)", git(root, "log", "-n1", "--format=%B", c))
        if m:
            return m.group(1) or m.group(2)
    return None


def _record_rollback(cfg, ref, sha=None):
    db = cfg["paths"]["state_dir"] / "wsl_t3.db"
    if not db.exists():
        return
    from .store import Store
    st = Store(cfg)
    candidates = [ref, f"audit-{ref}"]
    if ref.startswith("audit-"):
        candidates.append(ref.removeprefix("audit-"))
    if sha and (slug := _slug_for_sha(cfg["root"], sha)):  # rollback by commit SHA
        candidates += [slug, f"audit-{slug}"]
    row = next((st.patch_eval(c) for c in candidates if st.patch_eval(c)), None)
    if row:
        st.update_patch_eval(row["slug"], verdict="ROLLED_BACK")
        if row.get("cluster_id"):  # candidate (not open) so the audit can re-propose it
            st.set_cluster_status(row["cluster_id"], "candidate", reason=f"rolled back {row['slug']}")


def rollback(cfg, ref, local_only=False):
    root = cfg["root"]
    rf = _rec(cfg, ref)
    rec = json.loads(rf.read_text()) if rf.exists() else None
    sha = _merged_commit(root, rec, ref)
    if rec and not sha:  # never merged: restore the pre-apply snapshot by dropping branch + worktree
        git(root, "worktree", "remove", "--force", rec["worktree"], check=False)
        git(root, "branch", "-D", rec["branch"], check=False)
        git(root, "worktree", "prune")
        rf.unlink()
        manifest.ensure(cfg, True)
        _record_rollback(cfg, ref)
        print(f"dropped unmerged {rec['branch']}; main still at {git(root, 'rev-parse', '--short', 'main')} (if a PR is open: gh pr close {rec['branch']})")
        return 0
    if not sha:
        raise SystemExit(f"'{ref}' is neither an applied slug nor a commit on main")
    branch = f"rollback/{ref if rec else sha[:7]}"
    wt = _worktree(cfg, branch)
    merge = ["-m", "1"] if len(git(root, "rev-list", "--parents", "-n1", sha).split()) > 2 else []
    r = subprocess.run(["git", "-C", str(wt), "revert", "--no-edit", *merge, sha], capture_output=True, text=True)
    if r.returncode:
        git(wt, "revert", "--abort", check=False)
        git(root, "worktree", "remove", "--force", str(wt), check=False)
        git(root, "branch", "-D", branch, check=False)
        raise SystemExit("revert conflicts with later changes; resolve manually:\n" + r.stdout + r.stderr)
    if rec:
        git(root, "worktree", "remove", "--force", rec["worktree"], check=False)
        rf.unlink()
    manifest.ensure(cfg, True)
    print(git(wt, "show", "--stat", "--format=%s", "HEAD"))
    if not _verify(wt):
        print(f"branch kept at {wt}")
        return 1
    rc = _publish(wt, branch, f"wsl-t3 rollback: {ref}", f"Reverts {sha[:7]} (`{ref}`).", local_only)
    if rc == 0 and not local_only:  # a failed push/PR or a local-only revert leaves the patch live on main: do not mark it rolled back
        _record_rollback(cfg, ref, sha)
    return rc
