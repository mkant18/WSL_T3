#!/usr/bin/env python3
"""Online skill_route acceptance against a temporary candidate index, never live config."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / 'skills/independent-code-review/SKILL.md'
PROMPTS = {
    'tier0': 'I finished a scratch local for-now Python feature. Independently review the implemented diff in a clean-context second session for bugs and unnecessary complexity before I finish.',
    'tier2': 'Ready to ship this production exposed API release: independently review the implemented diff in a fresh second session, challenge assumptions and find bugs before deployment.',
}


def main():
    gateway = Path.home() / '.agents/tools/skills_gateway.py'
    index_path = Path.home() / '.agents/skill-index.json'
    if not gateway.is_file() or not index_path.is_file():
        raise SystemExit('online router gate unavailable: skills gateway/index missing')
    index = json.loads(index_path.read_text())
    frontmatter = yaml.safe_load(SKILL.read_text().split('---', 2)[1])
    index['skills'] = [s for s in index['skills'] if s['name'] != frontmatter['name']]
    index['skills'].append({**frontmatter, 'path': str(SKILL), 'scope': 'user', 'explicit_only': False})
    index['count'] = len(index['skills'])
    with tempfile.TemporaryDirectory(prefix='independent-review-router-') as scratch:
        candidate = Path(scratch) / 'index.json'
        candidate.write_text(json.dumps(index))
        env = dict(os.environ, SKILLROUTE_CACHE_TTL='0', SKILLROUTE_FEEDBACK='0')
        env.pop('SKILLROUTE_OFFLINE', None)
        for tier, task in PROMPTS.items():
            request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
                'name': 'skill_route', 'arguments': {'task': task, 'top_k': 3, 'scope': 'independent-review-acceptance'}}}
            process = subprocess.run(['python3', str(gateway), '--index', str(candidate)],
                input=json.dumps(request) + '\n', capture_output=True, text=True, env=env, timeout=60, check=True)
            response = json.loads(process.stdout.strip().splitlines()[-1])['result']
            data = response.get('structuredContent') or json.loads(response['content'][0]['text'])
            if data.get('degraded') or data.get('status') == 'fail_open':
                raise SystemExit('online router gate unavailable: ' + json.dumps(data))
            assert not response.get('isError'), data
            assert data['needs_skill'] and frontmatter['name'] in [s['name'] for s in data['skills']], data
            print(f'{tier}: selected independent-code-review; degraded=false')


if __name__ == '__main__':
    main()
