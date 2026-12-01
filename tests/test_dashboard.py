"""Offline dashboard and sanitized request history over real local HTTP."""

import http.server
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from llm_fallback_proxy.config import ConfigStore
from llm_fallback_proxy.server import ThreadedHTTPServer
from tests.test_server_e2e import _MockUpstreamState, _make_mock_handler


CSP = ("default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
 "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'none'")


class TestDashboard(unittest.TestCase):
    @classmethod
    def start_server(cls, server):
        cls.addClassCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(server.shutdown)
        return f'http://localhost:{server.server_port}'

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(dir='.')
        cls.addClassCleanup(tmp.cleanup)
        cls.path = Path(tmp.name) / 'config.json'
        cls.mock = _MockUpstreamState()
        upstream = cls.start_server(http.server.ThreadingHTTPServer(('localhost', 0), _make_mock_handler(cls.mock)))
        cls.raw = {
            'default_tier': 'tier-local',
            'cooldown': {'failure_threshold': 1, 'cooldown_seconds': 120},
            'upstreams': {
                'first': {'url': upstream + '/first', 'model': 'fixture-first', 'text_only': True,
                          'expires_at': '2099-01-01T00:00:00Z', 'pause_until': '2000-01-01T00:00:00Z',
                          'headers': {'Authorization': 'Bearer fixture-header'}},
                'second': {'url': upstream + '/second', 'model': '<fixture markup>'},
                'offline': {'url': upstream + '/offline', 'model': 'fixture-offline', 'enabled': False},
            },
            'tiers': {'tier-local': ['first', 'offline', 'second']},
        }
        cls.path.write_text(json.dumps(cls.raw), encoding='utf-8')
        cls.proxy = ThreadedHTTPServer(('localhost', 0), ConfigStore(cls.path))
        cls.base = cls.start_server(cls.proxy)

    def setUp(self):
        self.path.write_text(json.dumps(self.raw), encoding='utf-8')
        with self.proxy._lock:
            self.proxy._recent.clear()
            self.proxy._policy = None
        self.mock.behaviors.clear()

    def request(self, path, **kwargs):
        req = urllib.request.Request(self.base + path, **kwargs)
        try:
            response = urllib.request.urlopen(req, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, response.headers, response.read()

    def complete(self, model='tier-local', stream=False):
        body = {'model': model, 'stream': stream, 'messages': [{'role': 'user', 'content': 'fixture prompt'}]}
        return self.request('/v1/chat/completions', data=json.dumps(body).encode(),
                            headers={'Content-Type': 'application/json', 'Authorization': 'Bearer fixture-client'})

    def recent(self):
        status, headers, body = self.request('/api/recent')
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Security-Policy'], CSP)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        return json.loads(body)['requests']

    def test_dashboard_and_root_serve_offline_html(self):
        status, headers, body = self.request('/ui')
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), 'text/html')
        self.assertEqual(headers['Content-Security-Policy'], CSP)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(self.request('/')[2], body)
        for marker in (b'Routing Tiers', b'Upstreams', b'Recent Requests', b'Auto-refresh',
                       b'textContent', b"element('code', u.model)", b'/api/recent', b'/health', b'5000'):
            self.assertIn(marker, body)
        for marker in (b'innerHTML', b'fixture-header', b'<script src=', b'<link ', b'<fixture markup>'):
            self.assertNotIn(marker, body)

    def test_dashboard_routes_reject_cross_origin(self):
        for path in ('/', '/ui', '/api/recent'):
            with self.subTest(path=path):
                status, headers, _ = self.request(path, headers={'Origin': 'https://outside.example.invalid'})
                self.assertEqual(status, 403)
                self.assertEqual(headers['Content-Security-Policy'], CSP)
        self.assertEqual(self.request('/ui', headers={'Origin': self.base})[0], 200)

    def test_origin_requires_explicit_matching_port(self):
        port = self.proxy.server_port
        self.assertEqual(self.request('/health', headers={'Origin': f'https://127.0.0.2:{port}'})[0],200)
        for origin in ('http://localhost:1', 'http://localhost', 'null', '', self.base + '/path'):
            with self.subTest(origin=origin):
                self.assertEqual(self.request('/health', headers={'Origin': origin})[0],403)
                status, _, _ = self.request('/v1/chat/completions', data=b'{}', headers={'Origin': origin})
                self.assertEqual(status,403)

    def test_loopback_bind_requires_valid_loopback_host_and_port(self):
        port = self.proxy.server_port
        hosts = ((f'127.0.0.2:{port}',200), (f'LOCALHOST:{port}',200),
                 (f'outside.example.invalid:{port}',403), ('localhost',403),
                 ('localhost:0',403), (f'[::1]extra:{port}',403), ('',403))
        for host, expected in hosts:
            with self.subTest(host=host):
                self.assertEqual(self.request('/ui', headers={'Host': host})[0], expected)

    def test_audit_tolerates_missing_fields_and_caps_recent_attempts(self):
        self.proxy.audit({}, {})
        self.proxy.audit({}, {'attempts': [{'status': 'ok'}] *23})
        missing, truncated = self.recent()
        self.assertEqual(missing['attempts'], [])
        self.assertIsNone(missing['winner'])
        self.assertEqual(truncated['attempts'], [{'status': 'ok'}] *20)
        self.assertEqual(truncated['attempts_truncated'],3)

    def test_health_has_configured_and_active_routes_and_safe_metadata(self):
        status, _, body = self.request('/health')
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data['tiers']['tier-local'], ['first', 'second'])
        self.assertEqual(data['configured_tiers']['tier-local'], ['first', 'offline', 'second'])
        first = data['upstreams']['first']
        self.assertEqual(first['model'], 'fixture-first')
        self.assertTrue(first['text_only'])
        self.assertEqual(first['expires_at'], '2099-01-01T00:00:00+00:00')
        self.assertEqual(first['pause_until'], '2000-01-01T00:00:00+00:00')
        for marker in ('fixture-header', 'authorization', 'fixture-client', 'http://'):
            self.assertNotIn(marker, body.decode().lower())

    def test_health_reload_error_does_not_echo_invalid_config_fields(self):
        cfg = dict(self.raw, **{'fixture-sensitive-field': True})
        self.path.write_text(json.dumps(cfg), encoding='utf-8')
        status, _, body = self.request('/health')
        self.assertEqual(status, 200)
        self.assertNotIn(b'fixture-sensitive-field', body)
        self.assertTrue(json.loads(body)['config_reload_error'])

    def test_empty_history_without_disk_audit(self):
        self.assertEqual(self.recent(), [])
        self.assertIsNone(self.proxy.audit_log)

    def test_failover_history_is_sanitized_even_with_untrusted_client_values(self):
        self.mock.set('/first', {'status': 429, 'json': {'error': 'fixture upstream error'}})
        self.mock.set('/second', {'json': {'choices': [{'message': {'content': 'fixture completion'}}]}})
        self.assertEqual(self.complete('fixture raw model')[0], 200)
        record, = self.recent()
        self.assertEqual(set(record), {'ts', 'requested', 'stream', 'winner', 'fallback_used', 'total_ms', 'attempts'})
        self.assertEqual(record['requested'], 'tier-local')
        self.assertEqual(record['winner'], 'second')
        self.assertTrue(record['fallback_used'])
        self.assertEqual([a['status'] for a in record['attempts']], ['http_429', 'skipped_disabled', 'ok'])
        for marker in ('fixture raw model', 'fixture prompt', 'fixture completion', 'fixture upstream error',
                       'fixture-header', 'fixture-client', 'authorization'):
            self.assertNotIn(marker, json.dumps(record).lower())
        health = json.loads(self.request('/health')[2])
        self.assertTrue(health['upstreams']['first']['cooling'])
        self.assertEqual(health['tiers']['tier-local'], ['second'])

    def test_exhausted_request_is_retained(self):
        self.mock.set('/first', {'status': 500})
        self.mock.set('/second', {'json': {}})
        self.assertEqual(self.complete()[0], 502)
        record, = self.recent()
        self.assertIsNone(record['winner'])
        self.assertFalse(record['fallback_used'])
        self.assertEqual(record['attempts'][-1]['status'], 'empty_completion')

    def test_streaming_request_is_retained(self):
        self.mock.set('/first', {'sse': ['data: {"choices":[{"delta":{"content":"fixture output"}}]}\n\n',
                                         'data: [DONE]\n\n']})
        self.assertEqual(self.complete(stream=True)[0], 200)
        record, = self.recent()
        self.assertTrue(record['stream'])
        self.assertEqual(record['winner'], 'first')
        self.assertIn('attempt_first_token_ms', record['attempts'][0])
        self.assertNotIn('fixture output', json.dumps(record))

    def test_history_is_bounded_and_allowlists_attempt_fields(self):
        config, _, _ = self.proxy.snapshot()
        for i in range(55):
            self.proxy.audit(config, {'requested': 'tier-local', 'stream': False, 'winner': 'first',
                                      'fallback_used': False, 'total_ms': i,
                                      'prompt': 'fixture prompt', 'attempts': [
                {'upstream': 'first', 'status': 'ok', 'ms': i, 'extra': 'fixture hidden'}]})
        records = self.recent()
        self.assertEqual([r['total_ms'] for r in records], list(range(5, 55)))
        self.assertEqual(records[-1]['attempts'], [{'upstream': 'first', 'status': 'ok', 'ms': 54}])
        self.assertNotIn('prompt', records[-1])

    def test_recent_available_if_audit_file_cannot_be_written(self):
        self.proxy.audit_log = str(self.path / 'not-a-directory.jsonl')
        try:
            self.assertEqual(self.complete()[0], 200)
            self.assertEqual(len(self.recent()), 1)
        finally:
            self.proxy.audit_log = None
