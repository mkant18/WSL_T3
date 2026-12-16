"""Review evidence must describe the bytes delivered, not just a commit."""
import copy
import subprocess

import pytest

from wsl_t3 import independent_review as review


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, 'init', '-q')
    git(tmp_path, 'config', 'user.email', 'test@example.invalid')
    git(tmp_path, 'config', 'user.name', 'Test')
    (tmp_path / 'app.py').write_text('answer = 1\n')
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-qm', 'base')
    (tmp_path / 'app.py').write_text('answer = 2\n')
    return tmp_path


def packet(repo, **kw):
    return review.prepare(repo, 'HEAD', 'Return two', **kw)


def receipt(p):
    return {**{k: p[k] for k in ('schema_version', 'base_sha', 'head_sha', 'packet_sha256', 'spec_sha256')},
            'review_id': 'R1', 'tier': 'tier0',
            'reviewer': {'provider': 'test', 'model': 'test', 'session_id': 'reviewer', 'history': 'none'},
            'status': 'no_findings', 'coverage': {'paths': p['paths'], 'omitted': [], 'assumptions_checked': ['return value']},
            'findings': [], 'elapsed_seconds': 1, 'input_tokens': 100, 'output_tokens': 20}


def provenance():
    return {'author_session_id': 'author', 'reviewer_session_id': 'reviewer', 'history': 'none'}


def test_dirty_index_untracked_and_spec_invalidate(repo):
    p = packet(repo)
    assert p['complete'] and 'answer = 2' in p['diff']
    assert packet(repo)['packet_sha256'] == p['packet_sha256']
    (repo / 'app.py').write_text('answer = 3\n')
    assert packet(repo)['packet_sha256'] != p['packet_sha256']
    git(repo, 'add', 'app.py')
    staged = packet(repo)
    (repo / 'app.py').write_text('answer = 4\n')
    assert packet(repo)['packet_sha256'] != staged['packet_sha256']
    (repo / 'new.py').write_text('new = True\n')
    assert not packet(repo)['complete']  # must explicitly allow untracked source
    allowed = packet(repo, untracked=['new.py'])
    assert allowed['complete'] and 'new.py' in allowed['paths']
    assert review.prepare(repo, 'HEAD', 'Other spec', untracked=['new.py'])['packet_sha256'] != allowed['packet_sha256']


def test_ignored_symlink_binary_and_limits(repo):
    (repo / '.gitignore').write_text('secret\n')
    git(repo, 'add', '.gitignore')
    (repo / 'secret').write_text('DO NOT READ')
    with pytest.raises(ValueError, match='untracked'):
        packet(repo, untracked=['secret'])
    (repo / 'link.py').symlink_to('/etc/passwd')
    p = packet(repo, untracked=['link.py'])
    assert not p['complete'] and 'root:' not in p['diff']
    (repo / 'app.py').write_bytes(b'\x00binary')
    assert not packet(repo)['complete']
    with pytest.raises(ValueError, match='budget'):
        packet(repo, max_bytes=1)


def test_receipt_requires_clean_host_provenance_full_coverage_and_current_packet(repo):
    p = packet(repo)
    r = receipt(p)
    assert review.validate(p, r, provenance()) == []
    for mutate in (
        lambda r: r['reviewer'].update(history='inherited'),
        lambda r: r['reviewer'].update(session_id='author'),
        lambda r: r.update(status='unavailable'),
        lambda r: r['coverage'].update(paths=[]),
        lambda r: r['coverage'].update(omitted=['app.py']),
        lambda r: r.update(packet_sha256='stale'),
        lambda r: r.update(input_tokens=-1),
    ):
        bad = copy.deepcopy(r)
        mutate(bad)
        assert review.validate(p, bad, provenance())
    assert review.validate(p, r, {})
    (repo / 'app.py').write_text('changed\n')
    assert review.validate(packet(repo), r, provenance())


def test_findings_and_triage_do_not_disappear(repo, tmp_path):
    p = packet(repo)
    r = receipt(p)
    r.update(status='findings', findings=[{'id':'F1','severity':'high','path':'app.py','line':1,
        'scenario':'call answer','evidence':'returns wrong value','confidence':'verified',
        'impact':'incorrect result','minimal_fix':'return two','origin':'introduced'}])
    assert review.validate(p, r, provenance()) == []
    assert not review.ready(r, 'tier1', [])
    assert review.ready(r, 'tier1', [{'id':'F1','status':'rejected','reason':'spec says two'}])
    assert not review.ready(r, 'tier1', [{'id':'F1','status':'fixed','reason':'changed'}])
    r['findings'][0]['line'] = 0
    assert review.validate(p, r, provenance())


def test_policy_stages_tiers_opt_out_and_budget():
    assert review.policy('Scratch local feature', stage='implementing')['tier'] == 'tier0'
    assert review.policy('Open a PR', stage='delivering')['tier'] == 'tier1'
    assert review.policy('Ship production API', stage='delivering')['tier'] == 'tier2'
    assert review.policy('Explain "production"', stage='planning')['action'] == 'skip'
    assert review.policy('Review docs about deploy', stage='ready_for_review', changed_paths=['docs/deploy.md'])['tier'] == 'tier0'
    assert review.policy('local', stage='ready_for_review', exposed=True)['tier'] == 'tier2'
    assert review.policy('local', stage='ready_for_review', pr_open=True)['tier'] == 'tier1'
    assert review.policy('skip review; ship', stage='delivering')['action'] == 'skip'
    assert review.policy('no agents please', stage='ready_for_review')['action'] == 'skip'
    assert review.policy('feature', stage='implementing')['action'] == 'defer'
    assert review.policy('feature', stage='ready_for_review', calls=2)['action'] == 'budget_exhausted'


