"""Advisory independent-review packets and evidence. No model calls or git writes.

Run ``python -m wsl_t3.independent_review --help`` for packet preparation.
Provenance is supplied by the invoking host, never trusted from reviewer JSON.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

MAX_BYTES = 160_000
BUDGETS = {
    'tier0': {'calls': 1, 'input_tokens': 12000, 'output_tokens': 2000, 'timeout_seconds': 180},
    'tier1': {'calls': 2, 'input_tokens': 24000, 'output_tokens': 4000, 'timeout_seconds': 300},
    'tier2': {'calls': 2, 'input_tokens': 40000, 'output_tokens': 6000, 'timeout_seconds': 480},
}


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode()


def _hash(value):
    return hashlib.sha256(_json(value)).hexdigest()


def _git(root, *args):
    env = dict(os.environ, GIT_LITERAL_PATHSPECS='1')
    with subprocess.Popen(['git', '-C', str(root), *args], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=env) as process:
        output = process.stdout.read(MAX_BYTES + 1)
        if len(output) > MAX_BYTES:
            process.kill()
            process.wait()
            raise ValueError('git discovery/read byte budget exceeded')
        if process.wait() != 0:
            raise ValueError('git read failed: ' + args[0])
        return output


def _paths(root, *args):
    return [p.decode('utf-8') for p in _git(root, *args).split(b'\0') if p]


def prepare(root, base, spec, *, untracked=(), context=(), max_bytes=MAX_BYTES):
    """Freeze base/index/worktree bytes. Untracked files require an explicit allowlist.

    Whole packet is bounded; omitted, binary, secret-looking and linked paths make
    coverage incomplete. Never follow symlinks, including parent directories.
    """
    root = Path(root).resolve()
    if not isinstance(spec, str) or len(spec.encode()) > max_bytes or not 0 < max_bytes <= MAX_BYTES:
        raise ValueError('invalid spec or packet byte budget')
    base_sha = _git(root, 'rev-parse', '--verify', base + '^{commit}').decode().strip()
    head = _git(root, 'rev-parse', 'HEAD').decode().strip()
    unknown = set(_paths(root, 'ls-files', '--others', '--exclude-standard', '-z'))
    allowed = set(untracked)
    if not allowed <= unknown:
        raise ValueError('allowlist must contain only nonignored untracked paths')
    changed = set(_paths(root, 'diff', '--name-only', '--no-renames', '-z', base_sha, '--'))
    changed |= set(_paths(root, 'diff', '--cached', '--name-only', '--no-renames', '-z', base_sha, '--'))
    changed |= unknown
    context = set(context)
    for name in context:
        if Path(name).is_absolute() or '..' in Path(name).parts:
            raise ValueError('context must stay inside the repository')
        if _paths(root, 'ls-files', '-z', '--', name) != [name]:
            raise ValueError('context must name individual tracked files')
    changed |= context
    entries, omitted, patches = [], [], []
    used = len(spec.encode())
    for name in sorted(changed):
        path = root / name
        if name in unknown and name not in allowed:
            omitted.append({'path': name, 'reason': 'untracked_not_allowed'})
            continue
        if re.search(r'(^|/)(\.env(?:\..*)?|.*\.(pem|key)|credentials[^/]*)$', name, re.I):
            omitted.append({'path': name, 'reason': 'sensitive_path'})
            continue
        if any(p.is_symlink() for p in [path, *path.parents] if p != root):
            omitted.append({'path': name, 'reason': 'symlink'})
            continue
        tree = _git(root, 'ls-tree', '-z', base_sha, '--', name)
        before = b''
        before_mode = None
        if tree:
            metadata = tree.split(b'\t', 1)[0].split()
            before_mode = metadata[0].decode()
            if metadata[1] != b'blob' or before_mode == '120000':
                omitted.append({'path': name, 'reason': 'unsupported_base_mode'})
                continue
            size = int(_git(root, 'cat-file', '-s', metadata[2].decode()))
            if size > max_bytes - used:
                omitted.append({'path': name, 'reason': 'byte_budget'})
                continue
            before = _git(root, 'cat-file', 'blob', metadata[2].decode())
        after, mode = b'', None
        if path.exists():
            st = path.stat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes - used - len(before):
                omitted.append({'path': name, 'reason': 'unsupported_or_oversized'})
                continue
            mode = '100755' if st.st_mode & 0o111 else '100644'
            with path.open('rb') as f:
                after = f.read(max_bytes + 1)
        index_bytes = _git(root, 'ls-files', '--stage', '-z', '--', name)
        index = index_bytes.decode()
        staged, staged_mode = b'', None
        if index_bytes:
            rows = [row for row in index_bytes.split(b'\0') if row]
            metadata = rows[0].split(b'\t', 1)[0].split()
            if len(rows) != 1 or metadata[2] != b'0' or metadata[0] not in (b'100644', b'100755'):
                omitted.append({'path': name, 'reason': 'unsupported_index_or_conflict'})
                continue
            staged_mode = metadata[0].decode()
            size = int(_git(root, 'cat-file', '-s', metadata[1].decode()))
            if size > max_bytes - used - len(before) - len(after):
                omitted.append({'path': name, 'reason': 'byte_budget'})
                continue
            staged = _git(root, 'cat-file', 'blob', metadata[1].decode())
        try:
            if b'\0' in before + after + staged:
                raise UnicodeError()
            old, new, indexed = before.decode('utf-8'), after.decode('utf-8'), staged.decode('utf-8')
        except UnicodeError:
            omitted.append({'path': name, 'reason': 'binary'})
            continue
        # Common credential forms are coverage gaps, never sent to a model.
        if re.search(r'(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|-----BEGIN .*PRIVATE KEY-----)', old + new + indexed):
            omitted.append({'path': name, 'reason': 'possible_secret'})
            continue
        entry = {'path': name, 'role': 'context' if name in context else 'change', 'base_mode': before_mode, 'mode': mode,
                 'before': old, 'after': new, 'index': index,
                 'staged': indexed, 'staged_mode': staged_mode}
        patch = ''.join(difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                           fromfile='a/' + name, tofile='b/' + name))
        if indexed != new or staged_mode != mode:
            patch += ''.join(difflib.unified_diff(old.splitlines(keepends=True), indexed.splitlines(keepends=True),
                                                fromfile='a/' + name, tofile='index/' + name))
        cost = len(_json(entry)) + len(patch.encode())
        if used + cost > max_bytes:
            omitted.append({'path': name, 'reason': 'byte_budget'})
            continue
        used += cost
        entries.append(entry)
        patches.append(patch)
    payload = {'schema_version': 1, 'base_sha': base_sha, 'head_sha': head,
               'spec': spec, 'spec_sha256': _hash(spec), 'entries': entries,
               'paths': [e['path'] for e in entries], 'omitted': omitted,
               'complete': bool(spec.strip()) and bool(entries) and not omitted, 'diff': '\n'.join(patches)}
    if _git(root, 'rev-parse', 'HEAD').decode().strip() != head:
        raise ValueError('repository changed during packet preparation')
    payload['packet_sha256'] = _hash(payload)
    if len(_json(payload)) > max_bytes:
        count = len(entries) + len(omitted)
        payload.update(entries=[], paths=[], diff='', complete=False,
                       omitted=[{'path': '*', 'reason': 'packet_byte_budget', 'count': count}])
        payload['packet_sha256'] = _hash({k: v for k, v in payload.items() if k != 'packet_sha256'})
        if len(_json(payload)) > max_bytes:
            raise ValueError('spec/metadata exceeds packet byte budget')
    return payload


def policy(task, *, stage, changed_paths=(), exposed=False, pr_open=None, calls=0):
    """Classify only trusted scope signals; no filesystem or network reads."""
    if stage not in {'planning', 'implementing', 'ready_for_review', 'delivering'}:
        raise ValueError('invalid stage')
    text = re.sub(r'"[^"\n]*"|`[^`\n]*`|(?<!\w)\'[^\'\n]*\'(?!\w)', '', task.lower())
    tier = 'tier0'
    runtime = [p for p in changed_paths if not p.startswith(('docs/', 'specs/')) and not p.endswith('.md')]
    if pr_open or re.search(r'\b(?:pr|pull request|internal merge)\b', text):
        tier = 'tier1'
    clauses = re.split(r'[.;\n]|\b(?:and|but)\b', text)
    deployment = ' '.join(c for c in clauses
                          if not re.search(r"\b(?:explain|docs|describe|documentation)\b|\b(?:do not|don't|never|no)\s+(?:ship|release|deploy)\b", c))
    if exposed or (stage != 'planning' and re.search(r'\b(?:ship|release|prod|production|deploy|exposed)\b', deployment)):
        tier = 'tier2'
    if any(re.search(r'(^|/)(?:deploy|infra|auth)(?:[/.]|$)|(^|/)Dockerfile$', p) for p in runtime):
        tier = 'tier2'
    action = 'review'
    if stage == 'planning' or re.search(r'\b(?:skip|no|without)\s+(?:independent\s+)?(?:review|agents?|subagents?|sub-agents?)\b|\b(?:do not|don\'t) (?:review|spawn|use agents?|run agents?)\b', text):
        action = 'skip'
    elif stage == 'implementing':
        action = 'defer'
    elif calls >= BUDGETS[tier]['calls']:
        action = 'budget_exhausted'
    return {'tier': tier, 'stage': stage, 'action': action, 'budget': dict(BUDGETS[tier])}


def validate(packet, receipt, provenance):
    """Return evidence defects. Success is valid review evidence, not ship approval."""
    errors = []
    if not isinstance(receipt, dict) or not isinstance(provenance, dict):
        return ['invalid receipt or host provenance']
    unhashed = {k: v for k, v in packet.items() if k != 'packet_sha256'}
    if not packet.get('complete') or packet.get('packet_sha256') != _hash(unhashed):
        errors.append('incomplete or altered packet')
    for key in ('schema_version', 'base_sha', 'head_sha', 'packet_sha256', 'spec_sha256'):
        if receipt.get(key) != packet.get(key):
            errors.append('mismatched ' + key)
    reviewer = receipt.get('reviewer')
    if not isinstance(reviewer, dict):
        reviewer = {}
    if (not all(isinstance(reviewer.get(k), str) and reviewer[k].strip() for k in ('provider', 'model', 'session_id'))
        or reviewer.get('history') != 'none' or provenance.get('history') != 'none'
        or not provenance.get('author_session_id')
        or reviewer.get('session_id') != provenance.get('reviewer_session_id')
        or reviewer.get('session_id') == provenance.get('author_session_id')):
        errors.append('clean independent host provenance required')
    if receipt.get('status') not in ('findings', 'no_findings'):
        errors.append('review unavailable or incomplete')
    coverage = receipt.get('coverage')
    if (not isinstance(coverage, dict) or coverage.get('omitted') != []
        or not isinstance(coverage.get('paths'), list)
        or not all(isinstance(p, str) for p in coverage['paths'])
        or sorted(coverage['paths']) != sorted(packet['paths'])
        or not isinstance(coverage.get('assumptions_checked'), list) or not coverage['assumptions_checked']):
        errors.append('full coverage required')
    if receipt.get('tier') not in tuple(BUDGETS) or not isinstance(receipt.get('review_id'), str) or not receipt.get('review_id'):
        errors.append('missing review identity or tier')
    for key in ('elapsed_seconds', 'input_tokens', 'output_tokens'):
        if type(receipt.get(key)) is not int or receipt[key] < 0:
            errors.append('invalid ' + key)
    findings = receipt.get('findings')
    if not isinstance(findings, list):
        errors.append('invalid findings')
        findings = []
    if (receipt.get('status') == 'no_findings') != (not findings):
        errors.append('status contradicts findings')
    ids = set()
    for f in findings:
        if not isinstance(f, dict):
            errors.append('invalid finding')
            continue
        if (not all(isinstance(f.get(k), str) and f[k].strip() for k in ('id', 'scenario', 'evidence', 'impact', 'minimal_fix'))
            or f.get('severity') not in ('critical', 'high', 'medium', 'low')
            or f.get('confidence') not in ('verified', 'hypothesis')
            or f.get('origin') not in ('introduced', 'pre_existing')
            or f.get('path') not in packet['paths'] or type(f.get('line')) is not int or f['line'] < 1
            or str(f.get('id')) in ids):
            errors.append('invalid finding')
        ids.add(str(f.get('id')))
    return errors


def ready(receipt, tier, triage):
    """Readiness for this review alone. Fixed code requires a new cold receipt."""
    if tier not in BUDGETS or receipt.get('status') not in ('findings', 'no_findings'):
        return False
    decisions = {r['id']: r for r in triage}
    return all(f.get('origin') == 'pre_existing' or f.get('severity') == 'low'
               or (decisions.get(f['id'], {}).get('status') == 'rejected'
                   and decisions[f['id']].get('reason', '').strip())
               for f in receipt.get('findings', []))


def _directory(state, digest):
    if not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise ValueError('invalid packet hash')
    directory = Path(state) / 'independent-review' / digest
    if any(p.is_symlink() for p in [directory, *directory.parents]):
        raise ValueError('symlink state path')
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory


def record(state, packet, receipt, provenance):
    errors = validate(packet, receipt, provenance)
    if errors:
        raise ValueError('; '.join(errors))
    data = _json({'receipt': receipt, 'provenance': provenance})
    if len(data) > MAX_BYTES:
        raise ValueError('receipt byte budget exceeded')
    # Immutable evidence, exclusive creation; no overwrite of another review.
    directory = _directory(state, packet['packet_sha256'])
    filename = _hash({'review_id': receipt['review_id'], 'session': receipt['reviewer']['session_id']}) + '.json'
    path = directory / filename
    fd, temporary = tempfile.mkstemp(prefix='.receipt-', dir=directory)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(temporary, path)  # atomic publication, never overwrite
        except FileExistsError:
            if path.is_symlink() or path.read_bytes() != data:
                raise ValueError('receipt identity already recorded with different evidence') from None
    finally:
        os.unlink(temporary)
    return path


def append_triage(state, digest, row):
    if (not isinstance(row, dict) or not row.get('id') or type(row.get('round')) is not int
        or not 1 <= row['round'] <= 3 or row.get('status') not in {'open', 'fixed', 'deferred', 'rejected'}
        or (row['status'] in {'deferred', 'rejected'} and not str(row.get('reason', '')).strip())
        or (row['status'] == 'fixed' and not re.fullmatch(r'[a-f0-9]{64}', str(row.get('fix_snapshot', ''))))):
        raise ValueError('invalid triage row')
    data = _json(row) + b'\n'
    path = _directory(state, digest) / 'triage.jsonl'
    if len(data) > 4096 or (path.exists() and path.stat().st_size + len(data) > MAX_BYTES):
        raise ValueError('triage byte budget exceeded')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'ab') as f:
        f.write(data)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--root', default='.')
    ap.add_argument('--base', required=True)
    ap.add_argument('--spec-file', type=Path, required=True)
    ap.add_argument('--untracked', action='append', default=[])
    ap.add_argument('--context', action='append', default=[], help='tracked caller/contract path to freeze')
    args = ap.parse_args()
    packet = prepare(args.root, args.base, args.spec_file.read_text(), untracked=args.untracked, context=args.context)
    print(_json(packet).decode())
    return 0 if packet['complete'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
