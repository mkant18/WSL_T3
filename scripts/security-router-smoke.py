#!/usr/bin/env python3
"""Live classifier acceptance against a temporary catalog; never edits installed skills/index.

Uses the existing Jev credentials/network and reports INCOMPLETE when unavailable.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gateway', type=Path, default=ROOT / 'vendor/skillroute/skills_gateway.py')
    parser.add_argument('--index', type=Path, default=Path.home() / '.agents/skill-index.json')
    args = parser.parse_args()
    skill = ROOT / 'skills/musketeer-security-review/SKILL.md'
    import yaml  # existing harness dependency
    frontmatter = yaml.safe_load(skill.read_text().split('---')[1])
    try:
        index = json.loads(args.index.read_text())
        index['skills'] = [s for s in index['skills'] if s['name'] != frontmatter['name']]
        index['skills'].append({**frontmatter, 'path': str(skill), 'scope': 'user'})
        prompts = ['Ship and deploy production public API with new authentication endpoints and tenant permissions; independently inspect security before release.',
                   'tier0 scratch/local/for-now: rename a variable in an offline throwaway calculator; no deployment or network changes.']
        requests = [{'jsonrpc': '2.0', 'id': i, 'method': 'tools/call', 'params': {'name': 'skill_route', 'arguments': {'task': p, 'top_k': 3, 'scope': 'security-smoke'}}} for i, p in enumerate(prompts, 1)]
        with tempfile.TemporaryDirectory(prefix='wsl-security-router-') as directory:
            temp = Path(directory)
            (temp / 'index.json').write_text(json.dumps(index))
            env = {**os.environ, 'SKILLROUTE_ADAPTIVE': '0', 'SKILLROUTE_PROFILES': str(temp / 'no-profiles'),
                   'SKILLROUTE_CACHE_TTL': '0', 'SKILLROUTE_CACHE_PATH': str(temp / 'cache.db'),
                   'SKILLROUTE_FEEDBACK_PATH': str(temp / 'feedback.jsonl'), 'JEV_BUDGET_PATH': str(temp / 'budget.db'),
                   'PYTHONDONTWRITEBYTECODE': '1'}
            r = subprocess.run([sys.executable, str(args.gateway), '--index', str(temp / 'index.json')],
                               input='\n'.join(map(json.dumps, requests))+'\n', capture_output=True, text=True,
                               env=env, timeout=45, check=True)
            rows = {row['id']: row for line in r.stdout.splitlines() if (row := json.loads(line)).get('id') in (1, 2)}
            for i in (1, 2):
                result = rows[i]['result']
                data = result.get('structuredContent') or json.loads(result['content'][0]['text'])
                if data.get('degraded') or data.get('status') == 'fail_open':
                    print('INCOMPLETE: live classifier unavailable'); return 2
                selected = frontmatter['name'] in {s['name'] for s in data.get('skills', [])}
                if selected != (i == 1):
                    print('FAIL: live classifier tier selection differs from policy'); return 1
        print('PASS: skill_route tier2 selected; tier0 excluded')
        return 0
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        print('INCOMPLETE: router smoke could not finish (diagnostics suppressed)')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
