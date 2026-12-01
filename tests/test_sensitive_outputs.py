"""Scan all repository text for obvious credentials and private identifiers."""

import os
from pathlib import Path
import re
import unittest
from urllib.parse import urlsplit

from llm_fallback_proxy.config import is_loopback_host

ROOT = Path(__file__).resolve().parents[1]
DOC_PLACEHOLDER = re.compile(r'(?<![\w-])sk-(?:or-)?\.\.\.(?![\w.-])', re.IGNORECASE)
EMAIL = re.compile(r"(?i)[a-z0-9][a-z0-9.!#$%&'*+/=?^_{|}~-]*@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b")
WEB_AUTHORITY = re.compile(r'https?://([^/\s"\'`<>{}?#),]+)', re.IGNORECASE)
PUBLIC_HOSTS = {
    'github.com', 'img.shields.io', 'python.org', 'www.python.org',
    'keepachangelog.com', 'www.apple.com', 'semver.org', 'openrouter.ai',
    'api.openai.com', 'api.deepseek.com', 'example.com', 'example.invalid',
}


def _raise_walk_error(error):
    raise error


def repository_text():
    for directory, subdirs, files in os.walk(ROOT, onerror=_raise_walk_error):
        parent = Path(directory)
        subdirs[:] = sorted(name for name in subdirs
                    if name not in {'.git', '__pycache__'} and parent / name != ROOT / 'docs/assets')
        for name in sorted(files):
            path = parent / name
            if name == '.git' or path.is_symlink():
                continue
            data = path.read_bytes()
            if b'\0' in data:
                continue
            try:
                text = data.decode('utf-8')
            except UnicodeDecodeError:
                continue
            yield path.relative_to(ROOT), text


def allowed_host(host):
    return (host in PUBLIC_HOSTS or host.endswith(('.example.com', '.example.invalid'))
            or is_loopback_host(host))


class TestSensitiveOutputs(unittest.TestCase):
    def test_no_obvious_api_token_private_machine_path_or_email(self):
        patterns = (
            r'(?i)sk-[a-z0-9_-]{16,}',
            r'(?i)(?:ghp_|github_pat_|glpat-|xox[baprs]-)[a-z0-9_-]{16,}',
            r'(?i)["\']?authorization["\']?\s*[:=]\s*["\']bearer\s+[a-z0-9._~+/-]{16,}',
            r'(?i)["\']?(?:api[_-]?key|api[_-]?token|secret|password)["\']?\s*[:=]\s*["\'](?!\$\{[A-Z0-9_]+\})[^"\']{16,}["\']',
            r'(?i)-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----',
            r'(?<![A-Za-z])/(?:Users|home)/[^/\s"\']+',
        )
        for path, text in repository_text():
            if path.suffix == '.md':
                text = DOC_PLACEHOLDER.sub('', text)
            with self.subTest(path=str(path)):
                self.assertFalse(any(re.search(pattern, text) for pattern in patterns),
                                 f'potential sensitive value found in {path}')
                self.assertTrue(all(email == 'user@example.com' for email in EMAIL.findall(text)),
                                f'unapproved email found in {path}')

    def test_only_allowed_domains_are_used_in_repository_text(self):
        for path, text in repository_text():
            with self.subTest(path=str(path)):
                for authority in WEB_AUTHORITY.findall(text):
                    host = urlsplit('//' + authority).hostname or ''
                    self.assertTrue(allowed_host(host), f'unapproved URL host found in {path}')

    def test_url_and_email_patterns_inspect_backtick_examples(self):
        url = 'http' + '://unapproved.github.com'
        email = 'person@' + 'example.invalid'
        self.assertEqual(WEB_AUTHORITY.findall(f'```\n{url}\n```'), ['unapproved.github.com'])
        self.assertFalse(allowed_host('unapproved.github.com'))
        self.assertEqual(EMAIL.findall(f'`{email}`'), [email])
        quoted_json_pattern = (
            r'(?i)["\']?(?:api[_-]?key|api[_-]?token|secret|password)["\']?\s*[:=]\s*'
            r'["\'](?!\$\{[A-Z0-9_]+\})[^"\']{16,}["\']'
        )
        synthetic_leak = '{"api_key": "' + 'abcd' * 5 + '"}'
        self.assertIsNotNone(re.search(quoted_json_pattern, synthetic_leak))
        self.assertIsNone(re.search(quoted_json_pattern, '{"api_key": "${OPENROUTER_API_KEY}"}'))
