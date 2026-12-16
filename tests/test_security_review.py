"""Real git boundaries and evidence forgery regressions; synthetic credentials only."""
import datetime as dt
import json
import subprocess
from pathlib import Path

import pytest

from wsl_t3 import security_review as sec


def git(repo, *args):
    return subprocess.run(['git', *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, 'init', '-q')
    git(tmp_path, 'config', 'user.email', 'test@example.invalid')
    git(tmp_path, 'config', 'user.name', 'Test')
    (tmp_path / 'app.py').write_text('value = 1\n')
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-qm', 'baseline')
    return tmp_path


def change(repo, text, name='app.py'):
    (repo / name).write_text(text)
    git(repo, 'add', name)


def report(repo, **kw):
    current = sec.assess(repo, **kw)
    return {**{k: current[k] for k in ('schema', 'policy_version', 'base', 'head', 'tree_digest', 'tier')},
            'status': 'pass', 'reviewer': {'id': 'fresh-test-reviewer', 'independent': True},
            'checks': [{'name': a, 'status': 'pass'} for a in sec.AREAS], 'findings': [], 'coverage_gaps': []}


def test_staged_secret_cannot_be_hidden_by_unstaged_cleanup(repo):
    secret = 'ghp_' + 'Q' * 30
    change(repo, f'key = "{secret}"\n')
    (repo / 'app.py').write_text('key = None\n')
    r = sec.assess(repo, staged=True, tier='tier0')
    assert r['status'] == 'blocked'
    assert secret not in sec.safe_json(r)
    assert sec.assess(repo, tier='tier0')['status'] == 'skipped'


def test_tier0_guard_does_not_escalate_or_audit(repo, monkeypatch):
    change(repo, 'app.get("/public")\nsubprocess.run(cmd)\n')
    monkeypatch.setattr(sec.shutil, 'which', lambda _: pytest.fail('auditor probed at tier0'))
    r = sec.assess(repo, staged=True, tier='tier0', audit=True)
    assert r['status'] == 'skipped' and r['tier'] == 'tier0' and r['llm_tokens'] == 0
    assert r['signals'] == []


def test_permission_endpoint_and_auth_escalation(repo):
    change(repo, '@app.get("/users/{id}")\ndef user(id):\n    return db.lookup(id)\n')
    r = sec.assess(repo, task='scratch local-only')
    assert r['tier'] == 'tier2' and r['status'] == 'incomplete'
    assert 'endpoint' in r['signals']
    change(repo, 'permissions: write-all\n')
    assert 'permissions' in sec.assess(repo)['signals']


def test_removed_auth_escalates(repo):
    change(repo, '@login_required\ndef view(): pass\n')
    git(repo, 'commit', '-qm', 'protected')
    change(repo, 'def view(): pass\n')
    assert sec.assess(repo)['tier'] == 'tier2'


def test_dependency_audit_unknown_is_never_tier2_pass(repo):
    change(repo, '{"dependencies":{}}\n', 'package.json')
    r = sec.assess(repo, tier='tier2')
    assert r['status'] == 'incomplete'
    assert {'name': 'dependency-audit', 'status': 'unavailable'} in r['checks']
    assert sec.validate(repo, report(repo, tier='tier2'), tier='tier2')['status'] == 'incomplete'


def test_stale_digest_and_malformed_findings_fail_closed(repo):
    change(repo, 'value = 2\n')
    r = report(repo, tier='tier2')
    assert sec.validate(repo, r, tier='tier2')['status'] == 'pass'
    change(repo, 'value = 3\n')
    assert sec.validate(repo, r, tier='tier2')['status'] == 'incomplete'
    r = report(repo, tier='tier2'); r['findings'] = [None]
    assert sec.validate(repo, r, tier='tier2')['status'] == 'incomplete'


def test_foreign_tenant_finding_cannot_self_clear_blocker(repo):
    change(repo, '@app.get("/users/{id}")\ndef user(id): return db.lookup(id)\n')
    r = report(repo)
    r['findings'] = [{'id': 'tenant-1', 'severity': 'high', 'confidence': 'confirmed', 'category': 'authz',
        'location': {'path': 'app.py', 'line': 2}, 'exploit_sketch': 'Synthetic tenant B retrieves tenant A object by ID.',
        'fix': 'Filter lookup by authenticated tenant.', 'blocker': False}]
    out = sec.validate(repo, r)
    assert out['status'] == 'blocked' and out['findings'][0]['blocker'] is True


def test_secret_in_reviewer_report_rejected_and_never_echoed(repo):
    r = report(repo, tier='tier2')
    secret = 'sk-proj-' + 'X' * 32
    r['reviewer']['id'] = secret
    out = sec.validate(repo, r, tier='tier2')
    assert out['status'] == 'incomplete'
    assert secret not in sec.safe_json(out)


def test_private_key_and_url_sanitation():
    text = '-----BEGIN ' + 'PRIVATE KEY-----\n' + 'A' * 80 + '\n-----END PRIVATE KEY-----'
    encoded = sec.safe_json({'location': text, 'url': 'https://user:password@example.invalid/a?pii=name'})
    assert 'AAAA' not in encoded and 'password' not in encoded and 'pii=name' not in encoded


@pytest.mark.parametrize('kind', ['binary', 'large', 'symlink'])
def test_unsupported_changes_are_incomplete(repo, kind):
    if kind == 'symlink':
        (repo / 'app.py').unlink(); (repo / 'app.py').symlink_to('/etc/passwd')
    else:
        (repo / 'app.py').write_bytes(b'x\0x' if kind == 'binary' else b'x' * (sec.MAX_BYTES + 1))
    assert sec.assess(repo)['status'] == 'incomplete'


def test_timeout_is_not_clean(repo, monkeypatch):
    def timeout(*a, **kw):
        raise subprocess.TimeoutExpired('git', 2)
    monkeypatch.setattr(sec.subprocess, 'Popen', timeout)
    assert sec.assess(repo)['coverage_gaps'] == ['command-timeout-or-unavailable']


def test_waiver_expiry_digest_and_secrets(repo):
    change(repo, 'value=2\n')
    r = report(repo, tier='tier2'); r['coverage_gaps'] = ['needs-followup']
    now = dt.datetime.now(dt.timezone.utc)
    waiver = {'tree_digest': r['tree_digest'], 'owner': 'human', 'reason': 'Reviewed compensating control',
              'issued_at': (now-dt.timedelta(minutes=1)).isoformat(), 'expires_at': (now+dt.timedelta(days=1)).isoformat()}
    assert sec.validate(repo, r, waiver=waiver, tier='tier2')['status'] == 'waived'
    waiver['expires_at'] = (now-dt.timedelta(seconds=1)).isoformat()
    assert sec.validate(repo, r, waiver=waiver, tier='tier2')['status'] == 'incomplete'
    secret = 'ghp_' + 'Q' * 30
    change(repo, secret)
    assert sec.validate(repo, r, waiver=waiver, tier='tier2')['status'] == 'blocked'


def test_committed_target_ignores_working_changes(repo):
    base = git(repo, 'rev-parse', 'HEAD')
    change(repo, 'value=2\n'); git(repo, 'commit', '-qm', 'next')
    before = sec.assess(repo, base=base, head='HEAD', tier='tier1')
    (repo / 'app.py').write_text('ghp_' + 'X' * 30)
    after = sec.assess(repo, base=base, head='HEAD', tier='tier1')
    assert before['tree_digest'] == after['tree_digest'] and after['status'] == 'pass'


def test_docs_do_not_escalate_code_change(repo):
    change(repo, 'value=2\n')
    change(repo, '@app.get("/docs-example")\n', 'README.md')
    assert sec.assess(repo, task='scratch')['tier'] == 'tier0'


def test_packet_is_opt_in_and_tier0_has_no_context(repo):
    change(repo, 'value=2\n')
    r = sec.assess(repo, tier='tier0'); sec.add_packet(repo, r)
    assert 'review_context' not in r
    r = sec.assess(repo, tier='tier2'); sec.add_packet(repo, r)
    assert 'value=2' in r['review_context'] and r['status'] == 'incomplete'


def test_cli_exit_codes(repo):
    import sys
    cmd = [sys.executable, '-m', 'wsl_t3.cli', 'security']
    r = subprocess.run([*cmd, 'check', '--repo', str(repo), '--tier', 'tier0', '--staged'], capture_output=True, text=True)
    assert r.returncode == 0 and json.loads(r.stdout)['status'] == 'skipped'
    change(repo, 'value=2\n')
    r = subprocess.run([*cmd, 'check', '--repo', str(repo), '--tier', 'tier2'], capture_output=True, text=True)
    assert r.returncode == 1 and json.loads(r.stdout)['status'] == 'incomplete'


def test_untracked_new_endpoint_is_scanned(repo):
    (repo / 'new.py').write_text('@app.get("/public")\n')
    r = sec.assess(repo, task='scratch')
    assert r['tier'] == 'tier2' and 'new.py' in r['paths']
    assert sec.assess(repo, staged=True, tier='tier0')['paths'] == []


def test_deleted_auth_file_is_risk(repo):
    change(repo, '@login_required\ndef view(): pass\n')
    git(repo, 'commit', '-qm', 'auth')
    (repo / 'app.py').unlink()
    assert sec.assess(repo)['tier'] == 'tier2'


def test_subprocess_output_budget_is_enforced_while_running(repo):
    import sys
    with pytest.raises(sec.Incomplete, match='output-budget-exceeded'):
        sec._run(repo, [sys.executable, '-c', "import sys; sys.stdout.write('x'*2000000)"], limit=1000)


def test_real_commit_guard(repo, tmp_path):
    import os
    import shlex
    import sys
    root = Path(__file__).resolve().parents[1]
    bin_dir = tmp_path / 'bin'; bin_dir.mkdir()
    wrapper = bin_dir / 'wsl-t3'
    wrapper.write_text('#!/bin/sh\nexec '+shlex.quote(sys.executable)+' -m wsl_t3.cli "$@"\n')
    wrapper.chmod(0o755)
    secret = 'ghp_' + 'Q' * 30
    change(repo, secret)
    r = subprocess.run(['bash', str(root / 'scripts/security-pre-commit.sh')], cwd=repo,
                       env={**os.environ, 'PATH': str(bin_dir)+os.pathsep+os.environ['PATH']},
                       text=True, capture_output=True, timeout=10)
    assert r.returncode == 1 and json.loads(r.stdout)['status'] == 'blocked'
    assert secret not in r.stdout + r.stderr


def test_native_audit_requires_complete_json_and_never_audits_another_tree(repo, monkeypatch):
    change(repo, '{}\n', 'package-lock.json')
    original = sec._run
    calls = []
    payload = {'metadata': {'vulnerabilities': {'total': 0}}}
    def run(root, args, **kwargs):
        if args[0] == 'npm':
            calls.append(args)
            return json.dumps(payload).encode()
        return original(root, args, **kwargs)
    monkeypatch.setattr(sec, '_run', run)
    monkeypatch.setattr(sec.shutil, 'which', lambda _: '/fake/npm')
    assert sec.assess(repo, audit=True)['status'] == 'pass'
    assert '--ignore-scripts' in calls[0] and '--audit-level=low' in calls[0]
    payload.clear()
    assert sec.assess(repo, audit=True)['status'] == 'incomplete'
    calls.clear()
    assert sec.assess(repo, audit=True, staged=True)['status'] == 'incomplete'
    assert calls == []


def test_explicit_tier_and_negation_preserve_scratch():
    assert sec.lifecycle('tier2 prepare feature')['tier'] == 'tier2'
    assert sec.lifecycle('tier0 scratch; no deployment or network changes')['tier'] == 'tier0'
    assert sec.lifecycle('scratch local-only, do not deploy production')['tier'] == 'tier0'


def test_symlinked_ancestor_cannot_escape_repo(repo, tmp_path):
    import shutil
    directory = repo / 'nested'; directory.mkdir()
    change(repo, 'value=1\n', 'nested/file.py'); git(repo, 'commit', '-qm', 'nested file')
    outside = tmp_path / 'outside'; outside.mkdir()
    (outside / 'file.py').write_text('ghp_' + 'Q' * 30)
    shutil.rmtree(directory); directory.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        sec._open_blob(repo, 'nested/file.py')
    assert sec.assess(repo)['status'] == 'incomplete'


def test_added_lines_cannot_spoof_diff_headers(repo):
    change(repo, '++ b/README.md\n@app.get("/private")\n')
    assert sec.assess(repo, tier='tier1')['tier'] == 'tier2'


def test_unicode_endpoint_path_is_inventoried(repo):
    change(repo, '@app.get("/private")\n', 'café.py')
    assert sec.assess(repo, tier='tier1')['tier'] == 'tier2'


def test_truncated_private_key_diff_bodies_never_leave_packet(repo):
    body = 'B' * 64
    pem = '-----BEGIN ' + 'PRIVATE KEY-----\n' + body + '\n'
    change(repo, pem); git(repo, 'commit', '-qm', 'synthetic previous key')
    change(repo, 'value=2\n')
    r = sec.assess(repo, tier='tier2'); sec.add_packet(repo, r)
    assert body not in sec.safe_json(r)
    change(repo, pem + 'value=3\n')
    r = sec.assess(repo, tier='tier2'); sec.add_packet(repo, r)
    assert r['status'] == 'blocked' and 'review_context' not in r


def test_contaminated_reviewer_finding_is_not_retained(repo):
    r = report(repo, tier='tier2')
    r['findings'] = [{'fix': '-----BEGIN ' + 'PRIVATE KEY-----\n+' + 'B'*64}]
    result = sec.validate(repo, r, tier='tier2')
    assert result['status'] == 'incomplete' and result['findings'] == []


@pytest.mark.parametrize('settings', [[], {'enabledPlugins': []}])
def test_doctor_tolerates_malformed_plugin_config(repo, tmp_path, settings):
    home = tmp_path / 'home'; (home / '.claude').mkdir(parents=True)
    (home / '.claude/settings.json').write_text(json.dumps(settings))
    ok, detail = sec.diagnostics(repo, home=home)
    assert not ok and 'owners=0' in detail and 'unverified' in detail


def test_subdirectory_invocation_cannot_bypass_credentials(repo):
    nested = repo / 'src'; nested.mkdir()
    change(repo, 'value=1\n', 'src/app.py'); git(repo, 'commit', '-qm', 'nested baseline')
    change(repo, 'ghp_' + 'Q'*30 + '\n', 'src/app.py')
    at_root = sec.assess(repo)
    at_nested = sec.assess(nested)
    assert at_root['status'] == at_nested['status'] == 'blocked'
    assert at_root['tree_digest'] == at_nested['tree_digest']
    assert sec.assess(nested, staged=True, tier='tier0')['status'] == 'blocked'


@pytest.mark.parametrize('dependency', ['uv.lock', 'Cargo.lock', 'nested/package.json'])
@pytest.mark.parametrize('also_npm', [False, True])
def test_unrelated_native_auditor_cannot_clear_other_dependency_changes(repo, monkeypatch, dependency, also_npm):
    change(repo, '{}\n', 'package-lock.json'); git(repo, 'commit', '-qm', 'npm baseline')
    (repo / dependency).parent.mkdir(exist_ok=True)
    change(repo, '{}\n', dependency)
    if also_npm:
        change(repo, '{"version":2}\n', 'package-lock.json')
    original = sec._run
    def run(root, args, **kwargs):
        if args[0] in ('npm', 'pip-audit'):
            pytest.fail('unrelated auditor would incorrectly discharge uncovered paths')
        return original(root, args, **kwargs)
    monkeypatch.setattr(sec, '_run', run)
    monkeypatch.setattr(sec.shutil, 'which', lambda _: '/fake/auditor')
    r = sec.assess(repo, audit=True)
    assert r['status'] == 'incomplete' and 'dependency-audit-unavailable' in r['coverage_gaps']


@pytest.mark.parametrize('deleted', [False, True])
def test_git_attributes_cannot_hide_risk_as_binary_diff(repo, deleted):
    change(repo, 'app.py -diff\n', '.gitattributes'); git(repo, 'commit', '-qm', 'attributes baseline')
    if deleted:
        (repo / 'app.py').unlink()
    else:
        change(repo, '@app.get("/public")\n')
    r = sec.assess(repo, tier='tier1')
    assert r['status'] == 'incomplete' and r['coverage_gaps'] == ['binary-diff-incomplete']


def test_explicit_audit_overrides_staged_tier0_guard_only(repo):
    change(repo, '{}\n', 'package.json')
    r = sec.assess(repo, staged=True, tier='tier0', task='Run a security audit')
    assert r['tier'] == 'tier2' and r['status'] == 'incomplete'
    assert 'dependency-audit-unavailable' in r['coverage_gaps']
