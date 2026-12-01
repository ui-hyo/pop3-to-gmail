"""POP deletion evidence at the wire, Gmail REST and durable-ledger boundaries."""
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
import poplib
import unittest
from unittest.mock import Mock, patch

from email2gmail import cli, core
from email2gmail.cleanup import cleanup
from gmail_http import GmailHTTPBackend
import test_bridge
from test_bridge import Source, mail
from test_cleanup import CleanupGmail
from test_external_state import ExpiringCleanupSource


def wire_source(messages, *, sizes=None, uidls=None, bodies=None, top=True):
    """A real PopSource parser over complete POP multi-line replies."""
    source = object.__new__(core.PopSource)
    source.max_bytes = 1_000_000
    source._top_rejected = False
    source.p = Mock()
    items = list(messages.items())
    sizes = sizes if sizes is not None else [f'{n} {len(raw)}'.encode()
                                             for n, (_, raw) in enumerate(items, 1)]
    listing = uidls if uidls is not None else [f'{n} {uid}'.encode() for n, (uid, _) in enumerate(items, 1)]
    source.p.list.return_value = (b'+OK', sizes, 0)
    source.p.uidl.side_effect = lambda n=None: ((b'+OK', listing, 0) if n is None
                                                 else f'+OK {n} {items[n-1][0]}'.encode())

    def reply():
        cmd, number, *_ = source.p._putcmd.call_args.args[0].split()
        if cmd == 'TOP' and not top:
            raise poplib.error_proto(b'-ERR unsupported')
        uid, original = items[int(number)-1]
        raw = (bodies or {}).get(uid, original)
        lines = raw.splitlines(keepends=True)
        source.p.file = BytesIO(b''.join((b'.' if line.startswith(b'.') else b'') + line
                                         for line in lines) + b'.\r\n')
        return b'+OK'

    source.p._getresp.side_effect = reply
    return source


class EvidenceTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def test_short_terminated_retr_is_not_imported_and_other_mail_progresses(self):
        full = b'From: a@example.org\r\n\r\n.dot-stuffed\r\nmissing tail\r\n'
        messages = {'good': mail(), 'short': full}
        short = full.removesuffix(b'missing tail\r\n')
        core.sync(self.cfg, self.state, self.gmail,
                  wire_source(messages, bodies={'short': short}), self.now)
        self.assertEqual(self.state.row('short')['status'], 'new')
        self.assertEqual(self.state.row('good')['status'], 'imported')
        self.assertEqual(len(self.gmail.imports), 1)
        core.sync(self.cfg, self.state, self.gmail, wire_source(messages), self.now+121)
        self.assertTrue(self.gmail.imports[-1].endswith(full))

    def test_short_top_and_retr_cannot_validate_a_legacy_partial_copy(self):
        raw = b'From: a@example.org\r\n\r\n.first line\r\n'
        gmail = CleanupGmail()
        core.sync(self.cfg, self.state, gmail, Source({'u': raw}), self.now)
        full = raw + b'last line\r\n'
        self.state.update('u', size=len(full))   # legacy import used the short RETR
        for apply, top in [(False, False), (True, True), (True, False)]:
            with self.subTest(apply=apply, top=top):
                self.state.update('u', cleanup_next_try=0)
                pop = wire_source({'u': full}, bodies={'u': raw}, top=top)
                result = cleanup(self.cfg, self.state, apply=apply, source=pop, gmail=gmail,
                                 now=self.now+8*86400)
                self.assertEqual(result['eligible'], 0)
                pop.p.dele.assert_not_called()
                pop.p.quit.assert_not_called()

    def legacy_size(self, uid, size):
        values = {'size': size}
        if 'prepared_size' in self.state.row(uid).keys():
            values['prepared_size'] = None
        self.state.update(uid, **values)

    def test_prepared_legacy_partial_spool_is_retained_without_post(self):
        raw = mail()
        self.gmail.fail = core.GmailError('gmail_http_429', rejected=True)
        core.sync(self.cfg, self.state, self.gmail, Source({'u': raw}), self.now)
        self.gmail.fail = None
        self.legacy_size('u', len(raw)+29)
        core.recover(self.cfg, self.state, self.gmail, self.now+3601)
        self.assertEqual(len(self.gmail.imports), 1)
        self.assertTrue(self.state.spool('u').exists())
        row = self.state.row('u')
        self.assertEqual((row['status'], row['error']), ('blocked', 'pop_size_mismatch'))

    def test_legacy_ambiguous_partial_copy_cannot_release_spool(self):
        raw = mail()
        self.gmail.fail = core.GmailError('gmail_timeout')
        core.sync(self.cfg, self.state, self.gmail, Source({'u': raw}), self.now)
        self.legacy_size('u', len(raw)+29)
        self.gmail.fail = None
        core.recover(self.cfg, self.state, self.gmail, self.now+121)
        self.assertEqual(self.state.row('u')['status'], 'importing')
        self.assertTrue(self.state.spool('u').exists())
        self.assertEqual(len(self.gmail.imports), 1)

    def backend(self):
        backend = GmailHTTPBackend(self.cfg)
        self.enterContext(patch('email2gmail.core.time.monotonic', backend.clock))
        self.enterContext(patch('email2gmail.core.google_http_open', backend.open))
        return backend

    def test_nested_marker_is_foreign_for_repair_and_for_source_deletion(self):
        backend = self.backend()
        raw = mail()
        core.sync(self.cfg, self.state, core.Gmail(self.cfg), Source({'a': raw}), self.now)
        exported, _ = backend.messages.pop(self.state.row('a')['gmail_id'])
        # Keep the mock server's next import ID distinct from the deleted copy.
        backend.add('unrelated', mail('unrelated@example.org'))
        messages = {'a': raw, 'b': exported}
        core.sync(self.cfg, self.state, core.Gmail(self.cfg), Source(messages), self.now+121)
        gid = self.state.row('b')['gmail_id']
        # Real Gmail can prepend its transport headers before the bridge header.
        backend.messages[gid][0] = b'Received: by mx.example.org\r\n' + backend.messages[gid][0]
        self.state.update('a', gmail_id=' ')
        core.recover(self.cfg, self.state, core.Gmail(self.cfg), self.now+242)
        self.assertEqual(self.state.row('a')['gmail_id'], ' ')
        preview = cleanup(self.cfg, self.state, source=wire_source(messages), gmail=core.Gmail(self.cfg),
                          now=self.now+8*86400)
        self.assertEqual(preview['eligible'], 1)  # B's outer marker survives the Received prefix.
        # No competing ledger owner: the inner marker alone still cannot authorize A.
        self.state.update('b', gmail_id=None)
        self.state.update('a', gmail_id=gid)
        pop = wire_source(messages)
        cleanup(self.cfg, self.state, apply=True, source=pop, gmail=core.Gmail(self.cfg),
                now=self.now+8*86400)
        pop.p.dele.assert_not_called()

    def test_other_import_owns_id_even_when_outer_marker_matches(self):
        backend = self.backend()
        messages = {'a': mail(), 'b': mail('two@example.org')}
        core.sync(self.cfg, self.state, core.Gmail(self.cfg), Source(messages), self.now)
        gid = self.state.row('a')['gmail_id']
        self.state.update('b', gmail_id=gid)
        self.state.update('a', gmail_id=' ')
        core.recover(self.cfg, self.state, core.Gmail(self.cfg), self.now+121)
        self.assertEqual(self.state.row('a')['gmail_id'], ' ')
        self.state.update('a', gmail_id=gid)
        self.state.spool('a').write_bytes(backend.messages[gid][0])
        self.assertEqual(self.state.prune_delivered_spool(), 0)
        self.assertTrue(self.state.spool('a').exists())
        with patch('email2gmail.cli.subprocess.run', return_value=Mock(returncode=0)):
            issues = cli.health(self.cfg)['queue_issues']
        self.assertIn('shared_gmail_id_rows=2', issues)
        pop = wire_source(messages)
        cleanup(self.cfg, self.state, apply=True, source=pop, gmail=core.Gmail(self.cfg),
                now=self.now+8*86400)
        pop.p.dele.assert_not_called()
        pop.p.quit.assert_not_called()
        self.assertEqual(backend.imports, 2)

    def test_import_reply_with_claimed_id_keeps_ambiguous_intent_and_spool(self):
        backend = self.backend()
        original = mail()
        core.sync(self.cfg, self.state, core.Gmail(self.cfg), Source({'a': original}), self.now)
        taken = self.state.row('a')['gmail_id']
        respond = backend.respond

        def reply(op, params, body, raw):
            result = respond(op, params, body, raw)
            return {'id': taken} if op == 'messages.import' else result

        with patch.object(backend, 'respond', side_effect=reply):
            core.sync(self.cfg, self.state, core.Gmail(self.cfg),
                      Source({'a': original, 'b': mail('b@example.org')}), self.now+120)
        self.assertEqual(self.state.row('b')['status'], 'importing')
        self.assertTrue(self.state.spool('b').exists())
        core.recover(self.cfg, self.state, core.Gmail(self.cfg), self.now+241)
        self.assertEqual(self.state.row('b')['status'], 'imported')
        self.assertNotEqual(self.state.row('b')['gmail_id'], taken)
        self.assertEqual(backend.imports, 2)

    def test_import_reply_needs_the_outer_marker_even_for_an_unclaimed_id(self):
        backend = self.backend()
        original = mail()
        expected, _, _ = core.prepare(original, self.cfg.identity, 'a')
        nested, _, _ = core.prepare(expected, self.cfg.identity, 'b')
        respond = backend.respond
        def wrong_copy(op, params, body, raw):
            result = respond(op, params, body, raw)
            if op == 'messages.import':
                backend.add('unclaimed', nested)
                return {'id': 'unclaimed'}
            return result
        with patch.object(backend, 'respond', side_effect=wrong_copy):
            core.sync(self.cfg, self.state, core.Gmail(self.cfg), Source({'a': original}), self.now)
        self.assertEqual(self.state.row('a')['status'], 'importing')
        self.assertTrue(self.state.spool('a').exists())
        core.recover(self.cfg, self.state, core.Gmail(self.cfg), self.now+121)
        self.assertEqual(self.state.row('a')['gmail_id'], 'g1')
        self.assertEqual(backend.imports, 1)

    def test_malformed_number_sets_cannot_change_presence_or_resolve_pending(self):
        messages = {'a': mail(), 'b': mail('b@example.org')}
        gmail = CleanupGmail()
        core.sync(self.cfg, self.state, gmail, Source(messages), self.now)
        self.state.update('b', cleanup_state='pending')
        size_a, size_b = (len(raw) for raw in messages.values())
        for sizes, uidls in [([f'1 {size_a}', f'2 {size_b}'], ['1 a', '1 other']),
                             ([f'1 {size_a}', f'1 {size_a}'], ['1 a']),
                             ([f'1 {size_a}', f'2 {size_b}'], ['1 a', '3 other'])]:
            for collect in (False, True):
                with self.subTest(sizes=sizes, uidls=uidls, collect=collect):
                    self.state.update('b', present=1, cleanup_state='pending', source_deleted_at=None)
                    pop = wire_source(messages, sizes=[s.encode() for s in sizes], uidls=[s.encode() for s in uidls])
                    self.assertEqual(pop.uid_at(2), 'b')
                    with self.assertRaisesRegex(core.BridgeError, 'inconsistent_pop_listing'):
                        if collect:
                            core.sync(self.cfg, self.state, gmail, pop, self.now+121)
                        else:
                            cleanup(self.cfg, self.state, apply=True, source=pop, gmail=gmail, now=self.now+121)
                    row = self.state.row('b')
                    self.assertEqual((row['present'], row['cleanup_state'], row['source_deleted_at']), (1, 'pending', None))
                    pop.p.quit.assert_not_called()

    def test_valid_list_extensions_and_numeric_uidl_reply(self):
        pop = wire_source({'u': b'hello\\r\\n'}, sizes=[b'01 7 optional scan information'])
        self.assertEqual(pop.listing(), [(1, 'u', 7)])
        pop.p.uidl.side_effect = None
        pop.p.uidl.return_value = b'+OK 01 u'
        self.assertEqual(pop.uid_at(1), 'u')
        pop.p.uidl.return_value = b'+OK 02 u'
        with self.assertRaisesRegex(core.BridgeError, 'inconsistent_pop_listing'):
            pop.uid_at(1)

    def test_metadata_is_only_a_filter_and_raw_header_order_decides(self):
        backend = self.backend()
        raw = mail(mid='invalid')
        inner, _, inner_key = core.prepare(raw, self.cfg.identity, 'inner')
        outer, mid, outer_key = core.prepare(inner, self.cfg.identity, 'outer')
        backend.add('copy', outer, ['L1'])
        respond = backend.respond
        def reversed_metadata(op, params, body, raw):
            result = respond(op, params, body, raw)
            if op == 'messages.get' and params['format'] == 'metadata':
                result['payload']['headers'].reverse()
            return result
        row = dict(mid=mid, attempts=1, fingerprint=core.fingerprint(outer), marker=outer_key)
        with patch.object(backend, 'respond', side_effect=reversed_metadata):
            self.assertEqual(core.Gmail(self.cfg).find_match(row, 'L1', with_kind=True), ('copy', True))
            row['marker'] = inner_key
            self.assertEqual(core.Gmail(self.cfg).find_match(row, 'L1', with_kind=True), (None, False))

    def check_held_isolation(self, last_label_failure):
        gmail = CleanupGmail()
        messages = {'bad': mail(), 'good': mail('good@example.org')}
        core.sync(self.cfg, self.state, gmail, Source(messages), self.now)
        held = self.state.row('bad')['gmail_id']
        if not last_label_failure:
            gmail.stored[held] += b'changed\r\n'
        interval = 3600 if last_label_failure else 86400
        start = self.now+8*86400
        for attempt in range(2):
            calls = 0
            def labels(gid):
                nonlocal calls
                if gid == held:
                    calls += 1
                    if calls == 2 and last_label_failure:
                        raise core.GmailError('gmail_http_503')
                return ['INBOX']
            # A fresh transaction may renumber the same maildrop.
            view = messages if attempt == 0 else dict(reversed(messages.items()))
            pop = ExpiringCleanupSource(view)
            with patch.object(gmail, 'current_labels', side_effect=labels) as label_reads, \
                 patch.object(gmail, 'raw_with_labels', wraps=gmail.raw_with_labels) as raw_reads:
                result = cleanup(self.cfg, self.state, apply=True, source=pop, gmail=gmail,
                                 now=start+attempt*interval)
            if attempt == 0:
                self.assertEqual((result['deleted'], pop.quits), (0, 0))
            else:
                self.assertEqual((result['deleted'], pop.removed, pop.gets), (1, [1], [1]))
                good = self.state.row('good')['gmail_id']
                raw_reads.assert_called_once_with(good)
                self.assertEqual([call.args for call in label_reads.call_args_list], [(good,), (good,)])
        self.assertIsNone(self.state.row('bad')['source_deleted_at'])

    def test_repeated_final_503_does_not_starve_other_uid(self):
        self.check_held_isolation(True)

    def test_daily_body_mismatch_does_not_starve_other_uid(self):
        self.check_held_isolation(False)

    def test_once_with_frequent_arrivals_uses_one_login_and_rechecks_deferred_uid(self):
        gmail = CleanupGmail()
        messages = {'bad': mail(), 'good': mail('good@example.org')}
        core.sync(self.cfg, self.state, gmail, Source(messages), self.now)
        gmail.stored[self.state.row('bad')['gmail_id']] += b'changed\\r\\n'
        self.cfg.source_cleanup_enabled = True
        self.cfg.cleanup_interval_seconds = 86400
        sessions = []
        for tick in range(5):
            when = self.now+8*86400+120*tick
            messages['new'+str(tick)] = mail(f'new{tick}@example.org')
            pop = wire_source(messages, top=False)
            def login(cfg):
                if sessions and sessions[-1] == when:
                    raise AssertionError('second login within LOGIN-DELAY')
                sessions.append(when)
                return pop
            with patch.object(cli, 'PopSource', side_effect=login), patch('email2gmail.cleanup.PopSource', side_effect=login), \
                 patch.object(cli, 'Gmail', return_value=gmail), patch('email2gmail.cleanup.Gmail', return_value=gmail), \
                 patch.object(cli, 'notify'), patch('email2gmail.cli.time.time', return_value=when), patch('builtins.print'):
                cli.once(self.cfg)
            if pop.p.quit.called:
                deleted = [call.args[0] for call in pop.p.dele.call_args_list]
                read = [int(call.args[0].split()[1]) for call in pop.p._putcmd.call_args_list
                        if call.args[0].startswith('RETR ')]
                self.assertLessEqual(set(read), set(deleted))
                self.assertEqual(deleted, [2])
                del messages['good']
        self.assertEqual(len(sessions), 5)
        self.assertEqual(self.state.row('good')['cleanup_state'], 'confirmed')
        self.assertIsNone(self.state.row('bad')['source_deleted_at'])
        self.assertEqual(self.state.row('new0')['status'], 'imported')

    def test_rollback_gate_checks_authenticated_capa_before_legacy_code(self):
        doc = (Path(__file__).resolve().parents[1]/'docs/gmail-rest-cutover.md').read_text()
        rollback = doc.rsplit('\n## ', 1)[1]
        self.assertIn('python3 -m email2gmail.cli rollback-check', rollback)
        for caps, expected in [([b'EXPIRE 0'], 1), ([b'UIDL'], 1), ([b'EXPIRE 0', b'EXPIRE NEVER'], 1),
                               ([b'EXPIRE'], 1), (None, 1), ([b'EXPIRE never'], 0), ([b'EXPIRE 7'], 1)]:
            pop = wire_source({})
            if caps is None:
                pop.p._longcmd.side_effect = poplib.error_proto(b'-ERR CAPA unavailable')
            else:
                pop.p._longcmd.return_value = (b'+OK', caps, 0)
            with self.subTest(caps=caps), patch('sys.argv', ['bridge', 'rollback-check']), \
                 patch.object(cli.Config, 'load', return_value=self.cfg), patch.object(cli, 'PopSource', return_value=pop), \
                 patch.object(cli, 'Gmail', side_effect=AssertionError), redirect_stdout(StringIO()):
                self.assertEqual(cli.main(), expected)
            pop.p._longcmd.assert_called_once_with('CAPA')
            pop.p._putcmd.assert_not_called()
            pop.p.dele.assert_not_called()
            pop.p.quit.assert_not_called()
            pop.p.close.assert_called_once()
