"""Gmail REST wire format, retry safety, and cleanup through fake HTTP."""

from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
import time
import unittest
from unittest.mock import patch
import warnings

from email2gmail import cli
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
        self.assertEqual(cfg.gmail_credentials_file, '~/.config/gws/credentials.json')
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

    def test_label_creation_and_url_escaped_message_id(self):
        backend = self.backend()
        backend.labels.clear()
        gmail = Gmail(self.cfg)
        self.assertEqual(gmail.label(), 'L1')
        raw = mail()
        backend.add('id/has?reserved#bytes', raw)
        gmail.add_label('id/has?reserved#bytes', 'L1')
        self.assertEqual(gmail.current_labels('id/has?reserved#bytes'), ['INBOX', 'L1'])
        self.assertEqual(gmail.raw('id/has?reserved#bytes'), raw)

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
