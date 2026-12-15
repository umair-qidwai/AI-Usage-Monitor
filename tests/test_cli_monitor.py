import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app

ROOT = Path(__file__).resolve().parents[1]


class StandaloneTest(unittest.TestCase):
    def test_lifespan_starts_without_browser_or_credentials(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'AI_USAGE_STATE_DIR': tmp, 'CODEX_HOME': str(Path(tmp) / 'codex'),
            'CODEX_CMD': str(Path(tmp) / 'missing-cli'),
        }):
            with TestClient(app.app, base_url='http://localhost') as client:
                self.assertIn('AI Usage Monitor', client.get('/').text)
                snapshot = client.get('/api/usage').json()
                self.assertEqual(set(snapshot), {'codex', 'claude'})
                self.assertIsNone(snapshot['codex']['five_hour_remaining'])
                health = client.get('/api/health').json()
                self.assertEqual(health['collector'], 'standalone-cli')
                self.assertIsInstance(health['codex'], str)
                self.assertIsInstance(health['claude'], str)
                self.assertIn('last_provider_update', health['providers']['codex'])
                with client.websocket_connect('ws://localhost/ws') as ws:
                    self.assertEqual(set(ws.receive_json()), set(snapshot))

    def test_claude_statusline_persists_only_quota_fields(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'AI_USAGE_STATE_DIR': tmp}):
            def update(payload):
                return subprocess.run([sys.executable, str(ROOT / 'usage_monitor.py'), '--claude-statusline'],
                                      input=json.dumps(payload), text=True, check=True, capture_output=True, timeout=5)
            check = update({'rate_limits': {'five_hour': {'used_percentage': 0, 'resets_at': 1900000000},
                                            'seven_day': {'used_percentage': 36}}, 'private_data': 'do-not-persist'})
            self.assertIn('5h: 100% left', check.stdout)
            path = Path(tmp) / 'claude.json'
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            saved = path.read_text()
            update({'rate_limits': {}})
            self.assertEqual(path.read_text(), saved)
            update({'rate_limits': {'five_hour': {'used_percentage': 10, 'resets_at': 1900000000}}})
            partial = json.loads(path.read_text())
            self.assertEqual(partial['weekly_remaining'], 64)
            self.assertEqual(partial['five_hour_remaining'], 90)
            self.assertEqual(partial['cached_windows'], ['weekly'])
            with patch.dict(os.environ, {'CODEX_CMD': str(Path(tmp) / 'missing-cli')}), TestClient(app.app, base_url='http://localhost') as client:
                claude = client.get('/api/usage').json()['claude']
                self.assertEqual((claude['five_hour_remaining'], claude['weekly_remaining']), (90, 64))
                self.assertNotIn('do-not-persist', json.dumps(claude))


class CollectorsTest(unittest.IsolatedAsyncioTestCase):
    async def test_codex_uses_only_read_only_rpc(self):
        from usage_monitor import fetch_codex

        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / 'cli.py'
            fake.write_text('''import json, sys
assert sys.argv[1:] == ['app-server']
plan = [('initialize', {}), ('initialized', None), ('account/read', {'account': {'type': 'chatgpt'}}),
        ('account/rateLimits/read', {'rateLimits': {'primary': {'usedPercent': 20, 'windowDurationMins': 10080},
         'secondary': {'usedPercent': 31, 'windowDurationMins': 300, 'resetsAt': 1900000000}}})]
for method, result in plan:
    request = json.loads(sys.stdin.readline())
    assert request['method'] == method
    if result is not None:
        print(json.dumps({'id': request['id'], 'result': result}), flush=True)
for line in sys.stdin:
    raise AssertionError('extra operation')
''')
            with patch.dict(os.environ, {'CODEX_CMD': f'{sys.executable} {fake}'}):
                data = await asyncio.wait_for(fetch_codex(), timeout=5)
            self.assertEqual((data['five_hour_remaining'], data['weekly_remaining']), (69, 80))
            self.assertIsNotNone(data['last_provider_update'])
