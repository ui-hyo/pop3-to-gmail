"""Authorize the destination Gmail account using a Desktop OAuth client."""

import argparse
import base64
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from .core import BridgeError, GOOGLE_TOKEN_URL, atomic_write, google_http_open


AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
SCOPE = 'https://www.googleapis.com/auth/gmail.modify'
DEFAULT_OUTPUT = '~/.config/email2gmail/gmail-oauth.json'


def load_client(path):
    try:
        installed = json.loads(path.read_text(encoding='utf-8'))['installed']
        client_id, client_secret = installed['client_id'], installed['client_secret']
        if not all(isinstance(value, str) and value.strip() for value in (client_id, client_secret)):
            raise ValueError()
    except (OSError, KeyError, TypeError, ValueError):
        raise BridgeError('invalid_desktop_client_file') from None
    return client_id, client_secret


def receive_code(client_id, port):
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    callback = {}

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, _format, *_args):
            # The callback URL contains the short-lived authorization code.
            pass

        def do_GET(self):
            path, _, query = self.path.partition('?')
            if path == '/login':
                self.send_response(302)
                self.send_header('Location', authorization_url)
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                return
            if path != '/':
                self.send_error(404)
                return
            params = urllib.parse.parse_qs(query)
            # Ignore unrelated callbacks without consuming this login attempt.
            states = params.get('state', [])
            if len(states) != 1 or not states[0].isascii() or not secrets.compare_digest(states[0], state):
                self.send_error(400, 'Invalid OAuth state')
                return
            if 'error' in params or len(params.get('code', [])) != 1:
                callback['code'] = None
                self.send_error(400, 'Authorization refused')
                return
            callback['code'] = params['code'][0]
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(b'Authorization received. Return to the terminal.')

    with HTTPServer(('127.0.0.1', port), Handler) as server:
        redirect_uri = f'http://127.0.0.1:{server.server_port}'
        authorization_url = AUTH_URL + '?' + urllib.parse.urlencode({
            'client_id': client_id, 'redirect_uri': redirect_uri, 'scope': SCOPE,
            'response_type': 'code', 'access_type': 'offline', 'prompt': 'select_account consent',
            'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256',
        })
        print(f'Open {redirect_uri}/login in your browser and authorize the destination Gmail account.', flush=True)
        deadline = time.monotonic()+300
        while 'code' not in callback:
            server.timeout = deadline-time.monotonic()
            if server.timeout <= 0:
                raise BridgeError('oauth_callback_timeout')
            server.handle_request()
    if not callback['code']:
        raise BridgeError('oauth_authorization_refused')
    return callback['code'], redirect_uri, verifier


def exchange_code(client_id, client_secret, code, redirect_uri, verifier):
    data = urllib.parse.urlencode({
        'client_id': client_id, 'client_secret': client_secret,
        'code': code, 'redirect_uri': redirect_uri, 'code_verifier': verifier,
        'grant_type': 'authorization_code',
    }).encode()
    req = urllib.request.Request(GOOGLE_TOKEN_URL, data, {'Content-Type': 'application/x-www-form-urlencoded'})
    try:
        with google_http_open(req, timeout=30) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise BridgeError(f'oauth_exchange_http_{exc.code}') from None
    except (OSError, ValueError, http.client.HTTPException):
        raise BridgeError('oauth_exchange_failed') from None
    token = result.get('refresh_token') if isinstance(result, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise BridgeError('oauth_refresh_token_missing')
    return token


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--client-secrets', required=True, type=Path, help='Downloaded Desktop OAuth client JSON')
    parser.add_argument('--output', type=Path, default=Path(DEFAULT_OUTPUT), help='Destination authorized_user JSON')
    parser.add_argument('--port', type=int, default=0, help='Local callback port (default: an available port)')
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error('--port must be between 0 and 65535')
    try:
        client_path = args.client_secrets.expanduser()
        output = args.output.expanduser()
        if client_path.resolve() == output.resolve():
            raise BridgeError('oauth_output_is_client_file')
        client_id, client_secret = load_client(client_path)
        code, redirect_uri, verifier = receive_code(client_id, args.port)
        refresh_token = exchange_code(client_id, client_secret, code, redirect_uri, verifier)
        credentials = {'type': 'authorized_user', 'client_id': client_id,
                       'client_secret': client_secret, 'refresh_token': refresh_token}
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write(output, (json.dumps(credentials, indent=2)+'\n').encode())
    except BridgeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, RuntimeError):
        print('oauth_login_failed', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('oauth_login_cancelled', file=sys.stderr)
        return 1
    print(f'Credentials saved to {output}.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
