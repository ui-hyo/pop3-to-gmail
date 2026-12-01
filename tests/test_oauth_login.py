import base64
import hashlib
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from email2gmail import oauth_login


class LoginTests(unittest.TestCase):
    def test_loopback_checks_state_and_requests_gmail_only_with_pkce(self):
        servers = []

        class Server:
            server_port = 12345

            def __init__(self, address, handler_class):
                self.address = address
                self.handler_class = handler_class
                self.requests = []
                servers.append(self)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def handle_request(self):
                handler = object.__new__(self.handler_class)
                handler.send_response = Mock()
                handler.send_header = Mock()
                handler.send_error = Mock()
                handler.end_headers = Mock()
                handler.wfile = BytesIO()
                handler.path = self.followup()
                handler.do_GET()
                self.requests.append(handler)
                if len(self.requests) == 2:
                    location = handler.send_header.call_args_list[0].args[1]
                    self.authorization = urlsplit(location)
                    self.auth = parse_qs(self.authorization.query)

            def followup(self):
                number = len(self.requests)
                if number == 0:
                    return '/login'
                if number in (1, 2):
                    return urlsplit(out.getvalue().split()[1]).path
                if number > 4:
                    raise AssertionError('loopback session did not complete')
                state = 'invalid' if number == 3 else self.auth['state'][0]
                return '/?'+urlencode({'code': 'fake-code', 'state': state})

        with patch.object(oauth_login, 'HTTPServer', side_effect=Server) as factory, redirect_stdout(StringIO()) as out:
            code, uri, verifier = oauth_login.receive_code('test-client-id', 0)
        self.assertEqual((code, uri), ('fake-code', 'http://127.0.0.1:12345'))
        self.assertGreaterEqual(len(verifier), 43)
        self.assertNotIn('test-client-id', out.getvalue())
        self.assertNotIn('fake-code', out.getvalue())
        self.assertEqual(factory.call_args.args[0], ('127.0.0.1', 0))
        server = servers[0]
        server.requests[0].send_error.assert_called_once_with(404)
        server.requests[1].send_response.assert_called_once_with(302)
        self.assertRegex(server.requests[1].path, r'^/login/[A-Za-z0-9_-]{32,}$')
        server.requests[2].send_error.assert_called_once_with(404)
        server.requests[3].send_error.assert_called_once_with(400, 'Invalid OAuth state')
        self.assertEqual(server.authorization.netloc, 'accounts.google.com')
        self.assertEqual(server.auth['scope'], ['https://www.googleapis.com/auth/gmail.modify'])
        self.assertEqual(server.auth['access_type'], ['offline'])
        self.assertEqual(server.auth['code_challenge_method'], ['S256'])
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        self.assertEqual(server.auth['code_challenge'], [challenge])

    def test_main_exchanges_code_and_writes_private_authorized_user_file(self):
        with tempfile.TemporaryDirectory() as root:
            client = Path(root)/'downloaded.json'
            output = Path(root)/'private'/'creds.json'
            client.write_text(json.dumps({'installed': {'client_id': 'test-id', 'client_secret': 'placeholder'}}))
            config = Path(root)/'config.toml'
            config.write_text('gmail_account = "target@example.invalid"')
            with patch('sys.argv', ['login', '--client-secrets', str(client), '--output', str(output),
                                    '--config', str(config)]), \
                 patch.object(oauth_login, 'receive_code',
                              return_value=('fake-code', 'http://127.0.0.1:12345', 'test-verifier')), \
                 patch.object(oauth_login, 'google_http_open',
                              side_effect=[BytesIO(b'{"access_token":"fake-access","refresh_token":"fake-refresh"}'),
                                           BytesIO(b'{"emailAddress":"Target@example.invalid"}')]) as request, \
                 redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                self.assertEqual(oauth_login.main(), 0)
            self.assertEqual(request.call_count, 2)
            req, profile = (call.args[0] for call in request.call_args_list)
            self.assertEqual((profile.full_url, profile.get_method()),
                             ('https://gmail.googleapis.com/gmail/v1/users/me/profile', 'GET'))
            self.assertEqual(profile.get_header('Authorization'), 'Bearer fake-access')
            self.assertEqual((req.full_url, req.get_method()), ('https://oauth2.googleapis.com/token', 'POST'))
            self.assertEqual(parse_qs(req.data.decode()), {
                'grant_type': ['authorization_code'], 'client_id': ['test-id'], 'client_secret': ['placeholder'],
                'code': ['fake-code'], 'code_verifier': ['test-verifier'], 'redirect_uri': ['http://127.0.0.1:12345'],
            })
            self.assertEqual(json.loads(output.read_text()), {'type': 'authorized_user', 'client_id': 'test-id',
                             'client_secret': 'placeholder', 'refresh_token': 'fake-refresh'})
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
            self.assertNotIn('fake-refresh', out.getvalue()+err.getvalue())

    def test_existing_credentials_require_force_before_opening_login(self):
        with tempfile.TemporaryDirectory() as root:
            out = Path(root)/'creds.json'
            out.write_text('prior credentials')
            with patch('sys.argv', ['login', '--client-secrets', str(Path(root)/'client.json'), '--output', str(out)]), \
                 patch.object(oauth_login, 'receive_code') as receive, redirect_stderr(StringIO()) as err:
                self.assertEqual(oauth_login.main(), 1)
            self.assertEqual(err.getvalue().strip(), 'oauth_output_exists')
            receive.assert_not_called()
            self.assertEqual(out.read_text(), 'prior credentials')

    def test_force_does_not_replace_credentials_when_profile_mismatches(self):
        with tempfile.TemporaryDirectory() as root:
            output = Path(root)/'creds.json'
            output.write_text('prior credentials')
            config = Path(root)/'config.toml'
            config.write_text('gmail_account = "expected@example.invalid"')
            with patch('sys.argv', ['login', '--client-secrets', str(Path(root)/'client.json'),
                                    '--output', str(output), '--config', str(config), '--force']), \
                 patch.object(oauth_login, 'load_client', return_value=('client', 'placeholder')), \
                 patch.object(oauth_login, 'receive_code', return_value=('code', 'uri', 'verifier')), \
                 patch.object(oauth_login, 'google_http_open', side_effect=[
                     BytesIO(b'{"access_token":"fake-access","refresh_token":"fake-refresh"}'),
                     BytesIO(b'{"emailAddress":"different@example.invalid"}'),
                 ]), redirect_stderr(StringIO()) as err:
                self.assertEqual(oauth_login.main(), 1)
            self.assertEqual(err.getvalue().strip(), 'gmail_account_mismatch')
            self.assertEqual(output.read_text(), 'prior credentials')

    def test_file_created_during_login_is_preserved_without_force(self):
        with tempfile.TemporaryDirectory() as root:
            output = Path(root)/'creds.json'
            def open_request(req, timeout):
                if req.get_method() == 'POST':
                    output.write_text('concurrent credentials')
                    return BytesIO(b'{"access_token":"fake-access","refresh_token":"fake-refresh"}')
                return BytesIO(b'{"emailAddress":"target@example.invalid"}')

            with patch('sys.argv', ['login', '--client-secrets', str(Path(root)/'client.json'),
                                    '--output', str(output)]), patch.dict(os.environ, {'HOME': root}), \
                 patch.object(oauth_login, 'load_client', return_value=('client', 'placeholder')), \
                 patch.object(oauth_login, 'receive_code', return_value=('code', 'uri', 'verifier')), \
                 patch.object(oauth_login, 'google_http_open', side_effect=open_request), \
                 redirect_stderr(StringIO()) as err:
                self.assertEqual(oauth_login.main(), 1)
            self.assertEqual(err.getvalue().strip(), 'oauth_output_exists')
            self.assertEqual(output.read_text(), 'concurrent credentials')

    def test_wrong_profile_from_default_config_leaves_no_credentials(self):
        with tempfile.TemporaryDirectory() as root:
            output = Path(root)/'creds.json'
            config = Path(root)/'.config/email2gmail/config.toml'
            config.parent.mkdir(parents=True)
            config.write_text('gmail_account = "expected@example.invalid"')
            with patch('sys.argv', ['login', '--client-secrets', str(Path(root)/'client.json'),
                                    '--output', str(output)]), patch.dict(os.environ, {'HOME': root}), \
                 patch.object(oauth_login, 'load_client', return_value=('client', 'placeholder')), \
                 patch.object(oauth_login, 'receive_code', return_value=('code', 'uri', 'verifier')), \
                 patch.object(oauth_login, 'google_http_open', side_effect=[
                     BytesIO(b'{"access_token":"fake-access","refresh_token":"fake-refresh"}'),
                     BytesIO(b'{"emailAddress":"different@example.invalid"}'),
                 ]), redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()):
                self.assertEqual(oauth_login.main(), 1)
            self.assertEqual(err.getvalue().strip(), 'gmail_account_mismatch')
            self.assertFalse(output.exists())

    def test_force_preserves_credentials_replaced_during_login(self):
        self._force_conflict(config_changed=False)

    def test_force_rechecks_destination_account_before_publishing(self):
        self._force_conflict(config_changed=True)

    def _force_conflict(self, *, config_changed):
        with tempfile.TemporaryDirectory() as root:
            output = Path(root)/'creds.json'
            output.write_text('prior credentials')
            config = Path(root)/'config.toml'
            config.write_text('gmail_account = "target@example.invalid"')

            def open_request(req, timeout):
                if req.get_method() == 'POST':
                    return BytesIO(b'{"access_token":"fake-access","refresh_token":"fake-refresh"}')
                if config_changed:
                    config.write_text('gmail_account = "new-target@example.invalid"')
                else:
                    replacement = output.with_suffix('.other')
                    replacement.write_text('concurrently published credentials')
                    replacement.replace(output)
                return BytesIO(b'{"emailAddress":"target@example.invalid"}')

            with patch('sys.argv', ['login', '--client-secrets', str(Path(root)/'client.json'),
                                    '--output', str(output), '--config', str(config), '--force']), \
                 patch.object(oauth_login, 'load_client', return_value=('client', 'placeholder')), \
                 patch.object(oauth_login, 'receive_code', return_value=('code', 'uri', 'verifier')), \
                 patch.object(oauth_login, 'google_http_open', side_effect=open_request), \
                 redirect_stdout(StringIO()), redirect_stderr(StringIO()) as err:
                self.assertEqual(oauth_login.main(), 1)
            self.assertEqual(output.read_text(), 'prior credentials' if config_changed else 'concurrently published credentials')
            self.assertEqual(err.getvalue().strip(), 'oauth_destination_changed' if config_changed else 'oauth_output_changed')
