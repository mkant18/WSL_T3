"""Actual gateway protocol against a local Jev transport stub; no final route mocking."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from wsl_t3 import prompt_shim, security_review as sec

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def gateway(tmp_path):
    rows = []
    for name, description in [(sec.SKILL, yaml.safe_load((ROOT / 'skills' / sec.SKILL / 'SKILL.md').read_text().split('---')[1])['description']),
                              ('code-security', 'Secure coding and injection guidelines'), ('integration-tests', 'Integration testing before merge')]:
        path = tmp_path / name / 'SKILL.md'; path.parent.mkdir(); path.write_text('---\nname: '+name+'\n---\nReview body\n')
        rows.append({'name': name, 'path': str(path), 'description': description})
    index = tmp_path / 'index.json'; index.write_text(json.dumps({'skills': rows}))
    state = {'fail': False, 'requests': 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass

        def do_POST(self):
            state['requests'] += 1
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if state['fail']:
                self.send_error(503); return
            # Fixture transport supplies semantic judgments; lifecycle policy is separately corpus-tested.
            positive = 'tier0' not in body['state']['turn']
            def answer(key, q):
                criteria = q.get('criteria', {})
                def probability(text):
                    if str(text).startswith(sec.SKILL + ':'): return .95 if positive else .05
                    return .60
                if q.get('type') == 'choice':
                    probs = {k: probability(v) for k, v in criteria.items()}
                    return {'type': 'choice', 'choice': max(probs, key=probs.get), 'probabilities': probs}
                return {'type': 'noul', 'noul': .95 if key == 'needs_skill' else probability(criteria.get('true', ''))}
            data = json.dumps({'answers': {k: answer(k, q) for k, q in body['questions'].items()}}).encode()
            self.send_response(200); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    env = {k: v for k, v in os.environ.items() if not k.startswith(('SKILLROUTE_', 'JEV_'))}
    env.update(JEV_ENDPOINT=f'http://127.0.0.1:{server.server_port}/decisions', JEV_API_KEY='synthetic-test',
               SKILLROUTE_ADAPTIVE='0', SKILLROUTE_PROFILES=str(tmp_path / 'no-profiles'),
               SKILLROUTE_CACHE_PATH=str(tmp_path / 'cache.db'), SKILLROUTE_FEEDBACK_PATH=str(tmp_path / 'feedback'),
               JEV_BUDGET_PATH=str(tmp_path / 'budget.db'), PYTHONDONTWRITEBYTECODE='1')

    def route(task):
        req = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'skill_route', 'arguments': {'task': task, 'scope': 'security-test'}}}
        r = subprocess.run([sys.executable, str(ROOT / 'vendor/skillroute/skills_gateway.py'), '--index', str(index)],
                           input=json.dumps(req)+'\n', text=True, capture_output=True, env=env, timeout=20, check=True)
        result = json.loads(r.stdout)['result']
        return result.get('structuredContent') or json.loads(result['content'][0]['text'])
    yield route, state, index
    server.shutdown(); server.server_close(); thread.join()


def test_gateway_tier_selection_and_index_invalidation(gateway):
    route, state, index = gateway
    task = 'Ship and deploy production public API with new authentication endpoints and tenant permissions; independently inspect security before release.'
    r = route(task)
    assert not r['degraded'] and sec.SKILL in {s['name'] for s in r['skills']}
    n = state['requests']; route(task); assert state['requests'] == n
    d = json.loads(index.read_text()); d['skills'][0]['description'] += ' Policy revision.'; d['skills'][0]['content_hash'] = 'sha256:revision2'; index.write_text(json.dumps(d))
    route(task); assert state['requests'] > n
    r = route('tier0 scratch/local/for-now: rename a variable in an offline throwaway calculator; no deployment or network changes.')
    assert sec.SKILL not in {s['name'] for s in r['skills']}
    state['fail'] = True
    r = route('Deploy another production service and perform a security review before shipping.')
    assert r['degraded'] and not r['needs_skill'] and r['skills'] == []


def test_lifecycle_corpus_and_shim_budget():
    rules = prompt_shim.load_rules()
    from wsl_t3 import shim_review
    b = shim_review.budget(rules)
    assert not b['over'] and not b['over_cap_intents'] and not b['over_cap_pairs']
    for line in (ROOT / 'fixtures/security_review/cases.jsonl').read_text().splitlines():
        c = json.loads(line)
        result = sec.lifecycle(c['text'])
        assert result['full_review_required'] == c['full_review'], c
        hits = prompt_shim.match_deterministic(c['text'], rules)
        assert ('security_shipping' in hits) == c['full_review'], c


def test_jev_cannot_force_security_on_scratch(monkeypatch):
    monkeypatch.setattr(prompt_shim, 'classify_jev', lambda *a, **k: {'intents': ['security_shipping'], 'called': True})
    result = prompt_shim.evaluate('tier0 scratch local-only calculator rename', mode_override='augment')
    assert 'security_shipping' not in result['intents']
    assert 'security_evidence' not in result['active_practices']
