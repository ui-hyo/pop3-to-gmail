"""Regression tests for transitions that depend on an external operation."""

from io import BytesIO
import http.client
import poplib
import unittest
import urllib.error
from unittest.mock import Mock, patch

from email2gmail import cli, core
from email2gmail.cleanup import cleanup
from email2gmail.core import Gmail, PopSource, recover, sync
from gmail_http import GmailHTTPBackend
import test_bridge
from test_bridge import Source, mail
from test_cleanup import CleanupGmail, CleanupSource


class ExpiringCleanupSource(CleanupSource):
    """An EXPIRE 0 server implicitly deletes anything read with RETR on QUIT."""

    def __init__(self, messages, top=False):
        super().__init__(messages)
        self.top = top
        self.top_reads = []
        self.removed = []
        self.quits = 0

    def read_for_cleanup(self, number):
        if self.top:
            self.top_reads.append(number)
            return list(self.messages.values())[number-1], False
        return self.retrieve(number), True

    def commit_deletions(self):
        self.quits += 1
        self.removed.extend(sorted(set(self.deletions) | set(self.gets)))
        super().commit_deletions()

    def close(self):
        self.commit_deletions()


class PopSessionTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def test_preview_does_not_quit_after_retr(self):
        gmail = CleanupGmail()
        messages = {'test': mail()}
        sync(self.cfg, self.state, gmail, Source(messages), self.now)
        source = ExpiringCleanupSource(messages)
        result = cleanup(self.cfg, self.state, gmail=gmail, source=source, now=self.now+8*86400)
        self.assertEqual((result['eligible'], source.gets), (1, [1]))
        self.assertEqual((source.quits, source.removed, source.deletions), (0, [], []))

    def test_retr_of_held_message_prevents_update_for_entire_session(self):
        gmail = CleanupGmail()
        messages = {uid: mail(mid=uid+'@example.invalid') for uid in ('good', 'held')}
        sync(self.cfg, self.state, gmail, Source(messages), self.now)
        held_gid = self.state.row('held')['gmail_id']
        gmail.stored[held_gid] += b'changed Gmail body\r\n'
        source = ExpiringCleanupSource(messages)
        result = cleanup(self.cfg, self.state, apply=True, gmail=gmail, source=source, now=self.now+8*86400)
        self.assertEqual((result['deleted'], source.quits, source.removed), (0, 0, []))
        self.assertTrue(source.aborted)
        self.assertIsNone(self.state.row('good')['cleanup_state'])
        self.assertEqual(self.state.row('held')['cleanup_issue'], 'fingerprint_mismatch')

    def test_retr_fallback_cannot_quit_when_final_check_holds_a_message(self):
        gmail = CleanupGmail()
        messages = {uid: mail(mid=uid+'@example.invalid') for uid in ('held', 'good')}
        sync(self.cfg, self.state, gmail, Source(messages), self.now)
        source = ExpiringCleanupSource(messages)
        held_gid = self.state.row('held')['gmail_id']
        seen = 0

        def labels(gid):
            nonlocal seen
            if gid == held_gid:
                seen += 1
                if seen == 2:
                    return ['TRASH']
            return ['INBOX']

        with patch.object(gmail, 'current_labels', side_effect=labels):
            result = cleanup(self.cfg, self.state, apply=True, gmail=gmail, source=source, now=self.now+8*86400)
        self.assertEqual(source.deletions, [2])
        self.assertEqual((result['deleted'], source.quits, source.removed), (0, 0, []))
        self.assertIsNone(self.state.row('good')['cleanup_state'])
        self.assertEqual(self.state.row('held')['cleanup_issue'], 'spam_trash')

    def test_top_allows_commit_without_exposing_held_body_to_retr(self):
        gmail = CleanupGmail()
        messages = {uid: mail(mid=uid+'@example.invalid') for uid in ('good', 'held')}
        sync(self.cfg, self.state, gmail, Source(messages), self.now)
        gmail.stored[self.state.row('held')['gmail_id']] += b'changed Gmail body\r\n'
        source = ExpiringCleanupSource(messages, top=True)
        result = cleanup(self.cfg, self.state, apply=True, gmail=gmail, source=source, now=self.now+8*86400)
        self.assertEqual(sorted(source.top_reads), [1, 2])
        self.assertEqual(source.gets, [])
        self.assertEqual((result['deleted'], source.quits, source.removed), (1, 1, [1]))

    def test_retr_fallback_can_commit_when_every_retrieved_message_is_staged(self):
        gmail = CleanupGmail()
        messages = {'test': mail()}
        sync(self.cfg, self.state, gmail, Source(messages), self.now)
        source = ExpiringCleanupSource(messages)
        result = cleanup(self.cfg, self.state, apply=True, gmail=gmail, source=source, now=self.now+8*86400)
        self.assertEqual((result['deleted'], source.quits, source.removed), (1, 1, [1]))
        self.assertEqual(self.state.row('test')['cleanup_state'], 'confirmed')

    def test_normal_sync_closes_pop_without_quit_even_after_failed_import(self):
        src = object.__new__(PopSource)
        src.p = Mock()
        raw = mail()
        src.listing = Mock(return_value=[(1, 'test', len(raw))])
        src.retrieve = Mock(return_value=raw)
        self.gmail.fail = core.GmailError('gmail_timeout')
        with patch('email2gmail.cli.PopSource', return_value=src), \
             patch('email2gmail.cli.Gmail', return_value=self.gmail), patch('email2gmail.cli.notify'), \
             patch('email2gmail.cli.time.time', return_value=self.now), patch('builtins.print'):
            cli.once(self.cfg)
        self.assertEqual(self.state.row('test')['status'], 'importing')
        self.assertTrue(self.state.spool('test').is_file())
        src.p.quit.assert_not_called()
        src.p.close.assert_called_once()

    def test_pop_verification_falls_back_to_retr_on_top_rejection(self):
        source = object.__new__(PopSource)
        source.p = Mock(file=BytesIO(b'body\r\n.\r\n'))
        source.max_bytes = 1000
        source._top_rejected = False
        source.p._getresp.side_effect = [poplib.error_proto(b'-ERR TOP not supported'), b'+OK']
        self.assertEqual(source.read_for_cleanup(1), (b'body\r\n', True))
        self.assertEqual([args.args[0].split()[0] for args in source.p._putcmd.call_args_list], ['TOP', 'RETR'])


class GmailTransitionTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def backend(self):
        backend = GmailHTTPBackend(self.cfg)
        self.enterContext(patch('email2gmail.core.time.monotonic', backend.clock))
        return backend

    def test_presend_refusal_restores_attempts_and_unsent_requeue_remains_available(self):
        actual_open = core.google_http_open
        backend = self.backend()

        def open_request(req, timeout):
            if '/upload/' in req.full_url:
                with patch('socket.create_connection', side_effect=ConnectionRefusedError):
                    return actual_open(req, timeout=timeout)
            return backend.open(req, timeout=timeout)

        with patch('email2gmail.core.google_http_open', open_request):
            sync(self.cfg, self.state, Gmail(self.cfg), Source({'uid': mail()}), self.now)
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['attempts']), ('prepared', 0))
        for index in range(26):
            backend.add(f'g{index}', mail(body=f'different {index}'))
        with patch('email2gmail.core.google_http_open', backend.open):
            recover(self.cfg, self.state, Gmail(self.cfg), self.now+121)
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['error']), ('blocked', 'gmail_search_limit'))
        self.assertEqual(cli.requeue_plan(self.state, row), 'prepared')

    def test_token_refresh_consumes_budget_before_any_import_bytes(self):
        backend = self.backend()
        gmail = Gmail(self.cfg)
        gmail.deadline = 50.0

        def open_request(req, timeout):
            if '/messages?' in req.full_url:
                gmail._refresh_at = backend.mono
            elif req.full_url == core.GOOGLE_TOKEN_URL and backend.refreshes:
                backend.mono += 20
            return backend.open(req, timeout=timeout)

        with patch('email2gmail.core.google_http_open', open_request):
            sync(self.cfg, self.state, gmail, Source({'uid': mail()}), self.now)
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['attempts'], row['error']), ('prepared', 0, 'cycle_time_budget'))
        self.assertEqual(len(backend.refreshes), 2)
        self.assertEqual(backend.imports, 0)
        self.assertTrue(self.state.spool('uid').is_file())

    def test_connection_consuming_import_budget_sends_no_bytes(self):
        actual_open = core.google_http_open
        backend = self.backend()
        gmail = Gmail(self.cfg)
        gmail.deadline = 50.0
        sock = Mock()
        sock.sendall.side_effect = AssertionError('upload attempted after start deadline')

        def connect(connection):
            connection.sock = sock
            backend.mono += 20

        def open_request(req, timeout):
            if '/upload/' in req.full_url:
                with patch.object(http.client.HTTPSConnection, 'connect', connect):
                    return actual_open(req, timeout=timeout)
            return backend.open(req, timeout=timeout)

        with patch('email2gmail.core.google_http_open', open_request):
            sync(self.cfg, self.state, gmail, Source({'uid': mail()}), self.now)
        sock.sendall.assert_not_called()
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['attempts'], row['error']), ('prepared', 0, 'cycle_time_budget'))

    def test_refusal_after_upload_does_not_restore_attempts(self):
        backend = self.backend()

        def open_request(req, timeout):
            result = backend.open(req, timeout=timeout)
            if '/upload/' in req.full_url:
                result.close()
                raise urllib.error.URLError(ConnectionRefusedError())
            return result

        with patch('email2gmail.core.google_http_open', open_request):
            sync(self.cfg, self.state, Gmail(self.cfg), Source({'uid': mail()}), self.now)
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['attempts'], row['error']), ('importing', 1, 'gmail_connection_failed'))
        self.assertEqual(backend.imports, 1)
        self.assertTrue(self.state.spool('uid').is_file())

    def test_health_counts_invalid_stored_import_ids_and_recovery_relinks_only_own_copy(self):
        backend = self.backend()
        raw = mail()
        with patch('email2gmail.core.google_http_open', backend.open):
            sync(self.cfg, self.state, Gmail(self.cfg), Source({'uid': raw}), self.now)
        row = self.state.row('uid')
        gid, timestamp = row['gmail_id'], row['delivered_at']
        own_payload, labels = backend.messages.pop(gid)
        backend.add('foreign', raw, labels)
        self.state.update('uid', gmail_id=' ')
        self.state.spool('uid').write_bytes(own_payload)

        def systemctl(argv, **kwargs):
            return Mock(returncode=1 if 'is-failed' in argv else 0)

        with patch('email2gmail.cli.subprocess.run', side_effect=systemctl), patch('email2gmail.cli.time.time', return_value=self.now):
            verdict = cli.health(self.cfg)
        self.assertIn('invalid_gmail_ids=1', verdict['queue_issues'])
        with patch('email2gmail.core.google_http_open', backend.open):
            recover(self.cfg, self.state, Gmail(self.cfg), self.now+121)
        self.assertEqual(self.state.row('uid')['gmail_id'], ' ')
        self.assertTrue(self.state.spool('uid').is_file())
        backend.add(gid, own_payload, labels)
        with patch('email2gmail.core.google_http_open', backend.open):
            recover(self.cfg, self.state, Gmail(self.cfg), self.now+242)
        row = self.state.row('uid')
        self.assertEqual((row['status'], row['gmail_id'], row['delivered_at'], row['attempts']),
                         ('imported', gid, timestamp, 1))
        self.assertEqual(backend.imports, 1)
        with patch('email2gmail.cli.subprocess.run', side_effect=systemctl), patch('email2gmail.cli.time.time', return_value=self.now):
            self.assertNotIn('invalid_gmail_ids=1', cli.health(self.cfg)['queue_issues'])
