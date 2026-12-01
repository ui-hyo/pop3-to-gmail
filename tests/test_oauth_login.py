import base64
import hashlib
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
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
                if len(self.requests) == 1:
                    location = handler.send_header.call_args_list[0].args[1]
                    self.authorization = urlsplit(location)
                    self.auth = parse_qs(self.authorization.query)

            def followup(self):
                if not self.requests:
                    return '/login'
                state = 'invalid' if len(self.requests) == 1 else self.auth['state'][0]
                return '/?'+urlencode({'code': 'fake-code', 'state': state})

        with patch.object(oauth_login, 'HTTPServer', side_effect=Server) as factory, redirect_stdout(StringIO()) as out:
            code, uri, verifier = oauth_login.receive_code('test-client-id', 0)
        self.assertEqual((code, uri), ('fake-code', 'http://127.0.0.1:12345'))
        self.assertGreaterEqual(len(verifier), 43)
        self.assertNotIn('test-client-id', out.getvalue())
        self.assertNotIn('fake-code', out.getvalue())
        self.assertEqual(factory.call_args.args[0], ('127.0.0.1', 0))
        server = servers[0]
        server.requests[1].send_error.assert_called_once_with(400, 'Invalid OAuth state')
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
            with patch('sys.argv', ['login', '--client-secrets', str(client), '--output', str(output)]), \
                 patch.object(oauth_login, 'receive_code',
                              return_value=('fake-code', 'http://127.0.0.1:12345', 'test-verifier')), \
                 patch.object(oauth_login, 'google_http_open',
                              return_value=BytesIO(b'{"refresh_token":"fake-refresh"}')) as request, \
                 redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                self.assertEqual(oauth_login.main(), 0)
            req = request.call_args.args[0]
            self.assertEqual((req.full_url, req.get_method()), ('https://oauth2.googleapis.com/token', 'POST'))
            self.assertEqual(parse_qs(req.data.decode()), {
                'grant_type': ['authorization_code'], 'client_id': ['test-id'], 'client_secret': ['placeholder'],
                'code': ['fake-code'], 'code_verifier': ['test-verifier'], 'redirect_uri': ['http://127.0.0.1:12345'],
            })
            self.assertEqual(json.loads(output.read_text()), {'type': 'authorized_user', 'client_id': 'test-id',
                             'client_secret': 'placeholder', 'refresh_token': 'fake-refresh'})
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
            self.assertNotIn('fake-refresh', out.getvalue()+err.getvalue())
