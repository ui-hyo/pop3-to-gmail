"""Authorize the destination Gmail account using a Desktop OAuth client."""

import argparse
import base64
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import secrets
import stat
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

from .core import (BridgeError, DEFAULT_GMAIL_CREDENTIALS_FILE, GMAIL_API_ROOT, GOOGLE_TOKEN_URL, _GoogleDeadlineExceeded,
                   _gmail_wall_timeout, atomic_write, google_http_open, lock, valid_access_token)


AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
SCOPE = 'https://www.googleapis.com/auth/gmail.modify'
DEFAULT_OUTPUT = DEFAULT_GMAIL_CREDENTIALS_FILE
DEFAULT_CONFIG = '~/.config/email2gmail/config.toml'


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
    start_path = '/login/' + secrets.token_urlsafe(32)
    started = False
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    callback = {}

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, _format, *_args):
            # The callback URL contains the short-lived authorization code.
            pass

        def do_GET(self):
            nonlocal started
            path, _, query = self.path.partition('?')
            if not started and path == start_path:
                started = True
                self.send_response(302)
                self.send_header('Location', authorization_url)
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                return
            if not started or path != '/':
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
        print(f'Open {redirect_uri}{start_path} in your browser and authorize the destination Gmail account.',
              flush=True)
        deadline = time.monotonic()+300
        while 'code' not in callback:
            server.timeout = deadline-time.monotonic()
            if server.timeout <= 0:
                raise BridgeError('oauth_callback_timeout')
            server.handle_request()
    if not callback['code']:
        raise BridgeError('oauth_authorization_refused')
    return callback['code'], redirect_uri, verifier


def request_json(req, operation):
    try:
        with _gmail_wall_timeout(30), google_http_open(req, timeout=30) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise BridgeError(f'oauth_{operation}_http_{exc.code}') from None
    except (OSError, ValueError, http.client.HTTPException, _GoogleDeadlineExceeded):
        raise BridgeError(f'oauth_{operation}_failed') from None
    if not isinstance(result, dict) or 'error' in result:
        raise BridgeError(f'oauth_{operation}_failed')
    return result


def exchange_code(client_id, client_secret, code, redirect_uri, verifier):
    data = urllib.parse.urlencode({
        'client_id': client_id, 'client_secret': client_secret,
        'code': code, 'redirect_uri': redirect_uri, 'code_verifier': verifier,
        'grant_type': 'authorization_code',
    }).encode()
    req = urllib.request.Request(GOOGLE_TOKEN_URL, data, {'Content-Type': 'application/x-www-form-urlencoded'})
    result = request_json(req, 'exchange')
    access_token, refresh_token = result.get('access_token'), result.get('refresh_token')
    if not isinstance(refresh_token, str) or not refresh_token.strip():
        raise BridgeError('oauth_refresh_token_missing')
    if not valid_access_token(access_token):
        raise BridgeError('oauth_access_token_invalid')
    return access_token, refresh_token


def configured_account(path):
    try:
        config = (path or Path(DEFAULT_CONFIG)).expanduser()
        values = tomllib.loads(config.read_text(encoding='utf-8'))
    except FileNotFoundError:
        if path is None:
            return None
        raise BridgeError('oauth_config_unreadable') from None
    except (OSError, ValueError):
        raise BridgeError('oauth_config_unreadable') from None
    account = values.get('gmail_account')
    if account is not None and not valid_email(account):
        raise BridgeError('oauth_config_invalid_account')
    return account


def valid_email(address):
    return isinstance(address, str) and address.isprintable() and re.fullmatch(r'[^@\s]+@[^@\s]+', address) is not None


def verify_account(access_token, expected_account):
    req = urllib.request.Request(GMAIL_API_ROOT+'/gmail/v1/users/me/profile',
                                 headers={'Authorization': 'Bearer '+access_token})
    address = request_json(req, 'profile').get('emailAddress')
    if not valid_email(address):
        raise BridgeError('oauth_profile_invalid_account')
    if expected_account is not None and address.lower() != expected_account.lower():
        raise BridgeError('gmail_account_mismatch')


def credentials_version(path):
    def stamp(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    target = None
    if stat.S_ISLNK(info.st_mode):
        try:
            target = stamp(path.stat())
        except FileNotFoundError:
            pass
    return stamp(info), target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--client-secrets', required=True, type=Path, help='Downloaded Desktop OAuth client JSON')
    parser.add_argument('--output', type=Path, default=Path(DEFAULT_OUTPUT), help='Destination authorized_user JSON')
    parser.add_argument('--config', type=Path, help='Bridge config containing the expected Gmail account')
    parser.add_argument('--force', action='store_true', help='Replace an existing authorized_user file')
    parser.add_argument('--port', type=int, default=0, help='Local callback port (default: an available port)')
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error('--port must be between 0 and 65535')
    try:
        client_path = args.client_secrets.expanduser()
        output = args.output.expanduser()
        output = output.parent.resolve()/output.name
        if client_path.resolve() == output.resolve():
            raise BridgeError('oauth_output_is_client_file')
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = output.with_name('.'+output.name+'.lock')
        with lock(lock_path):
            initial_version = credentials_version(output)
            if initial_version is not None and not args.force:
                raise BridgeError('oauth_output_exists')
            expected_account = configured_account(args.config)
        client_id, client_secret = load_client(client_path)
        code, redirect_uri, verifier = receive_code(client_id, args.port)
        access_token, refresh_token = exchange_code(client_id, client_secret, code, redirect_uri, verifier)
        verify_account(access_token, expected_account)
        credentials = {'type': 'authorized_user', 'client_id': client_id,
                       'client_secret': client_secret, 'refresh_token': refresh_token}
        def check_before_publish():
            if configured_account(args.config) != expected_account:
                raise BridgeError('oauth_destination_changed')
            if credentials_version(output) != initial_version:
                code = 'oauth_output_changed' if args.force else 'oauth_output_exists'
                raise BridgeError(code)

        with lock(lock_path):
            try:
                atomic_write(output, (json.dumps(credentials, indent=2)+'\n').encode(),
                             replace=args.force, before_publish=check_before_publish)
            except FileExistsError:
                raise BridgeError('oauth_output_exists') from None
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