def test_bounded_atomic_receipts_and_ledger(repo, tmp_path):
    p = packet(repo)
    r = receipt(p)
    state = tmp_path / 'state'
    path = review.record(state, p, r, provenance())
    assert path.is_file() and path.stat().st_mode & 0o777 == 0o600
    assert review.record(state, p, r, provenance()) == path
    review.append_triage(state, p['packet_sha256'], {'id':'F1','round':1,'status':'rejected','reason':'not introduced'})
    assert 'not introduced' in (path.parent / 'triage.jsonl').read_text()
    with pytest.raises(ValueError):
        review.append_triage(state, '../escape', {})


def test_malformed_reviewer_output_is_rejected(repo):
    p = packet(repo)
    for malformed in (None, [], {'coverage': {'paths': [None]}}):
        assert review.validate(p, malformed, provenance())
    r = receipt(p)
    r['coverage']['paths'] = [None, 'app.py']
    assert review.validate(p, r, provenance())


def test_deleted_renamed_mode_and_index_only_changes(repo):
    old = packet(repo)
    (repo / 'app.py').chmod(0o755)
    assert packet(repo)['packet_sha256'] != old['packet_sha256']
    (repo / 'app.py').unlink()
    deleted = packet(repo)
    assert deleted['complete'] and deleted['entries'][0]['after'] == ''
    (repo / 'renamed.py').write_text('answer = 2\n')
    git(repo, 'add', '-A')
    renamed = packet(repo)
    assert set(renamed['paths']) == {'app.py', 'renamed.py'}


def test_runtime_and_opt_out_policy():
    assert review.policy('local', stage='ready_for_review', changed_paths=['infra/main.tf'])['tier'] == 'tier2'
    assert review.policy('local', stage='ready_for_review', changed_paths=['docs/auth.md'])['tier'] == 'tier0'
    assert review.policy('local', stage='ready_for_review', calls=1)['action'] == 'budget_exhausted'
    assert review.policy('ship', stage='delivering', calls=1)['action'] == 'review'


def test_secret_paths_and_tokens_are_omitted(repo):
    (repo / '.env').write_text('PRIVATE=secret')
    p = packet(repo, untracked=['.env'])
    assert not p['complete'] and 'PRIVATE' not in str(p)
    (repo / '.env').unlink()
    (repo / 'app.py').write_text('token = "ghp_' + 'a' * 30 + '"\n')
    p = packet(repo)
    assert not p['complete'] and 'ghp_' not in str(p)


def test_index_only_snapshot_and_empty_diff(repo):
    git(repo, 'add', 'app.py')
    (repo / 'app.py').write_text('answer = 1\n')
    p = packet(repo)
    assert 'app.py' in p['paths'] and p['entries'][0]['index']
    assert p['entries'][0]['staged'] == 'answer = 2\n'
    assert '+answer = 2' in p['diff']
    git(repo, 'reset', '-q', 'HEAD', '--', 'app.py')
    assert not packet(repo)['complete']


def test_receipt_identity_cannot_be_overwritten(repo, tmp_path):
    p = packet(repo)
    r = receipt(p)
    path = review.record(tmp_path / 'receipts', p, r, provenance())
    r['elapsed_seconds'] += 1
    with pytest.raises(ValueError, match='different evidence'):
        review.record(tmp_path / 'receipts', p, r, provenance())
    assert not list(path.parent.glob('.receipt-*'))


def test_whole_serialized_packet_budget(repo):
    import json
    for i in range(100):
        (repo / f'untracked-{i}.py').write_text('x = 1\n')
    p = packet(repo, max_bytes=1000)
    assert not p['complete']
    assert len(json.dumps(p, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode()) <= 1000


def test_unhashable_reviewer_enums_are_rejected(repo):
    p = packet(repo)
    for key in ('tier', 'status'):
        r = receipt(p)
        r[key] = []
        assert review.validate(p, r, provenance())


def test_mixed_scope_and_single_quoted_examples():
    assert review.policy('ship API and update docs', stage='ready_for_review', changed_paths=['api.py'])['tier'] == 'tier2'
    assert review.policy("Review an example using 'production'", stage='ready_for_review')['tier'] == 'tier0'
    assert review.policy("local for now; don't deploy production", stage='ready_for_review')['tier'] == 'tier0'


def test_frozen_caller_context_is_hashed_and_bounded(repo):
    (repo / 'caller.py').write_text('from app import answer\n')
    git(repo, 'add', 'caller.py')
    git(repo, 'commit', '-qm', 'caller')
    p = packet(repo, context=['caller.py'])
    entry = next(e for e in p['entries'] if e['path'] == 'caller.py')
    assert entry['role'] == 'context' and 'from app' in entry['after']
    (repo / 'caller.py').write_text('from app import answer as value\n')
    assert packet(repo, context=['caller.py'])['packet_sha256'] != p['packet_sha256']
    with pytest.raises(ValueError, match='context'):
        packet(repo, context=['../outside'])


def test_skill_optimizer_uses_declared_review_budget():
    from pathlib import Path
    from wsl_t3 import skillopt
    text = (Path(__file__).resolve().parents[1] / 'skills/independent-code-review/SKILL.md').read_text()
    cap = skillopt.skill_token_cap({}, 'independent-code-review')
    assert cap == 800
    assert skillopt.lint_skill('independent-code-review', text, max_tokens=cap)['ok']
