"""Audit regression checks for local transport and diagnostic safety."""

from contextlib import closing
import errno
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from llm_fallback_proxy.config import ConfigError, validate_config
from llm_fallback_proxy.server import ThreadedHTTPServer, _build_upstream_opener
from tests.test_cli_features import run_cli


class TestAuditPolish(unittest.TestCase):
    def test_secondary_loopback_allows_http_and_bypasses_env_proxy(self):
        url = 'http://127.0.0.2:1/v1/chat/completions'
        raw = {'upstreams': {'local': {'url': url, 'model': 'local'}}, 'tiers': {'local': ['local']}}
        self.assertEqual(validate_config(raw)['upstreams']['local']['url'], url)
        with patch.dict('os.environ', {'http_proxy': 'http://proxy.example.invalid'}):
            self.assertFalse(any(type(handler).__name__ == 'ProxyHandler'
                                for handler in _build_upstream_opener(url).handlers))

    def test_config_error_does_not_echo_unknown_key(self):
        with self.assertRaises(ConfigError) as caught:
            validate_config({'fixture-sensitive-label': True})
        self.assertEqual(str(caught.exception), 'unknown field(s) in configuration')

    def test_doctor_json_isolates_unexpected_worker_exception(self):
        raw = {'upstreams': {'local': {'url': 'http://127.0.0.1:1', 'model': 'local'}},
               'tiers': {'local': ['local']}}
        with tempfile.TemporaryDirectory(dir='.') as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps(raw), encoding='utf-8')
            with patch('llm_fallback_proxy.doctor._timed_probe', side_effect=RuntimeError('not printed')):
                code, out, err = run_cli('--config', str(path), '--doctor', '--json')
        self.assertEqual((code, err), (1, ''))
        self.assertNotIn('not printed', out)
        self.assertEqual(json.loads(out)['upstreams']['local']['status'], 'network_error')

    def test_ipv6_loopback_serves_http(self):
        try:
            server = ThreadedHTTPServer(('::1',0), None)
        except OSError as exc:
            if exc.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT):
                self.skipTest('IPv6 loopback unavailable')
            raise
        with server, closing(http.client.HTTPConnection('::1', server.server_port, timeout=5)) as conn:
            server.timeout =5
            worker = threading.Thread(target=server.handle_request, daemon=True)
            worker.start()
            conn.request('GET', '/api/recent', headers={'Origin': f'http://[::1]:{server.server_port}'})
            with conn.getresponse() as response:
                self.assertEqual(response.status,200)
                self.assertEqual(json.load(response), {'requests': []})
            worker.join(timeout=5)
