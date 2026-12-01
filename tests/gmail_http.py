"""In-memory Gmail at the urllib opener boundary, using only synthetic data."""

import base64
from io import BytesIO
import json
import urllib.error
import urllib.parse

from email2gmail.core import headers, message_id


def response(data):
    return BytesIO(json.dumps(data).encode())


class GmailHTTPBackend:
    def __init__(self, cfg):
        self.cfg = cfg
        path = cfg.state/'test-oauth.json'
        path.write_text(json.dumps({'client_id': 'test-id', 'client_secret': 'placeholder',
                                    'refresh_token': 'test-refresh'}))
        cfg.gmail_credentials_file = str(path)
        self.account = cfg.gmail_account
        self.labels = {'L1': cfg.gmail_label}
        self.mono = 0.0
        self.messages = {}  # gid -> [raw, set(labels)]
        self.durations = {}
        self.failures = {}
        self.requests = []
        self.refreshes = []
        self.uploads = []
        self.imports = 0
        self.lose_import_reply = False
        self.drop_import = False
        self.import_reply_status = None

    def clock(self):
        return self.mono

    def add(self, gid, raw, labels=('INBOX',)):
        self.messages[gid] = [raw, set(labels)]

    def open(self, request, timeout):
        url = urllib.parse.urlsplit(request.full_url)
        assert url.scheme == 'https'
        if url.netloc == 'oauth2.googleapis.com':
            assert (request.get_method(), url.path) == ('POST', '/token')
            assert request.get_header('Content-type') == 'application/x-www-form-urlencoded'
            self.refreshes.append(urllib.parse.parse_qs(request.data.decode()))
            return response({'access_token': 'test-access', 'expires_in': 3600})

        assert url.netloc == 'gmail.googleapis.com'
        assert request.get_header('Authorization') == 'Bearer test-access'
        path = url.path.split('/')
        upload = path[1] == 'upload'
        if upload:
            path.pop(1)
        assert path[:5] == ['', 'gmail', 'v1', 'users', urllib.parse.quote(self.cfg.gmail_account, safe='')]
        resource, *tail = path[5:]
        verb = request.get_method()
        if resource == 'profile':
            assert verb == 'GET' and not tail
            op = 'getProfile'
        elif resource == 'labels':
            assert not tail and verb in ('GET', 'POST')
            op = 'labels.list' if verb == 'GET' else 'labels.create'
        elif upload:
            assert resource == 'messages' and tail == ['import'] and verb == 'POST'
            op = 'messages.import'
        elif not tail:
            assert resource == 'messages' and verb == 'GET'
            op = 'messages.list'
        else:
            assert resource == 'messages'
            assert (verb == 'GET' and len(tail) == 1) or (verb == 'POST' and tail[1:] == ['modify'])
            op = 'messages.get' if verb == 'GET' else 'messages.modify'

        query = urllib.parse.parse_qs(url.query)
        self.requests.append((op, timeout, query))
        params = {key: values if key in ('labelIds', 'metadataHeaders') else values[0]
                  for key, values in query.items()}
        if op in ('messages.get', 'messages.modify'):
            params['id'] = urllib.parse.unquote(tail[0])
        if 'maxResults' in params:
            params['maxResults'] = int(params['maxResults'])

        spent = self.durations[op].pop(0) if self.durations.get(op) else 1
        assert 0 < timeout <= self.cfg.gmail_timeout
        if spent > timeout:
            self.mono += timeout
            raise TimeoutError()
        self.mono += spent
        if self.failures.get(op):
            self.http_error(request, self.failures[op].pop(0))
        if op == 'messages.import' and self.drop_import:
            self.drop_import = False
            raise TimeoutError()

        raw = None
        body = None
        if upload:
            content_type = request.get_header('Content-type')
            media_type, boundary = content_type.split('; boundary=')
            assert media_type == 'multipart/related'
            assert not isinstance(request.data, bytes)
            wire = b''.join(request.data)
            assert len(wire) == int(request.get_header('Content-length'))
            b = boundary.encode()
            opening = b'--'+b+b'\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n'
            closing = b'\r\n--'+b+b'--\r\n'
            assert wire.startswith(opening) and wire.endswith(closing)
            metadata, raw = wire[len(opening):-len(closing)].split(
                b'\r\n--'+b+b'\r\nContent-Type: message/rfc822\r\n\r\n', 1)
            body = json.loads(metadata)
            self.uploads.append((params, body, raw))
        elif verb == 'POST':
            assert request.get_header('Content-type') == 'application/json'
            body = json.loads(request.data)

        result = self.respond(op, params, body, raw)
        if op == 'messages.import' and self.lose_import_reply:
            self.lose_import_reply = False
            raise TimeoutError()
        if op == 'messages.import' and self.import_reply_status is not None:
            status = self.import_reply_status
            self.import_reply_status = None
            self.http_error(request, status)
        if 'error' in result:
            self.http_error(request, result['error'])
        return response(result)

    @staticmethod
    def http_error(request, status):
        raise urllib.error.HTTPError(request.full_url, status, 'fixture HTTP error', {}, BytesIO(b'sensitive body'))

    def respond(self, op, params, body, raw):
        if op == 'getProfile':
            return {'emailAddress': self.account}
        if op == 'labels.list':
            return {'labels': [{'id': gid, 'name': name} for gid, name in self.labels.items()]}
        if op == 'labels.create':
            assert body == {'name': self.cfg.gmail_label, 'labelListVisibility': 'labelShow',
                            'messageListVisibility': 'show'}
            self.labels['L1'] = body['name']
            return {'id': 'L1'}
        if op == 'messages.import':
            self.imports += 1
            gid = 'g%d' % (len(self.messages)+1)
            self.add(gid, raw, body['labelIds'])
            return {'id': gid}
        if op == 'messages.list':
            assert params['includeSpamTrash'] == 'true'
            ids = sorted(self.messages, reverse=True)
            if 'q' in params:
                ids = [g for g in ids if message_id(self.messages[g][0]) == params['q'].removeprefix('rfc822msgid:')]
            ids = [g for g in ids if all(label in self.messages[g][1] for label in params.get('labelIds', []))]
            out = {'resultSizeEstimate': len(ids)}
            if ids:
                out['messages'] = [{'id': gid} for gid in ids[:params['maxResults']]]
            if len(ids) > params['maxResults']:
                out['nextPageToken'] = 'next'
            return out
        gid = params['id']
        if gid not in self.messages:
            return {'error': 404}
        raw, labels = self.messages[gid]
        if op == 'messages.modify':
            labels.update(body['addLabelIds'])
            return {'id': gid}
        if params['format'] == 'raw':
            return {'id': gid, 'raw': base64.urlsafe_b64encode(raw).decode().rstrip('='), 'labelIds': sorted(labels)}
        if params['format'] == 'metadata':
            wanted = {name.lower() for name in params['metadataHeaders']}
            return {'id': gid, 'payload': {'headers': [
                {'name': k, 'value': str(v)} for k, v in headers(raw).items() if k.lower() in wanted
            ]}}
        assert params['format'] == 'minimal'
        return {'id': gid, 'labelIds': sorted(labels)}
