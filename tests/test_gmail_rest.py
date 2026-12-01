"""Gmail REST wire format, retry safety, and cleanup through fake HTTP."""

from contextlib import redirect_stdout
from io import BytesIO, StringIO
import http.client
import json
import socket
import time
import unittest
from unittest.mock import Mock, patch
import urllib.error
import warnings

from email2gmail import cli, core, oauth_login
from email2gmail.cleanup import cleanup
from email2gmail.core import BridgeError, Config, Gmail, GmailError, fingerprint, prepare, recover, sync
from gmail_http import GmailHTTPBackend, response
import test_bridge
from test_bridge import Source, mail
from test_cleanup import CleanupSource


class GmailRESTTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def backend(self):
        backend = GmailHTTPBackend(self.cfg)
        self.enterContext(patch('email2gmail.core.google_http_open', backend.open))
        self.enterContext(patch('email2gmail.core.time.monotonic', backend.clock))
        return backend

    def test_config_accepts_old_binary_key_and_uses_configurable_credentials(self):
        path = self.cfg.state/'config.toml'
        values = {'gmail_account': self.cfg.gmail_account, 'pop_account': self.cfg.pop_account,
                  'pop_host': self.cfg.pop_host, 'telegram_chat_id': self.cfg.telegram_chat_id,
                  'gws_bin': '/missing/retired-tool'}
        path.write_text(''.join(f'{key} = {json.dumps(val)}\n' for key, val in values.items()))
        with warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter('default')
            cfg = Config.load(path)
            Config.load(path)
        self.assertEqual(len(emitted), 1)
        self.assertIn('gws_bin is deprecated and ignored', str(emitted[0].message))
        self.assertEqual(cfg.gmail_credentials_file, '~/.config/email2gmail/gmail-oauth.json')
        self.assertEqual(cfg.gmail_credentials_file, oauth_login.DEFAULT_OUTPUT)
        path.write_text(path.read_text().replace('gws_bin = "/missing/retired-tool"',
                                                  'gmail_credentials_file = "~/custom/oauth.json"'))
        self.assertEqual(Config.load(path).gmail_credentials_file, '~/custom/oauth.json')

    def test_import_streams_exact_mime_with_metadata_and_all_options(self):
        backend = self.backend()
        gmail = Gmail(self.cfg)
        path = self.cfg.state/'payload.eml'
        raw = b'Content-Type: application/octet-stream\r\n\r\n' + bytes(range(256))*1024 + b'\r\n'
        path.write_bytes(raw)
        for dated, date_source in [(True, 'dateHeader'), (False, 'receivedTime')]:
            gmail.import_mail(path, 'CompanyLabel', dated)
            self.assertEqual(backend.uploads[-1], (
                {'uploadType': 'multipart', 'internalDateSource': date_source, 'neverMarkSpam': 'false',
                 'processForCalendar': 'false', 'deleted': 'false'},
                {'labelIds': ['INBOX', 'UNREAD', 'CompanyLabel']},
                raw,
            ))
        self.assertEqual(len(backend.refreshes), 1)
        self.assertEqual(backend.refreshes[0],
                         {'grant_type': ['refresh_token'], 'client_id': ['test-id'],
                          'client_secret': ['placeholder'], 'refresh_token': ['test-refresh']})

    def test_refresh_during_cycle_uses_same_credentials_as_verified_profile(self):
        backend = self.backend()
        gmail = Gmail(self.cfg)
        gmail.verify_account()
        (self.cfg.state/'test-oauth.json').write_text('{}')
        backend.mono = 40
        gmail._refresh_at = backend.mono
        self.assertEqual(gmail.label(), 'L1')
        self.assertEqual(len(backend.refreshes), 2)
        self.assertEqual(backend.refreshes[0], backend.refreshes[1])

    def test_profile_mismatch_prevents_mailbox_mutations(self):
        backend = self.backend()
        backend.account = 'different@example.invalid'
        with self.assertRaisesRegex(BridgeError, '^gmail_account_mismatch$'):
            sync(self.cfg, self.state, Gmail(self.cfg), Source({'uid': mail()}), self.now)
        self.assertEqual([op for op, _, _ in backend.requests], ['getProfile'])
        self.assertEqual(backend.imports, 0)

    def test_label_creation_and_valid_message_id(self):
        backend = self.backend()
        backend.labels.clear()
        gmail = Gmail(self.cfg)
        self.assertEqual(gmail.label(), 'L1')
        raw = mail()
        backend.add('17cafeca37D', raw)
        gmail.add_label('17cafeca37D', 'L1')
        self.assertEqual(gmail.current_labels('17cafeca37D'), ['INBOX', 'L1'])
        self.assertEqual(gmail.raw('17cafeca37D'), raw)

    def test_search_by_marker_uses_label_and_metadata_headers(self):
        backend = self.backend()
        raw, mid, marker = prepare(mail(mid='invalid'), self.cfg.identity, 'uid')
        self.assertIsNone(mid)
        backend.add('copy', raw, ['L1', 'SPAM'])
        row = {'mid': mid, 'attempts': 1, 'marker': marker, 'fingerprint': fingerprint(raw)}
        self.assertEqual(Gmail(self.cfg).find_match(row, 'L1', with_kind=True), ('copy', True))
        self.assertEqual(backend.requests[0][2], {
            'labelIds': ['L1'], 'includeSpamTrash': ['true'], 'maxResults': ['25'],
        })
        self.assertEqual(backend.requests[1][2], {
            'format': ['metadata'], 'metadataHeaders': ['X-Email2Gmail-Key'],
        })

    def test_transport_enforces_wall_clock_timeout(self):
        self.cfg.gmail_timeout = 0.05
        backend = GmailHTTPBackend(self.cfg)

        def open_request(req, timeout):
            if '/profile' in req.full_url:
                time.sleep(0.2)  # The fake ignores the socket inactivity timeout.
                return response({'emailAddress': self.cfg.gmail_account})
            return backend.open(req, timeout=timeout)

        with patch('email2gmail.core.google_http_open', open_request):
            with self.assertRaisesRegex(GmailError, '^gmail_timeout$'):
                Gmail(self.cfg).verify_account()

    def test_read_retries_429_and_5xx_with_backoff_but_create_does_not(self):
        backend = self.backend()
        backend.failures['getProfile'] = [429, 503]
        with patch('email2gmail.core.time.sleep') as sleep:
            Gmail(self.cfg).verify_account()
        self.assertEqual([args.args for args in sleep.call_args_list], [(1,), (2,)])
        self.assertEqual([op for op, _, _ in backend.requests], ['getProfile']*3)
        backend.labels.clear()
        backend.failures['labels.create'] = [503]
        with self.assertRaisesRegex(GmailError, '^gmail_http_503$'):
            Gmail(self.cfg).label()
        self.assertEqual([op for op, _, _ in backend.requests].count('labels.create'), 1)

    def test_backoff_cannot_consume_the_last_of_the_cycle_budget(self):
        backend = self.backend()
        backend.failures['getProfile'] = [429]
        gmail = Gmail(self.cfg)
        gmail.deadline = 1.5
        with patch('email2gmail.core.time.sleep') as sleep:
            with self.assertRaisesRegex(GmailError, '^gmail_http_429$'):
                gmail.verify_account()
        sleep.assert_not_called()
        self.assertEqual([op for op, _, _ in backend.requests], ['getProfile'])

    def test_5xx_after_import_leaves_spool_and_recovers_without_second_post(self):
        backend = self.backend()
        backend.import_reply_status = 503
        sync(self.cfg, self.state, Gmail(self.cfg), Source({'uid': mail()}), self.now)
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['attempts'], row['error']), ('importing', 1, 'gmail_http_503'))
        self.assertTrue(self.state.spool('uid').exists())
        recover(self.cfg, self.state, Gmail(self.cfg), self.now+121)
        self.assertEqual(self.state.row('uid')['status'], 'imported')
        self.assertFalse(self.state.spool('uid').exists())
        self.assertEqual([op for op, _, _ in backend.requests].count('messages.import'), 1)

    def test_429_rejection_remains_prepared_and_waits_for_next_cycle(self):
        backend = self.backend()
        backend.failures['messages.import'] = [429]
        sync(self.cfg, self.state, Gmail(self.cfg), Source({'uid': mail()}), self.now)
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['attempts'], row['error']), ('prepared', 1, 'gmail_http_429'))
        self.assertEqual([op for op, _, _ in backend.requests].count('messages.import'), 1)
        recover(self.cfg, self.state, Gmail(self.cfg), self.now+121)
        self.assertEqual(self.state.row('uid')['status'], 'imported')

    def test_invalid_success_reply_is_ambiguous_and_redacted(self):
        backend = self.backend()

        def open_request(req, timeout):
            if '/upload/' in req.full_url:
                with backend.open(req, timeout=timeout):
                    return BytesIO(b'<contains untrusted data>')
            return backend.open(req, timeout=timeout)

        with patch('email2gmail.core.google_http_open', open_request):
            sync(self.cfg, self.state, Gmail(self.cfg), Source({'uid': mail()}), self.now)
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['error']), ('importing', 'gmail_invalid_response'))
        self.assertEqual(backend.imports, 1)

    def test_cleanup_preview_verifies_content_through_http_without_state_writes(self):
        self.backend()
        source = CleanupSource({'uid': mail()})
        sync(self.cfg, self.state, Gmail(self.cfg), source, self.now)
        path = self.cfg.state/'config.toml'
        keys = ('gmail_account', 'pop_account', 'pop_host', 'telegram_chat_id', 'state_dir', 'gmail_credentials_file')
        path.write_text(''.join(f'{key} = {json.dumps(getattr(self.cfg, key))}\n' for key in keys))
        out = StringIO()
        with patch('sys.argv', ['email2gmail', '--config', str(path), 'cleanup']), \
             patch('email2gmail.cleanup.PopSource', return_value=source), \
             patch('email2gmail.cleanup.time.time', return_value=self.now+8*86400), \
             patch('email2gmail.cli.State', wraps=cli.State) as state, redirect_stdout(out):
            self.assertEqual(cli.main(), 0)
        self.assertTrue(state.call_args.kwargs['readonly'])
        self.assertEqual(json.loads(out.getvalue())['eligible'], 1)
        self.assertEqual(source.deletions, [])
        self.assertIsNone(self.state.row('uid')['cleanup_state'])

    def test_malformed_final_label_check_holds_source_before_dele(self):
        backend = self.backend()
        source = CleanupSource({'uid': mail()})
        sync(self.cfg, self.state, Gmail(self.cfg), source, self.now)

        def open_request(req, timeout):
            if req.full_url.endswith('format=minimal'):
                if [query for op, _, query in backend.requests if op == 'messages.get'
                        and query.get('format') == ['minimal']]:
                    return response({})
            return backend.open(req, timeout=timeout)

        with patch('email2gmail.core.google_http_open', open_request):
            result = cleanup(self.cfg, self.state, apply=True, gmail=Gmail(self.cfg), source=source,
                             now=self.now+8*86400)
        self.assertEqual((result['eligible'], result['gmail_unavailable']), (0, 1))
        self.assertEqual(source.deletions, [])

    def test_final_label_field_required_in_apply_and_preview(self):
        backend = self.backend()
        source = CleanupSource({'uid': mail()})
        sync(self.cfg, self.state, Gmail(self.cfg), source, self.now)
        gid = self.state.row('uid')['gmail_id']
        for apply in (False, True):
            for bad in ({'id': gid}, {'id': gid, 'labelIds': 'INBOX'}, {'id': gid, 'labelIds': [' TRASH']}):
                with self.subTest(apply=apply, reply=bad):
                    minimal_reads = 0

                    def open_request(req, timeout):
                        nonlocal minimal_reads
                        if req.full_url.endswith('format=minimal'):
                            minimal_reads += 1
                            if minimal_reads == 2:
                                return response(bad)
                        return backend.open(req, timeout=timeout)

                    with patch('email2gmail.core.google_http_open', open_request):
                        result = cleanup(self.cfg, self.state, apply=apply, gmail=Gmail(self.cfg), source=source,
                                         now=self.now+8*86400)
                    self.assertEqual(minimal_reads, 2)
                    self.assertEqual((result['eligible'], result['gmail_unavailable']), (0, 1))
                    self.assertEqual(source.deletions, [])
                    self.assertIsNone(self.state.row('uid')['cleanup_state'])
                    # Next subtest must be due regardless of the apply-mode backoff.
                    self.state.update('uid', cleanup_next_try=0)

    def test_incomplete_search_keeps_prepared_then_requeries(self):
        backend = self.backend()
        bad_replies = (
            {'resultSizeEstimate': 1},
            {'resultSizeEstimate': 1, 'messages': 'invalid'},
            {'resultSizeEstimate': 1, 'messages': []},
            {'resultSizeEstimate': 2, 'messages': [{'id': 'unrelated'}]},
            {'resultSizeEstimate': True, 'messages': []},
            {'resultSizeEstimate': 1, 'messages': [{'id': '  '}]},
            {},
        )
        raw = mail()
        backend.add('unrelated', mail(mid='different@example.invalid'))

        def open_request(req, timeout):
            if '/messages?' in req.full_url:
                return response(reply)
            return backend.open(req, timeout=timeout)

        with patch('email2gmail.core.google_http_open', open_request):
            for index, reply in enumerate(bad_replies):
                now = self.now + 121*index
                if index == 0:
                    sync(self.cfg, self.state, Gmail(self.cfg), Source({'uid': raw}), now)
                else:
                    recover(self.cfg, self.state, Gmail(self.cfg), now)
                row = self.state.row('uid')
                self.assertEqual((row['status'], row['attempts'], row['error']), ('prepared', 0, 'gmail_invalid_response'))
                self.assertTrue(self.state.spool('uid').is_file())
                self.assertEqual(backend.imports, 0)
        recover(self.cfg, self.state, Gmail(self.cfg), self.now+121*len(bad_replies))
        self.assertEqual(self.state.row('uid')['status'], 'imported')
        self.assertEqual(backend.imports, 1)

    def test_incomplete_search_does_not_clear_ambiguous_import(self):
        backend = self.backend()
        backend.lose_import_reply = True
        sync(self.cfg, self.state, Gmail(self.cfg), Source({'uid': mail()}), self.now)

        def open_request(req, timeout):
            if '/messages?' in req.full_url:
                return response({'resultSizeEstimate': 1})
            return backend.open(req, timeout=timeout)

        with patch('email2gmail.core.google_http_open', open_request):
            recover(self.cfg, self.state, Gmail(self.cfg), self.now+121)
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['attempts'], row['error']), ('importing', 1, 'gmail_invalid_response'))
        self.assertTrue(self.state.spool('uid').is_file())
        self.assertEqual(backend.imports, 1)

    def test_bad_import_id_retains_spool_and_recovers(self):
        backend = self.backend()
        for index, bad_id in enumerate((' ', 'g1\n', 'g/1', '')):
            uid = f'uid{index}'
            now = self.now + 242*index
            raw = mail(mid=f'm{index}@example.invalid')

            def open_request(req, timeout):
                result = backend.open(req, timeout=timeout)
                if '/upload/' in req.full_url:
                    result.close()
                    return response({'id': bad_id})
                return result

            with patch('email2gmail.core.google_http_open', open_request):
                sync(self.cfg, self.state, Gmail(self.cfg), Source({uid: raw}), now)
            row = self.state.row(uid)
            self.assertEqual((row['status'], row['error']), ('importing', 'gmail_missing_import_id'))
            self.assertTrue(self.state.spool(uid).is_file())
            recover(self.cfg, self.state, Gmail(self.cfg), now+121)
            self.assertEqual(self.state.row(uid)['status'], 'imported')
            self.assertEqual(backend.imports, index+1)

    def test_invalid_stored_id_and_wrong_modify_reply_are_rejected(self):
        backend = self.backend()
        gmail = Gmail(self.cfg)
        backend.add('unsafe/id', mail())
        with self.assertRaisesRegex(GmailError, '^gmail_invalid_id$'):
            gmail.current_labels('unsafe/id')
        self.assertEqual(backend.requests, [])
        backend.add('g1', mail())

        def open_request(req, timeout):
            with backend.open(req, timeout=timeout) as result:
                return response({'id': 'g2'}) if req.full_url.endswith('/modify') else BytesIO(result.read())

        with patch('email2gmail.core.google_http_open', open_request):
            with self.assertRaisesRegex(GmailError, '^gmail_invalid_response$'):
                gmail.add_label('g1', 'L1')

    def test_low_budget_before_import_keeps_prepared_without_attempt(self):
        backend = self.backend()
        backend.durations['messages.list'] = [24]
        gmail = Gmail(self.cfg)
        gmail.deadline = 50
        source = Source({'uid': mail()})
        sync(self.cfg, self.state, gmail, source, self.now)
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['attempts'], row['error']), ('prepared', 0, 'cycle_time_budget'))
        self.assertTrue(self.state.spool('uid').is_file())
        self.assertNotIn('messages.import', [op for op, _, _ in backend.requests])

    def test_presend_connection_errors_leave_import_prepared(self):
        actual_open = core.google_http_open
        backend = self.backend()
        for index, (error, code) in enumerate(((ConnectionRefusedError(), 'gmail_connection_failed'),
                                               (socket.gaierror(), 'gmail_connection_failed'),
                                               (TimeoutError(), 'gmail_timeout'))):
            uid = f'uid{index}'
            now = self.now+121*index

            def open_request(req, timeout):
                if '/upload/' in req.full_url:
                    with patch('socket.create_connection', side_effect=error):
                        return actual_open(req, timeout=timeout)
                return backend.open(req, timeout=timeout)

            with patch('email2gmail.core.google_http_open', open_request):
                sync(self.cfg, self.state, Gmail(self.cfg), Source({uid: mail(mid=f'm{index}@example.invalid')}), now)
            row = self.state.row(uid)
            self.assertEqual((row['status'], row['error']), ('prepared', code))
            self.assertTrue(self.state.spool(uid).is_file())
            recover(self.cfg, self.state, Gmail(self.cfg), now+121)

    def test_connection_has_short_cap_and_expired_connection_sends_no_bytes(self):
        actual_open = core.google_http_open
        backend = self.backend()
        sock = Mock()
        connect_timeouts = []

        def connect(connection):
            connect_timeouts.append(connection.timeout)
            connection.sock = sock
            backend.mono += self.cfg.gmail_timeout + 1

        def open_request(req, timeout):
            if '/upload/' in req.full_url:
                with patch.object(http.client.HTTPSConnection, 'connect', connect):
                    return actual_open(req, timeout=timeout)
            return backend.open(req, timeout=timeout)

        sock.sendall.side_effect = AssertionError('Gmail request sent past deadline')
        with patch('email2gmail.core.google_http_open', open_request):
            sync(self.cfg, self.state, Gmail(self.cfg), Source({'uid': mail()}), self.now)
        self.assertEqual(connect_timeouts, [10])
        sock.sendall.assert_not_called()
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['error']), ('prepared', 'gmail_timeout'))

    def test_wall_deadline_stops_connect_address_fallback(self):
        actual_open = core.google_http_open
        backend = self.backend()
        sock = Mock()
        sock.connect.side_effect = lambda _address: core._raise_gmail_timeout(None, None)
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('127.0.0.1', port)) for port in (443, 444)]

        def open_request(req, timeout):
            if '/upload/' in req.full_url:
                with patch('socket.getaddrinfo', return_value=addresses), patch('socket.socket', return_value=sock):
                    return actual_open(req, timeout=timeout)
            return backend.open(req, timeout=timeout)

        with patch('email2gmail.core.google_http_open', open_request):
            sync(self.cfg, self.state, Gmail(self.cfg), Source({'uid': mail()}), self.now)
        sock.connect.assert_called_once()
        self.assertEqual(self.state.row('uid')['status'], 'prepared')

    def test_mid_cycle_refresh_failure_does_not_send_import(self):
        backend = self.backend()
        gmail = Gmail(self.cfg)

        def open_request(req, timeout):
            if req.full_url == core.GOOGLE_TOKEN_URL and backend.refreshes:
                raise urllib.error.HTTPError(req.full_url, 400, 'private response', {}, BytesIO(b'internal data'))
            ret = backend.open(req, timeout=timeout)
            if '/messages?' in req.full_url:
                gmail._refresh_at = backend.mono
            return ret

        with patch('email2gmail.core.google_http_open', open_request):
            sync(self.cfg, self.state, gmail, Source({'uid': mail()}), self.now)
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['error']), ('prepared', 'gmail_oauth_http_400'))
        self.assertTrue(self.state.spool('uid').is_file())
        self.assertNotIn('messages.import', [op for op, _, _ in backend.requests])

    def test_missing_and_malformed_credentials_do_not_call_http(self):
        path = self.cfg.state/'test-oauth.json'
        self.cfg.gmail_credentials_file = str(path)
        with patch('email2gmail.core.google_http_open') as request:
            with self.assertRaisesRegex(GmailError, '^gmail_credentials_unreadable$'):
                Gmail(self.cfg).verify_account()
            path.write_text('{"client_id": "fixture-only"}')
            with self.assertRaisesRegex(GmailError, '^gmail_credentials_invalid$'):
                Gmail(self.cfg).verify_account()
        request.assert_not_called()

    def test_google_opener_does_not_follow_redirect(self):
        from email.message import Message
        from urllib.request import Request

        opener = core.google_http_open.__self__
        headers = Message()
        headers['Location'] = 'https://redirect.invalid/elsewhere'
        req = Request(core.GMAIL_API_ROOT+'/upload', b'test', method='POST')
        with patch.object(opener, 'open') as followup:
            with self.assertRaises(urllib.error.HTTPError) as exc:
                opener.error('http', req, BytesIO(), 302, 'Moved', headers)
        followup.assert_not_called()
        self.assertEqual(exc.exception.code, 302)

    def test_wall_timeout_during_upload_preserves_ambiguous_import(self):
        backend = GmailHTTPBackend(self.cfg)
        self.cfg.gmail_timeout = 1
        upload_started = False

        def open_request(req, timeout):
            nonlocal upload_started
            if '/upload/' in req.full_url:
                next(req.data)
                upload_started = True
                time.sleep(2)
                return response({'id': 'g1'})
            return backend.open(req, timeout=timeout)

        backend.durations = {op: [0] for op in ('getProfile', 'labels.list', 'messages.list')}
        with patch('email2gmail.core.google_http_open', open_request):
            sync(self.cfg, self.state, Gmail(self.cfg), Source({'uid': mail()}), self.now)
        self.assertTrue(upload_started)
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['error']), ('importing', 'gmail_timeout'))
        self.assertTrue(self.state.spool('uid').is_file())

    def test_mail_error_and_cli_stdout_exclude_http_error_body(self):
        backend = self.backend()
        body = b'private-fixture-response-body'
        out = StringIO()

        def open_request(req, timeout):
            if '/upload/' in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 503, body.decode(), {}, BytesIO(body))
            return backend.open(req, timeout=timeout)

        with patch('email2gmail.core.google_http_open', open_request), \
             patch('email2gmail.cli.PopSource', return_value=CleanupSource({'uid': mail()})), \
             patch('email2gmail.cli.Telegram'), patch('email2gmail.cli.notify'), \
             patch('email2gmail.cli.time.time', return_value=self.now), redirect_stdout(out):
            self.assertEqual(cli.once(self.cfg), 1)
        self.assertEqual(self.state.row('uid')['error'], 'gmail_http_503')
        self.assertNotIn(body.decode(), out.getvalue())
        self.assertIn('gmail_http_503', out.getvalue())

    def test_prune_preserves_spool_from_old_rows_with_bad_import_ids(self):
        self.state.snapshot([(1, 'bad', 10)], self.cfg, self.now)
        self.state.update('bad', status='imported', gmail_id=' ')
        path = self.state.spool('bad')
        path.write_bytes(b'fixture mail')
        self.assertEqual(self.state.prune_delivered_spool(), 0)
        self.assertEqual(path.read_bytes(), b'fixture mail')
