"""CLI diagnostics and config generation against local fixtures only."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import http.client
import http.server
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
from unittest.mock import patch

from llm_fallback_proxy.cli import main
from llm_fallback_proxy.config import load_config
from tests.test_server_e2e import _MockUpstreamState, _make_mock_handler


def run_cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(args))
    return code, out.getvalue(), err.getvalue()


class TestDoctor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = _MockUpstreamState()
        cls.server = http.server.ThreadingHTTPServer(('localhost', 0), _make_mock_handler(cls.mock))
        cls.addClassCleanup(cls.server.server_close)
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.server.shutdown)
        cls.base = f'http://localhost:{cls.server.server_port}'

    def setUp(self):
        self.mock.behaviors.clear()
        self.mock.requests.clear()
        tmp = tempfile.TemporaryDirectory(dir='.')
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'config.json'

    def setup_config(self, entries, tiers=None, **settings):
        upstreams = {name: {'url': f'{self.base}/{name}', 'model': f'model/{name}', **extra}
                     for name, extra in entries.items()}
        self.path.write_text(json.dumps({'upstreams': upstreams,
                                         'tiers': tiers or {'tier-test': list(entries)},
                                         **settings}), encoding='utf-8')

    def doctor(self, *args):
        return run_cli('--config', str(self.path), '--doctor', *args)

    def json_result(self, *args):
        code, out, err = self.doctor('--json', *args)
        self.assertEqual(err, '')
        return code, json.loads(out)

    def test_success_normalizes_payload_and_bypasses_loopback_proxy(self):
        self.setup_config({'good': {'api_key': '${DOCTOR_TEST_KEY}', 'min_max_tokens': 8,
                                    'headers': {'X-Test': 'fixture'}}})
        marker = 'fixture-' + os.urandom(8).hex()
        with patch.dict(os.environ, {'DOCTOR_TEST_KEY': marker, 'no_proxy': '',
                                     'http_proxy': 'http://proxy.example.invalid'}):
            code, out, err = self.doctor('--json')
        self.assertEqual((code, err), (0, ''))
        self.assertNotIn(marker, out)
        self.assertNotIn('authorization', out.lower())
        self.assertNotIn(self.base, out)
        result = json.loads(out)
        self.assertEqual(result['upstreams']['good']['status'], 'ok')
        self.assertGreaterEqual(result['upstreams']['good']['latency_ms'], 0)
        request, = self.mock.requests
        self.assertEqual(request['body'], {'model': 'model/good', 'max_tokens': 8, 'stream': False,
                                         'messages': [{'role': 'user', 'content': 'ping'}]})
        headers = {name.lower(): value for name, value in request['headers'].items()}
        self.assertEqual(headers['authorization'], 'Bearer ' + marker)
        self.assertEqual(headers['x-test'], 'fixture')

    def test_concurrent_probes(self):
        self.setup_config({'first': {}, 'second': {}})
        gate = threading.Barrier(2)

        def synchronized(_body, _headers):
            try:
                gate.wait(timeout=2)
            except threading.BrokenBarrierError:
                return {'status': 503}
            return {'json': {'choices': [{'message': {'content': 'ok'}}]}}

        self.mock.set('/first', synchronized)
        self.mock.set('/second', synchronized)
        code, data = self.json_result()
        self.assertEqual(code, 0)
        self.assertEqual([item['status'] for item in data['upstreams'].values()], ['ok', 'ok'])

    def test_each_tier_needs_a_healthy_member(self):
        self.setup_config({'good': {}, 'down': {}, 'unused': {}},
                          {'tier-up': ['down', 'good'], 'tier-down': ['down']})
        self.mock.set('/down', {'status': 429})
        code, data = self.json_result()
        self.assertEqual(code, 1)
        self.assertTrue(data['tiers']['tier-up']['healthy'])
        self.assertFalse(data['tiers']['tier-down']['healthy'])
        self.assertEqual(data['upstreams']['unused']['status'], 'ok')

    def test_static_skips_do_not_contact_upstreams(self):
        now = datetime.now(timezone.utc)
        self.setup_config({'disabled': {'enabled': False},
                           'missing_key': {'api_key': '${DOCTOR_TEST_MISSING}'},
                           'expired': {'expires_at': (now - timedelta(days=1)).isoformat()},
                           'paused': {'pause_until': (now + timedelta(days=1)).isoformat()}})
        with patch.dict(os.environ, {'DOCTOR_TEST_MISSING': ''}):
            code, data = self.json_result()
        self.assertEqual(code, 1)
        self.assertFalse(self.mock.requests)
        for reason, item in data['upstreams'].items():
            self.assertEqual(item['status'], 'skipped_' + reason)
            self.assertIsNone(item['latency_ms'])
        self.assertFalse(data['upstreams']['missing_key']['has_key'])
        self.assertTrue(data['upstreams']['expired']['expired'])
        self.assertTrue(data['upstreams']['paused']['paused'])
        self.assertFalse(data['upstreams']['disabled']['enabled'])

    def test_redirect_is_never_followed(self):
        self.setup_config({'redirected': {'api_key': '${DOCTOR_REDIRECT_KEY}'}})
        self.mock.set('/redirected', {'status': 307, 'headers': {'Location': self.base + '/sink'}})
        with patch.dict(os.environ, {'DOCTOR_REDIRECT_KEY': 'fixture'}):
            code, data = self.json_result()
        self.assertEqual(code, 1)
        self.assertEqual(data['upstreams']['redirected']['status'], 'http_307')
        self.assertEqual([request['path'] for request in self.mock.requests], ['/redirected'])

    def test_classifies_completion_bodies_and_caps_reads(self):
        self.setup_config(dict.fromkeys(('body', 'empty', 'malformed', 'large'), {}),
                          max_response_bytes=128)
        self.mock.set('/body', {'json': {'error': {'message': 'not printed'}}})
        self.mock.set('/empty', {'json': {'choices': [{'message': {'content': ''}}]}})
        self.mock.set('/malformed', {'raw': b'not JSON'})
        self.mock.set('/large', {'raw': b' ' * 129})
        code, data = self.json_result()
        self.assertEqual(code, 1)
        self.assertEqual([item['status'] for item in data['upstreams'].values()],
                         ['body_error', 'empty_completion', 'body_error', 'read_error'])
        self.assertNotIn('not printed', json.dumps(data))

    def test_network_error_and_timeout_forwarding(self):
        self.setup_config({'down': {}})
        marker = 'fixture network detail'
        with patch('llm_fallback_proxy.doctor._build_upstream_opener') as build:
            build.return_value.open.side_effect = urllib.error.URLError(marker)
            code, out, err = self.doctor('--json', '--doctor-timeout', '1.25')
        self.assertEqual((code, err), (1, ''))
        self.assertNotIn(marker, out)
        self.assertEqual(json.loads(out)['upstreams']['down']['status'], 'network_error')
        self.assertEqual(build.return_value.open.call_args.kwargs['timeout'], 1.25)

    def test_response_read_failure(self):
        self.setup_config({'broken': {}})
        with patch('llm_fallback_proxy.doctor._build_upstream_opener') as build:
            response = build.return_value.open.return_value
            response.read.side_effect = http.client.IncompleteRead(b'')
            code, data = self.json_result()
        self.assertEqual(code, 1)
        self.assertEqual(data['upstreams']['broken']['status'], 'read_error')

    def test_human_output(self):
        self.setup_config({'good': {}})
        code, out, err = self.doctor()
        self.assertEqual((code, err), (0, ''))
        for expected in ('Upstream', 'Status', 'Latency', 'good', 'ok', 'tier-test'):
            self.assertIn(expected, out)

    def test_invalid_config_does_not_echo_input(self):
        self.path.write_text('{"fixture-sensitive-label": true}', encoding='utf-8')
        code, out, err = self.doctor('--json')
        self.assertEqual(code, 1)
        self.assertNotIn('fixture-sensitive-label', out + err)
        self.assertEqual(json.loads(out)['status'], 'config_error')

    def test_invalid_timeout_rejected(self):
        for value in ('0', '-1', 'nan', 'inf'):
            with self.subTest(value=value), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                self.doctor('--doctor-timeout', value)
            self.assertEqual(cm.exception.code, 2)


class TestInit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir='.')
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.path = self.directory / 'config.json'

    def init(self, *args):
        return run_cli('init', '--output', str(self.path), *args)

    def test_noninteractive_minimal_uses_placeholders_and_no_input(self):
        marker = 'fixture-' + os.urandom(8).hex()
        with patch('builtins.input', side_effect=AssertionError('unexpected input')), patch.dict(
            os.environ, {'OPENROUTER_API_KEY': marker},
        ):
            code, out, err = self.init('--non-interactive')
        self.assertEqual((code, err), (0, ''))
        raw = self.path.read_text(encoding='utf-8')
        self.assertNotIn(marker, raw + out)
        self.assertIn('${OPENROUTER_API_KEY}', raw)
        config = load_config(self.path)
        self.assertEqual(config['host'], '127.0.0.1')
        self.assertEqual(tuple(config['tiers']), ('tier-free',))
        self.assertFalse(config['upstreams']['openai-fallback']['enabled'])

    def test_coding_preset_has_three_tiers(self):
        code, _, err = self.init('--non-interactive', '--preset', 'coding-agent')
        self.assertEqual((code, err), (0, ''))
        config = load_config(self.path)
        self.assertEqual(set(config['tiers']), {'tier-free', 'tier-balanced', 'tier-frontier'})
        for upstream in json.loads(self.path.read_text(encoding='utf-8'))['upstreams'].values():
            self.assertRegex(upstream['api_key'], r'^\$\{[A-Z_]+\}$')

    def test_interactive_custom_values(self):
        chosen = self.directory / 'custom.json'
        with patch('builtins.input', side_effect=['localhost', '18900', 'coding-agent', 'yes', str(chosen)]) as prompt:
            code, _, err = self.init()
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(prompt.call_count, 5)
        config = load_config(chosen)
        self.assertEqual((config['host'], config['port']), ('localhost', 18900))
        self.assertIsNotNone(config['audit_log'])
        self.assertFalse(self.path.exists())

    def test_interactive_defaults_follow_cli(self):
        with patch('builtins.input', return_value=''):
            code, _, err = self.init('--preset', 'coding-agent')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('tier-frontier', load_config(self.path)['tiers'])

    def test_existing_file_requires_force(self):
        self.path.write_text('keep me', encoding='utf-8')
        self.assertEqual(self.init('--non-interactive')[0], 1)
        self.assertEqual(self.path.read_text(encoding='utf-8'), 'keep me')
        self.assertEqual(self.init('--non-interactive', '--force')[0], 0)
        self.assertEqual(load_config(self.path)['default_tier'], 'tier-free')

    def test_invalid_port_leaves_existing_file_intact(self):
        self.path.write_text('keep me', encoding='utf-8')
        with patch('builtins.input', side_effect=['', '99999', '', '', '']):
            self.assertEqual(self.init('--force')[0], 1)
        self.assertEqual(self.path.read_text(encoding='utf-8'), 'keep me')
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    def test_host_delimiters_are_rejected(self):
        for host in ('localhost/path', 'https://host.example.invalid', 'user@localhost', 'localhost\\\\suffix', '[::1]:80'):
            with self.subTest(host=host), patch('builtins.input', side_effect=[host, '', '', '', '']):
                code, out, err = self.init()
            self.assertEqual(code, 1)
            self.assertNotIn(host, out + err)
            self.assertFalse(self.path.exists())

    def test_eof_never_writes_file(self):
        with patch('builtins.input', side_effect=EOFError):
            self.assertEqual(self.init()[0], 1)
        self.assertFalse(self.path.exists())

    def test_invalid_generated_file_does_not_replace_destination(self):
        self.path.write_text('keep me', encoding='utf-8')
        marker = 'fixture-' + os.urandom(8).hex()
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': marker + '\nend'}):
            code, out, err = self.init('--non-interactive', '--force')
        self.assertEqual(code, 1)
        self.assertNotIn(marker, out + err)
        self.assertEqual(self.path.read_text(encoding='utf-8'), 'keep me')
        self.assertEqual(list(self.directory.iterdir()), [self.path])
