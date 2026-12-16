"""Bounded, local security evidence. No model calls, installs, or implicit network."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import selectors
import signal
import time

from .telemetry import redact_secrets, _SECRET_PATTERNS, _PK_BEGIN_RE

POLICY_VERSION = 1
MAX_BYTES = 1_048_576
MAX_FILES = 200
AREAS = ('credentials', 'authz', 'endpoints', 'data-leaks', 'injection', 'supply-chain', 'agent-boundaries')
SKILL = 'musketeer-security-review'
# Triage signals, never treated as proof of a vulnerability.
SIGNALS = {
    'endpoint': re.compile(r'@\w+(?:\.\w+)*\.(?:route|get|post|put|delete|patch)\s*\(|\b(?:app|router)\.(?:get|post|put|delete|listen)\s*\(|\b0\.0\.0\.0\b'),
    'auth': re.compile(r'\b(?:authorize|authorization|authenticate|authentication|requires_auth|login_required|tenant_id|row.level.security)\b', re.I),
    'permissions': re.compile(r'\b(?:permissions|privileged|allowPrivilegeEscalation|write-all|pull_request_target)\s*[:=]', re.I),
    'agent-boundary': re.compile(r'\b(?:shell\s*=\s*True|os\.system\s*\(|subprocess\.|eval\s*\(|exec\s*\(|requests\.|urlopen\s*\()'),
}
_DEPENDENCY = re.compile(r'(?:^|/)(?:package(?:-lock)?\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|uv\.lock|pyproject\.toml|requirements[^/]*\.txt|Cargo\.(?:toml|lock)|go\.(?:mod|sum))$')
_DEPLOY = re.compile(r'(?:^|/)(?:Dockerfile[^/]*|docker-compose[^/]*|compose\.ya?ml|.*\.tf|vercel\.json|fly\.toml)$|(?:^|/)(?:k8s|kubernetes|deploy)/')
_DOC = re.compile(r'\.(?:md|rst|txt|png|svg|jpg)$', re.I)


def sanitize(text: str) -> str:
    """Redact before any output; URL credentials/query values are never evidence."""
    # Walk PEM lines rather than using nested repetitions on untrusted diff text.
    lines = []
    in_key = False
    for line in text.splitlines(keepends=True):
        candidate = line.lstrip(' +-\t').strip()
        if in_key:
            if re.fullmatch(r'-----END [A-Z ]*PRIVATE KEY-----', candidate):
                in_key = False
                continue
            if not candidate or re.fullmatch(r'[A-Za-z0-9+/=]{10,}', candidate) or candidate.startswith(('Proc-Type:', 'DEK-Info:')):
                continue
            in_key = False
        header = _PK_BEGIN_RE.search(line)
        if header:
            lines.append(line[:header.start()] + '[REDACTED_KEY]\n')
            in_key = True
        else:
            lines.append(line)
    text = ''.join(lines)
    text = redact_secrets(text)
    text = re.sub(r'(https?://)[^/\s@]+@', r'\1[REDACTED]@', text)
    text = re.sub(r'(https?://[^\s?]+)\?[^\s]+', r'\1?[REDACTED]', text)
    return text


def safe_json(value) -> str:
    # Sanitize strings before JSON escaping (newlines in PEM keys matter).
    def clean(x):
        if isinstance(x, str):
            return sanitize(x)
        if isinstance(x, list):
            return [clean(v) for v in x]
        if isinstance(x, dict):
            return {sanitize(str(k)): clean(v) for k, v in x.items()}
        return x
    return json.dumps(clean(value), indent=2, ensure_ascii=True)


class Incomplete(Exception):
    pass


def _run(root: Path, args: list[str], *, limit=MAX_BYTES, timeout=2) -> bytes:
    """Bound output while the child runs; kill its process group on timeout/overflow."""
    proc = None
    try:
        proc = subprocess.Popen(args, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                start_new_session=True,
                                env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
        deadline = time.monotonic() + timeout
        data = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise Incomplete('command-timeout-or-unavailable')
                chunk = os.read(proc.stdout.fileno(), min(65536, limit + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > limit:
                    raise Incomplete('output-budget-exceeded')
        if proc.wait(timeout=max(0.001, deadline - time.monotonic())):
            raise Incomplete('command-unavailable-or-failed')
        return bytes(data)
    except (OSError, subprocess.TimeoutExpired):
        raise Incomplete('command-timeout-or-unavailable') from None
    finally:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            if proc.stdout:
                proc.stdout.close()


def _git(root, *args, **kwargs):
    return _run(root, ['git', '-c', 'core.quotePath=false', '--no-pager', '--literal-pathspecs', *args], **kwargs)


def _prose(task: str) -> str:
    task = re.sub(r'```[\s\S]*?```|`[^`]*`|"[^"\n]*"|“[^”\n]*”', ' ', task)
    # Ignore clauses about documentation and negated lifecycle actions, not later positive clauses.
    clauses = re.split(r'[.!?;\n]|\bbut\b', task.lower())
    clauses = [c for c in clauses if not re.search(
        r'\b(?:explain|describe|document|documentation|readme|quoted?|example|historical)\b', c)]
    return ' '.join(re.sub(
        r'\b(?:do not|don.t|never|no|without|skip)\s+(?:\w+\s+){0,2}(?:ship\w*|releas\w*|deploy\w*|expos\w*|security\s+(?:review|audit)|audit)\b[^,;]*',
        ' ', c) for c in clauses)


def lifecycle(task: str, *, signals=(), explicit=None) -> dict:
    """Shared lifecycle vocabulary; callers provide bounded local evidence separately."""
    prose = _prose(task)
    audit = bool(re.search(r'\b(?:security (?:review|audit)|vulnerability audit)\b', prose))
    shipping = bool(re.search(r'\b(?:ship(?:ping)?|release|deploy(?:ing)?)\b.{0,60}\b(?:prod(?:uction)?|public|release|feature|app|service)\b|'
                              r'\bexpos(?:e|ing)\b.{0,40}\b(?:api|endpoint|webhook|public|network)\b', prose))
    reasons = []
    mentioned_tier = re.search(r'\btier[012]\b', prose)
    explicit = explicit or (mentioned_tier.group() if mentioned_tier else None)
    if any(s in signals for s in ('endpoint', 'auth', 'deploy', 'agent-boundary')):
        tier = 'tier2'; reasons.append('changed-trust-boundary')
    elif audit or shipping:
        tier = 'tier2'; reasons.append('explicit-audit' if audit else 'shipping-intent')
    elif explicit:
        tier = explicit; reasons.append('explicit-tier')
    elif re.search(r'\btier0\b|\bscratch\b|\bfor.now\b|\bthrowaway\b|\blocal.only\b', prose):
        tier = 'tier0'; reasons.append('local-intent')
    else:
        tier = 'tier1'; reasons.append('internal-default')
    return {'tier': tier, 'reason_codes': reasons, 'full_review_required': tier == 'tier2'}


def _open_blob(root: Path, path: str):
    """Walk directory fds with NOFOLLOW too; a symlinked ancestor must not escape."""
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        parts = Path(path).parts
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)


def snapshot(root: Path, *, base='HEAD', head=None, staged=False) -> dict:
    """Read changed tracked/untracked blobs. Never follow symlinks or external diff drivers."""
    root = Path(os.fsdecode(_git(Path(root).resolve(), 'rev-parse', '--show-toplevel')).rstrip('\n'))
    deadline = time.monotonic() + 2
    if staged and head:
        raise Incomplete('staged-and-head-conflict')
    base_sha = _git(root, 'rev-parse', '--verify', '--end-of-options', base + '^{commit}').decode().strip()
    head_sha = _git(root, 'rev-parse', '--verify', '--end-of-options', (head or 'HEAD') + '^{commit}').decode().strip()
    revs = [base_sha] + ([head_sha] if head else [])
    opts = ['--cached'] if staged else []
    diff_args = ('diff', '--no-ext-diff', '--no-textconv', '--no-renames', '--binary', *opts, *revs, '--')
    diff = initial_diff = _git(root, *diff_args)
    if re.search(rb'(?m)^(?:GIT binary patch|Binary files .+ differ)$', diff):
        raise Incomplete('binary-diff-incomplete')
    names = _git(root, 'diff', '--name-only', '-z', '--no-renames', *opts, *revs, '--').split(b'\0')
    paths = [os.fsdecode(p) for p in names if p]
    untracked = set()
    if not staged and not head:
        untracked = {os.fsdecode(p) for p in _git(root, 'ls-files', '--others', '--exclude-standard', '-z').split(b'\0') if p}
        paths.extend(sorted(untracked - set(paths)))
    if len(paths) > MAX_FILES:
        raise Incomplete('file-budget-exceeded')
    blobs = []
    total = len(diff)
    digest = hashlib.sha256(diff)
    for path in paths:
        if time.monotonic() > deadline:
            raise Incomplete('snapshot-time-budget-exceeded')
        # Reject paths that cannot be represented safely in reports or git object selectors.
        if '\n' in path or '\r' in path or Path(path).is_absolute() or '..' in Path(path).parts:
            raise Incomplete('unsafe-path')
        if head or staged:
            listing = (_git(root, 'ls-tree', '-z', head_sha, '--', path) if head else
                       _git(root, 'ls-files', '--stage', '-z', '--', path))
            if not listing:
                continue  # deleted blob
            entries = listing.split(b'\0')
            if len([e for e in entries if e]) != 1:
                raise Incomplete('unmerged-index')
            metadata = entries[0].split(b'\t')[0].decode().split()
            mode, oid = metadata[0], metadata[2] if head else metadata[1]
            if staged and metadata[2] != '0':
                raise Incomplete('unmerged-index')
            if mode not in ('100644', '100755'):
                raise Incomplete('symlink-or-submodule-change')
            size = int(_git(root, 'cat-file', '-s', oid).strip())
            if size + total > MAX_BYTES:
                raise Incomplete('blob-budget-exceeded')
            data = _git(root, 'cat-file', 'blob', oid)
        else:
            try:
                # O_NOFOLLOW protects against concurrent replacement with a symlink.
                fd = _open_blob(root, path)
            except FileNotFoundError:
                continue
            except OSError:
                raise Incomplete('unreadable-or-symlink-change') from None
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size + total > MAX_BYTES:
                    raise Incomplete('blob-budget-exceeded')
                data = stream.read(MAX_BYTES - total + 1)
        total += len(data)
        if total > MAX_BYTES or b'\0' in data:
            raise Incomplete('binary-or-budget-exceeded')
        digest.update(os.fsencode(path) + b'\0' + data)
        decoded = data.decode('utf-8', errors='replace')
        blobs.append((path, decoded))
        if path in untracked:
            addition = '\ndiff --git a/' + path + ' b/' + path + '\n+++ b/' + path + '\n@@ -0,0 +1 @@\n' + '\n'.join('+' + line for line in decoded.splitlines())
            diff += addition.encode('utf-8')
    if not head and _git(root, *diff_args) != initial_diff:
        raise Incomplete('tree-changed-during-snapshot')
    digest.update(f'{base_sha}:{head_sha}:{staged}:{bool(head)}'.encode())
    return {'root': str(root), 'base': base_sha, 'head': head_sha, 'tree_digest': 'sha256:' + digest.hexdigest(),
            'paths': paths, 'blobs': blobs, 'diff': diff.decode('utf-8', errors='replace')}


def assess(root: Path, *, task='', tier=None, base='HEAD', head=None, staged=False, audit=False) -> dict:
    started = time.monotonic()
    result = {'schema': 1, 'policy_version': POLICY_VERSION, 'base': None, 'head': None,
              'tree_digest': None, 'status': 'incomplete', 'checks': [], 'findings': [], 'coverage_gaps': []}
    result.update(lifecycle(task, explicit=tier))
    try:
        snap = snapshot(root, base=base, head=head, staged=staged)
    except Incomplete as e:
        result['coverage_gaps'] = [str(e)]
        return result
    root = Path(snap['root'])
    for key in ('base', 'head', 'tree_digest'):
        result[key] = snap[key]
    relevant = [p for p in snap['paths'] if not _DOC.search(p) or _DEPENDENCY.search(p)]
    # Signals come from changed +/- lines, not unchanged context, and never from docs.
    signals = set()
    guard_only = staged and result['tier'] == 'tier0'
    for p in relevant:
        if guard_only: continue
        if _DEPENDENCY.search(p): signals.add('dependency')
        if _DEPLOY.search(p): signals.add('deploy')
    # Parse per-file hunks so a documentation example cannot escalate a code change.
    current = None
    changed = []
    in_hunk = False
    for line in snap['diff'].splitlines():
        if line.startswith('diff --git '):
            current = None
            in_hunk = False
        elif line.startswith('@@ '):
            in_hunk = True
        elif not in_hunk and line.startswith('--- a/'):
            current = line[6:]
        elif not in_hunk and line.startswith('+++ b/'):
            current = line[6:]
        elif current in relevant and line[:1] in ('+', '-') and not line.startswith(('+++', '---')):
            changed.append(line[1:])
    text = '\n'.join(changed)
    if any('"' in p or '\t' in p or '\\' in p for p in relevant):
        result['coverage_gaps'].append('unusual-path-inventory-incomplete')
    if not guard_only:
        signals.update(name for name, rx in SIGNALS.items() if rx.search(text))
    result.update(lifecycle(task, signals=signals, explicit=tier))
    result['signals'] = sorted(signals)
    result['paths'] = [sanitize(p) for p in snap['paths']]
    for path, blob in snap['blobs']:
        for rule, rx in [('private-key', _PK_BEGIN_RE), *[(f'credential-{i}', p) for i, p in enumerate(_SECRET_PATTERNS)]]:
            for match in rx.finditer(blob):
                result['findings'].append({'id': f'SEC-{len(result["findings"])+1:03}', 'severity': 'high',
                    'confidence': 'probable', 'category': 'credentials', 'rule': rule,
                    'location': {'path': sanitize(path), 'line': blob.count('\n', 0, match.start()) + 1},
                    'exploit_sketch': 'A committed credential may grant unintended access; value omitted.',
                    'fix': 'Remove the credential; verify exposure and rotate through the owner.', 'blocker': True})
                if len(result['findings']) >= 50:
                    break
            if len(result['findings']) >= 50: break
        if len(result['findings']) >= 50: break
    result['checks'].append({'name': 'credentials', 'status': 'fail' if result['findings'] else 'pass'})
    result['checks'].append({'name': 'risk-inventory', 'status': 'pass'})
    if result['tier'] != 'tier0' and 'dependency' in signals:
        check = {'name': 'dependency-audit', 'status': 'unavailable'}
        if audit:
            dependency_paths = {p for p in relevant if _DEPENDENCY.search(p)}
            cmd = None
            if (not staged and not head and dependency_paths <= {'package.json', 'package-lock.json'} and
                (Path(root) / 'package-lock.json').is_file() and shutil.which('npm')):
                cmd = ['npm', 'audit', '--ignore-scripts', '--audit-level=low', '--json']
            elif (not staged and not head and dependency_paths <= {'requirements.txt'} and
                  shutil.which('pip-audit') and (Path(root) / 'requirements.txt').is_file()):
                cmd = ['pip-audit', '-r', 'requirements.txt', '--disable-pip', '--no-deps', '--strict', '--format', 'json']
            if cmd:
                # Failures/advisories cannot be parsed safely as a clean check. Never echo output.
                try:
                    payload = json.loads(_run(Path(root), cmd, timeout=15))
                    if cmd[0] == 'npm':
                        complete = payload.get('metadata', {}).get('vulnerabilities', {}).get('total') == 0
                    else:
                        deps = payload.get('dependencies')
                        complete = isinstance(deps, list) and all(
                            isinstance(d, dict) and d.get('version') and d.get('vulns') == [] and not d.get('skip_reason') for d in deps)
                    if complete:
                        check['status'] = 'pass'
                    if snapshot(root, base=base, head=head, staged=staged)['tree_digest'] != snap['tree_digest']:
                        check['status'] = 'unavailable'
                        result['coverage_gaps'].append('dependency-audit-tree-changed')
                except (Incomplete, ValueError, AttributeError, TypeError):
                    check['status'] = 'unavailable'
        result['checks'].append(check)
        if check['status'] != 'pass': result['coverage_gaps'].append('dependency-audit-unavailable')
    if result['findings']:
        result['status'] = 'blocked'
    elif result['tier'] == 'tier0' or (not relevant and 'explicit-audit' not in result['reason_codes']):
        result['status'] = 'skipped'
        result['reason_codes'].append('tier0' if result['tier'] == 'tier0' else 'no-security-relevant-change')
    elif result['full_review_required']:
        result['coverage_gaps'].append('independent-security-review-required')
    else:
        result['status'] = 'incomplete' if result['coverage_gaps'] else 'pass'
    result['elapsed_ms'] = round((time.monotonic() - started) * 1000, 2)
    result['llm_tokens'] = 0
    return result


def validate(root: Path, report: dict, *, waiver=None, **kwargs) -> dict:
    """Recompute evidence; never trust a reviewer-supplied pass or blocker boolean."""
    current = assess(root, **kwargs)
    if current['status'] == 'blocked' or not current['tree_digest']:
        return current
    errors = []
    if not isinstance(report, dict):
        errors.append('invalid-report')
        report = {}
    # Redact each string first, compare without printing any rejected data.
    if json.loads(safe_json(report)) != report:
        # Do not retain any reviewer-controlled strings from a contaminated report.
        current['status'] = 'incomplete'
        current['coverage_gaps'].append('sensitive-report-rejected')
        return current
    for key in ('schema', 'policy_version', 'base', 'head', 'tree_digest', 'tier'):
        if report.get(key) != current.get(key): errors.append('mismatched-' + key)
    reviewer = report.get('reviewer')
    if (not isinstance(reviewer, dict) or reviewer.get('independent') is not True or
        not isinstance(reviewer.get('id'), str) or not reviewer['id'].strip()):
        errors.append('independent-reviewer-required')
    checks = report.get('checks')
    if not isinstance(checks, list) or any(not isinstance(c, dict) for c in checks):
        errors.append('invalid-checks'); checks = []
    if any(not any(c.get('name') == area and c.get('status') == 'pass' for c in checks) for area in AREAS):
        errors.append('incomplete-checklist')
    if report.get('status') != 'pass' or report.get('coverage_gaps') != [] or any(c.get('status') != 'pass' for c in checks):
        errors.append('review-not-complete')
    findings = report.get('findings')
    if not isinstance(findings, list):
        errors.append('invalid-findings'); findings = []
    blocked = False
    for f in findings:
        if not isinstance(f, dict):
            errors.append('invalid-finding'); continue
        location = f.get('location')
        if (f.get('severity') not in ('critical', 'high', 'medium', 'low') or
            f.get('confidence') not in ('confirmed', 'probable', 'unverified') or
            not isinstance(location, dict) or type(location.get('line')) is not int or location['line'] < 1 or
            not isinstance(location.get('path'), str) or Path(location['path']).is_absolute() or
            '..' in Path(location['path']).parts or not location['path'] or
            not all(isinstance(f.get(k), str) and f[k].strip() for k in ('id', 'category', 'exploit_sketch', 'fix'))):
            errors.append('invalid-finding'); continue
        f = dict(f)
        f['blocker'] = f.get('confidence') in ('confirmed', 'probable') and f.get('severity') in ('critical', 'high')
        blocked |= f['blocker']
        current['findings'].append(f)
    errors += [g for g in current['coverage_gaps'] if g != 'independent-security-review-required']
    current['coverage_gaps'] = sorted(set(errors))
    current['status'] = 'blocked' if blocked else ('incomplete' if errors else 'pass')
    if waiver is not None and current['status'] != 'pass':
        # Explicit human-authored waiver, time-bounded and digest-bound. Never bypass secret blockers.
        try:
            now = dt.datetime.now(dt.timezone.utc)
            issued = dt.datetime.fromisoformat(waiver['issued_at'])
            expires = dt.datetime.fromisoformat(waiver['expires_at'])
            valid = (waiver['tree_digest'] == current['tree_digest'] and waiver['owner'].strip() and
                     waiver['reason'].strip() and issued <= now < expires and
                     dt.timedelta(0) < expires - issued <= dt.timedelta(days=7) and
                     json.loads(safe_json(waiver)) == waiver)
        except (KeyError, TypeError, ValueError, AttributeError):
            valid = False
        if valid:
            current['status'] = 'waived'
            current['waiver'] = waiver
        else:
            current['coverage_gaps'].append('invalid-or-expired-waiver')
    return current


def load_report(path: str) -> dict:
    try:
        with open(path, 'rb') as f:
            raw = f.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError
        return json.loads(raw)
    except (OSError, ValueError, RecursionError):
        raise Incomplete('unreadable-or-invalid-report') from None


def diagnostics(root: Path, home=None) -> tuple[bool, str]:
    home = Path(home or Path.home())
    try:
        settings = json.loads((home / '.claude/settings.json').read_text())
    except (OSError, ValueError):
        settings = {}
    plugins = settings.get('enabledPlugins', {}) if isinstance(settings, dict) else {}
    plugins = plugins if isinstance(plugins, dict) else {}
    enabled = [k for k, v in plugins.items() if v and 'security-guidance' in k]
    try:
        hook = _git(root, 'rev-parse', '--git-path', 'hooks/pre-commit').decode().strip()
        hook = Path(hook) if Path(hook).is_absolute() else root / hook
        guard = False
        if hook.is_file():
            with hook.open() as stream:
                guard = 'security-pre-commit' in stream.read(8192)
    except (Incomplete, OSError, UnicodeError):
        guard = False
    return guard and len(enabled) <= 1, ('repo commit guard=' + ('wired' if guard else 'opt-in/unwired') +
        '; reviewer=host configured (availability unverified); security-guidance owners=' + str(len(enabled)) +
        ('; designate one review owner' if enabled else '') + '; CI must enforce merge evidence')


def add_packet(root: Path, result: dict, **kwargs) -> None:
    """Opt-in context only for a full review; no context on tier0. Fail closed on races."""
    if not result.get('full_review_required') or result['status'] == 'blocked':
        return
    snap = snapshot(root, **kwargs)
    if snap['tree_digest'] != result['tree_digest']:
        result['status'] = 'incomplete'
        result['coverage_gaps'].append('tree-changed-during-packet')
        return
    context = sanitize(snap['diff'])
    from . import tokens
    if tokens.count(context) > 7500:
        result['status'] = 'incomplete'
        result['coverage_gaps'].append('review-context-budget-exceeded')
        return
    result['review_context'] = context
    result['review_budget'] = {'input_tokens': 8000, 'output_tokens': 1500, 'timeout_seconds': 90, 'max_usd': 0.10}
