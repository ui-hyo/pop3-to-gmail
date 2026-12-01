"""Restart, operator and rollback boundaries of the POP/Gmail handoff."""
from contextlib import redirect_stdout
from io import StringIO
import json
import sqlite3
import unittest
from unittest.mock import patch

from email2gmail import cli, core
from email2gmail.cleanup import cleanup
from gmail_http import GmailHTTPBackend
import test_bridge
from test_bridge import Source, mail
from test_cleanup import CleanupGmail
from test_delete_evidence import wire_source


class HandoffTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def http(self):
        http = GmailHTTPBackend(self.cfg)
        self.enterContext(patch('email2gmail.core.time.monotonic', http.clock))
        self.enterContext(patch('email2gmail.core.google_http_open', http.open))
        return http

    def sync(self, items, when):
        core.sync(self.cfg, self.state, core.Gmail(self.cfg), Source(items), when)

    def test_import_id_survives_first_404_and_stale_search_index(self):
        http = self.http()
        items = {'u': mail(mid='invalid')}
        http.failures['messages.get'] = [404]
        self.sync(items, self.now)
        self.state.close()
        self.state = core.State(self.cfg)
        row = self.state.row('u')
        self.assertEqual(row['status'], 'importing')
        self.assertTrue(self.state.spool('u').exists())
        for n in range(26):
            http.add(f'z{n}', mail(), ['L1'])
        http.requests.clear()
        self.sync(items, self.now+121)
        self.assertEqual((self.state.row('u')['status'], http.imports), ('imported', 1))
        self.assertNotIn('messages.list', [op for op, _, _ in http.requests])

    def test_quiet_maildrop_releases_full_budget_for_a_slow_owned_copy_search(self):
        http = self.http()
        items = {'u': mail()}
        http.lose_import_reply = True
        self.sync(items, self.now)
        for n in range(15):
            http.add(f'z{n}', mail(body=f'same ID, different content {n}'))
        http.durations['messages.get'] = [10]*16
        self.sync(items, self.now+121)
        self.assertEqual((self.state.row('u')['status'], http.imports), ('imported', 1))

    def test_only_confirmed_candidate_absence_and_exact_empty_search_offer_resend(self):
        http = self.http()
        items = {'candidate': mail()}
        http.failures['messages.get'] = [404]
        self.sync(items, self.now)
        http.messages.clear()  # returned ID remains unavailable
        for uid, mid in [('foreign', 'foreign@example.org'), ('invalid', 'malformed')]:
            items[uid] = mail(mid)
            http.drop_import = True
            self.sync(items, self.now+120*len(items))
        http.add('other', mail('foreign@example.org', body='different contents'), ['TRASH'])
        for hours in (1, 8, 16):
            self.sync(items, self.now+hours*3600)
        with patch('time.time', return_value=self.now+24*3600):
            results = cli.requeue_blocked(self.cfg)['messages']
        self.assertEqual(len(results), 3)
        by_ref = {row['ref']: row for row in results}
        self.assertEqual(by_ref[core.digest(b'candidate')[:16]]['action'], 'prepared')
        self.assertTrue(all(by_ref[core.digest(uid)[:16]]['token'] is None for uid in (b'foreign', b'invalid')))
        self.assertEqual(http.imports, 1)

    def test_late_copy_after_operator_confirmation_preempts_the_next_post(self):
        http = self.http()
        items = {'u': mail()}
        http.drop_import = True
        self.sync(items, self.now)
        self.sync(items, self.now+121)
        later = self.now+121+6*3600
        with patch('time.time', return_value=later):
            candidate, = cli.requeue_blocked(self.cfg)['messages']
            cli.requeue_blocked(self.cfg, candidate['ref'], candidate['token'], apply=True)
        self.assertEqual(self.state.db.execute('SELECT from_status, to_status FROM requeue_history').fetchone()[:],
                         ('importing', 'prepared'))
        http.add('late', self.state.spool('u').read_bytes(), ['SPAM'])
        self.sync(items, later+121)
        self.assertEqual((self.state.row('u')['status'], self.state.row('u')['gmail_id'], http.imports), ('imported', 'late', 0))

    def test_interrupted_recapture_preserves_both_payloads_until_commit(self):
        raw = mail(mid=None) + b'end\r\n'
        old, mid, key = core.prepare(raw[:-5], self.cfg.identity, 'u')
        self.state.snapshot([(1, 'u', len(raw))], self.cfg, self.now)
        path = self.state.spool('u')
        path.write_bytes(old)
        self.state.update('u', status='prepared', sha=core.digest(old), marker=key, mid=mid,
                          fingerprint=core.fingerprint(old))
        update = self.state.update
        def crash(uid, **values):
            if 'prepared_size' in values:
                raise SystemExit('crash after replacing the active spool')
            update(uid, **values)
        with patch.object(self.state, 'update', side_effect=crash), self.assertRaises(SystemExit):
            core.sync(self.cfg, self.state, self.gmail, wire_source({'u': raw}), self.now)
        self.assertTrue(path.read_bytes().endswith(raw))
        self.assertEqual(path.with_suffix('.partial').read_bytes(), old)
        core.sync(self.cfg, self.state, self.gmail, wire_source({'u': raw}), self.now+121)
        self.assertEqual((self.state.row('u')['status'], len(self.gmail.imports)), ('imported', 1))

    def test_slow_recovery_search_leaves_new_mail_time_in_same_cycle(self):
        http = self.http()
        items = {'old': mail()}
        http.drop_import = True
        self.sync(items, self.now)
        for n in range(24):
            http.add(f'g{n}', mail(body=f'unrelated {n}'))
        http.durations['messages.get'] = [12]*24
        items['new'] = mail('new@example.org')
        self.sync(items, self.now+121)
        self.assertEqual(self.state.row('new')['status'], 'imported')
        self.assertEqual(self.state.row('old')['status'], 'importing')

    def test_new_retr_and_independent_top_in_preview_and_apply(self):
        raw = mail()
        items = {'u': raw}
        gmail = CleanupGmail()
        self.cfg.source_cleanup_enabled = True
        self.cfg.source_retention_days = 0
        pop = wire_source(items)
        altered = raw.replace(b'hello', b'other')
        self.assertNotEqual(raw, altered)
        with patch.object(pop, 'read_for_cleanup', return_value=(altered, False)), \
             patch.object(cli, 'PopSource', return_value=pop), patch.object(cli, 'Gmail', return_value=gmail), \
             patch('email2gmail.cleanup.Gmail', return_value=gmail), patch.object(cli, 'notify'), \
             patch('email2gmail.cli.time.time', return_value=self.now), patch('builtins.print'):
            cli.once(self.cfg)
        self.assertTrue(gmail.imports[0].endswith(raw))
        pop.p.quit.assert_not_called()
        for apply in (False, True):
            verification = wire_source(items)
            with patch.object(verification, 'read_for_cleanup', return_value=(altered, False)) as top:
                result = cleanup(self.cfg, self.state, apply=apply, source=verification, gmail=gmail, now=self.now+120)
            top.assert_called_once_with(1)
            self.assertEqual(result['eligible'], 0)
            verification.p.dele.assert_not_called()
            verification.p.quit.assert_not_called()

    def rollback(self, caps, items, *extra):
        pop = wire_source(items)
        pop.p._longcmd.return_value = b'+OK', caps, 0
        with patch('sys.argv', ['bridge', 'rollback-check', *extra]), \
             patch.object(cli.Config, 'load', return_value=self.cfg), patch.object(cli, 'PopSource', return_value=pop), \
             patch('time.time', return_value=self.now), redirect_stdout(StringIO()):
            rc = cli.main()
        pop.p.dele.assert_not_called()
        pop.p.quit.assert_not_called()
        pop.p._putcmd.assert_not_called()
        return rc

    def test_positive_expire_is_unsafe_even_with_old_messages(self):
        self.assertEqual(self.rollback([b'EXPIRE 15'], {}), 1)

    def test_unadvertised_retention_uses_old_same_account_imports_still_listed_at_recorded_size(self):
        items = {str(i): mail(mid=f'{i}@example.org') for i in range(4)}
        core.sync(self.cfg, self.state, self.gmail, Source(items), self.now)
        for uid in items:
            self.state.update(uid, delivered_at=self.now-31*86400)
        # Frozen pre-cutover database, with the legacy schema.
        legacy = self.cfg.state/'legacy'
        legacy.mkdir()
        (legacy/'collector-revision').write_text(core.LEGACY_QUIT_REVISION)
        with sqlite3.connect(legacy/'state.sqlite3') as db:
            self.state.db.backup(db)
            db.execute('ALTER TABLE messages DROP COLUMN prepared_size')
            db.execute("UPDATE messages SET delivered_at=? WHERE uid='3'", (self.now-86400,))
        flag = ('--legacy-state-dir', str(legacy))
        self.assertEqual(self.rollback([b'UIDL'], items, *flag), 0)
        self.assertEqual(self.rollback([b'EXPIRE 15'], items, *flag), 1)
        items['1'] += b'new bytes'
        self.assertEqual(self.rollback([b'UIDL'], items, *flag), 1)
        self.assertEqual(self.rollback([b'UIDL'], items), 1)

    def test_transient_failure_and_batch_limit_preserve_unprocessed_retry_uids(self):
        gmail = CleanupGmail()
        items = {uid: mail(f'{uid}@example.org') for uid in ('a', 'b')}
        core.sync(self.cfg, self.state, gmail, Source(items), self.now)
        self.cfg.max_messages = 1
        self.state.set('cleanup_retry_uids', list(items))
        later = self.now + 8*86400
        with patch.object(gmail, 'verify_account', side_effect=core.GmailError('gmail_http_503')), \
             self.assertRaises(core.GmailError):
            cleanup(self.cfg, self.state, apply=True, source=wire_source(items), gmail=gmail, now=later)
        self.state.close()
        self.state = core.State(self.cfg)
        self.assertEqual(set(self.state.get('cleanup_retry_uids')), set(items))
        with patch.object(gmail, 'current_labels', side_effect=core.GmailError('gmail_http_503')):
            cleanup(self.cfg, self.state, apply=True, source=wire_source(items), gmail=gmail, now=later+120)
        self.assertEqual(set(self.state.get('cleanup_retry_uids')), set(items))
        result = cleanup(self.cfg, self.state, apply=True, source=wire_source(items), gmail=gmail, now=later+240)
        self.assertEqual(result['deleted'], 1)
        self.assertEqual(len(self.state.get('cleanup_retry_uids')), 1)

    def test_repeated_short_collection_can_be_ignored_without_upload(self):
        raw = mail()
        for n in range(3):
            core.sync(self.cfg, self.state, self.gmail, wire_source({'u': raw}, bodies={'u': raw[:-10]+b'\r\n'}),
                      self.now+n*121)
        self.assertEqual(self.state.row('u')['status'], 'blocked')
        cli.ignore_message(self.cfg, core.digest(b'u')[:16])
        self.assertEqual((self.state.row('u')['status'], self.gmail.imports), ('ignored', []))

    def test_unsent_legacy_spool_survives_failed_recapture_then_full_retr_imports_once(self):
        raw = mail() + b'.final line\r\n'
        short = raw.removesuffix(b'.final line\r\n')
        old, mid, key = core.prepare(short, self.cfg.identity, 'u')
        self.state.snapshot([(1, 'u', len(raw))], self.cfg, self.now)
        self.state.spool('u').write_bytes(old)
        self.state.update('u', status='prepared', attempts=0, sha=core.digest(old), marker=key,
                          fingerprint=core.fingerprint(old), mid=mid)
        core.sync(self.cfg, self.state, self.gmail, wire_source({'u': raw}, bodies={'u': short}), self.now+121)
        self.assertEqual((self.state.spool('u').read_bytes(), self.gmail.imports), (old, []))
        core.sync(self.cfg, self.state, self.gmail, wire_source({'u': raw}), self.now+242)
        self.assertEqual(self.state.row('u')['status'], 'imported')
        self.assertEqual(len(self.gmail.imports), 1)
        self.assertTrue(self.gmail.imports[0].endswith(raw))
        self.assertEqual(self.state.spool('u').with_suffix('.partial').read_bytes(), old)

    def test_unlanded_import_requires_aged_empty_search_token_and_fresh_search_before_post(self):
        http = self.http()
        items = {'u': mail()}
        http.drop_import = True
        self.sync(items, self.now)
        self.sync(items, self.now+121)
        ref = core.digest(b'u')[:16]
        def preview(when):
            with patch('time.time', return_value=when):
                return [m['token'] for m in cli.requeue_blocked(self.cfg)['messages'] if m['token']]
        self.assertEqual(preview(self.now+122), [])
        later = self.now+121+6*3600
        token, = preview(later)
        with patch('time.time', return_value=later):
            with self.assertRaises(core.BridgeError):
                cli.requeue_blocked(self.cfg, ref, '0'*64, apply=True)
            http.add('late', self.state.spool('u').read_bytes(), ['TRASH'])
            with self.assertRaises(core.BridgeError):
                cli.requeue_blocked(self.cfg, ref, token, apply=True)
            self.assertEqual(self.state.row('u')['status'], 'importing')
            del http.messages['late']
            self.sync(items, later+121)
        # Rebuild the observation window if the late appearance invalidated it.
        later += 121+6*3600
        token, = preview(later)
        with patch('time.time', return_value=later):
            cli.requeue_blocked(self.cfg, ref, token, apply=True)
        self.assertEqual((self.state.row('u')['status'], http.imports), ('prepared', 0))
        http.requests.clear()
        self.sync(items, later+121)
        ops = [op for op, _, _ in http.requests]
        self.assertLess(ops.index('messages.list'), ops.index('messages.import'))
        self.assertEqual((self.state.row('u')['status'], http.imports), ('imported', 1))

    def test_deferred_503_leaves_collection_and_unrelated_deletion_turns(self):
        gmail = CleanupGmail()
        items = {uid: mail(f'{uid}@example.org') for uid in ('retry', 'good')}
        core.sync(self.cfg, self.state, gmail, Source(items), self.now)
        failing = self.state.row('retry')['gmail_id']
        self.state.set('cleanup_retry_uids', ['retry'])
        self.cfg.source_cleanup_enabled = True
        self.cfg.cleanup_interval_seconds = 86400
        start = self.now+8*86400
        def labels(gid):
            if gid == failing:
                raise core.GmailError('gmail_http_503')
            return ['INBOX']
        for n in range(5):
            items[f'new{n}'] = mail(f'new{n}@example.org')
            pop = wire_source(items, top=False)
            with patch.object(cli, 'PopSource', return_value=pop), patch.object(cli, 'Gmail', return_value=gmail), \
                 patch('email2gmail.cleanup.Gmail', return_value=gmail), patch.object(gmail, 'current_labels', labels), \
                 patch.object(cli, 'notify'), patch('time.time', return_value=start+120*n), patch('builtins.print'):
                cli.once(self.cfg)
            if pop.p.quit.called:
                for call in reversed(sorted(c.args[0] for c in pop.p.dele.call_args_list)):
                    del items[list(items)[call-1]]
        self.assertEqual(self.state.get('cleanup_retry_uids'), ['retry'])
        self.assertEqual(self.state.row('good')['cleanup_state'], 'confirmed')
        self.assertEqual(self.state.row('new4')['status'], 'imported')

    def test_partial_attempted_spool_cannot_authorize_a_resend(self):
        http = self.http()
        http.drop_import = True
        self.sync({'u': mail()}, self.now)
        row = self.state.row('u')
        self.state.update('u', size=row['size']+25, prepared_size=None)
        core.recover(self.cfg, self.state, core.Gmail(self.cfg), self.now+121)
        with patch('time.time', return_value=self.now+121+6*3600):
            self.assertIsNone(cli.requeue_blocked(self.cfg)['messages'][0]['token'])
        self.assertTrue(self.state.spool('u').exists())

    def test_round5_restored_archive_blocks_post_even_if_fingerprint_changed(self):
        http = self.http()
        items = {'u': mail()}
        http.drop_import = True
        self.sync(items, self.now)
        self.sync(items, self.now+120)
        later = self.now+120+6*3600
        with patch('time.time', return_value=later):
            entry, = cli.requeue_blocked(self.cfg)['messages']
            cli.requeue_blocked(self.cfg, entry['ref'], entry['token'], apply=True)
        http.add('archive', b'X-Archive: restored\r\n'+self.state.spool('u').read_bytes())
        self.sync(items, later+120)
        self.assertEqual((http.imports, self.state.row('u')['status']), (0, 'blocked'))
        self.assertTrue(self.state.spool('u').exists())

    def test_round5_own_copy_found_before_first_post_is_imported(self):
        http = self.http()
        raw = mail()
        payload, _, _ = core.prepare(raw, self.cfg.identity, 'u')
        http.add('archive', payload)
        self.sync({'u': raw}, self.now)
        row = self.state.row('u')
        self.assertEqual((row['status'], row['gmail_id'], http.imports), ('imported', 'archive', 0))
        self.assertEqual(row['delivered_at'], self.now)

    def test_round5_aged_prepared_gets_time_to_finish_with_continuous_arrivals(self):
        http = self.http()
        items = {'old': mail()}
        http.failures['messages.import'] = [429]
        self.sync(items, self.now)
        self.assertEqual(self.state.row('old')['status'], 'prepared')
        for n in range(1, 18):
            items[f'new{n}'] = mail(f'new{n}@example.org')
            http.durations['messages.list'] = [95]
            self.sync(items, self.now+120*n)
            if self.state.row('old')['status'] == 'imported':
                break
        self.assertEqual(self.state.row('old')['status'], 'imported')
        self.assertGreaterEqual(n, 15)
        self.assertEqual(self.state.row('new1')['status'], 'imported')

    def test_round5_mid_null_requires_operator_mailbox_flag_and_token_to_ignore(self):
        http = self.http()
        items = {'u': mail('work.1@[192.0.2.7]')}
        http.drop_import = True
        self.sync(items, self.now)
        self.assertIsNone(self.state.row('u')['mid'])
        stored = self.state.spool('u').read_bytes()
        entry, = cli.requeue_blocked(self.cfg, gmail_reviewed=True)['messages']
        self.assertEqual(entry['action'], 'ignored')
        with self.assertRaises(core.BridgeError):
            cli.requeue_blocked(self.cfg, entry['ref'], entry['token'], apply=True)
        with self.assertRaises(core.BridgeError):
            cli.requeue_blocked(self.cfg, entry['ref'], '0'*64, apply=True, gmail_reviewed=True)
        cli.requeue_blocked(self.cfg, entry['ref'], entry['token'], apply=True, gmail_reviewed=True)
        self.assertEqual((self.state.row('u')['status'], http.imports), ('ignored', 0))
        self.assertEqual(self.state.spool('u').read_bytes(), stored)
        self.assertEqual(self.state.db.execute('SELECT to_status FROM requeue_history').fetchone()[0], 'ignored')

    def test_round5_candidate_404_requeue_rechecks_id_before_post(self):
        http = self.http()
        items = {'u': mail()}
        http.failures['messages.get'] = [404]
        self.sync(items, self.now)
        gid = self.state.row('u')['candidate_id']
        original = http.messages.pop(gid)
        self.sync(items, self.now+120)
        later = self.now+120+6*3600
        with patch('time.time', return_value=later):
            entry, = cli.requeue_blocked(self.cfg)['messages']
            self.assertEqual(entry['action'], 'prepared')
            http.messages[gid] = original
            with self.assertRaises(core.BridgeError):
                cli.requeue_blocked(self.cfg, entry['ref'], entry['token'], apply=True)
            http.messages.pop(gid)
        self.sync(items, later+120)
        later += 120+6*3600
        with patch('time.time', return_value=later):
            entry, = cli.requeue_blocked(self.cfg)['messages']
            cli.requeue_blocked(self.cfg, entry['ref'], entry['token'], apply=True)
        http.messages[gid] = original
        http.requests.clear()
        self.sync(items, later+120)
        self.assertEqual((self.state.row('u')['gmail_id'], http.imports), (gid, 1))
        self.assertNotIn('messages.list', [op for op, _, _ in http.requests])

    def test_candidate_absent_at_apply_and_preflight_can_be_sent_once_after_review(self):
        http = self.http()
        items = {'u': mail()}
        http.failures['messages.get'] = [404]
        self.sync(items, self.now)
        gid = self.state.row('u')['candidate_id']
        del http.messages[gid]
        self.sync(items, self.now+120)
        later = self.now+120+6*3600
        with patch('time.time', return_value=later):
            entry, = cli.requeue_blocked(self.cfg)['messages']
            cli.requeue_blocked(self.cfg, entry['ref'], entry['token'], apply=True)
        http.requests.clear()
        self.sync(items, later+120)
        self.sync(items, later+240)
        sends = [op for op, _, _ in http.requests if op.startswith('messages.')]
        self.assertEqual(sends[:3], ['messages.get', 'messages.list', 'messages.import'])
        self.assertEqual((self.state.row('u')['status'], len(http.messages), sends.count('messages.import')),
                         ('imported', 1, 1))

    def test_persistent_mismatched_response_id_allows_only_reviewed_ignore(self):
        http = self.http()
        items = {'u': mail()}
        http.failures['messages.get'] = [404]
        self.sync(items, self.now)
        gid = self.state.row('u')['candidate_id']
        http.add(gid, mail('other@example.org'))
        self.sync(items, self.now+120)
        later = self.now+8*3600
        self.sync(items, later)
        with patch('time.time', return_value=later):
            self.assertIsNone(cli.requeue_blocked(self.cfg)['messages'][0]['token'])
            entry, = cli.requeue_blocked(self.cfg, gmail_reviewed=True)['messages']
            args = ['bridge', 'requeue', entry['ref'], '--gmail-reviewed', '--token', entry['token'], '--apply']
            with patch('sys.argv', args), patch.object(cli.Config, 'load', return_value=self.cfg), redirect_stdout(StringIO()):
                self.assertEqual(cli.main(), 0)
        row = self.state.row('u')
        self.assertEqual((row['status'], row['candidate_id'], http.imports), ('ignored', gid, 1))
        self.assertTrue(self.state.spool('u').exists())

    def test_unsearchable_first_import_holds_on_nonempty_label_then_can_recheck(self):
        http = self.http()
        http.add('prior', mail(), ['L1'])
        items = {'u': mail('work.1@[192.0.2.7]')}
        self.sync(items, self.now)
        self.assertEqual((self.state.row('u')['error'], http.imports), ('gmail_search_conflict', 0))
        with self.assertRaisesRegex(core.BridgeError, 'message_import_unresolved'):
            cli.ignore_message(self.cfg, core.digest(b'u')[:16])
        del http.messages['prior']
        entry, = cli.requeue_blocked(self.cfg)['messages']
        cli.requeue_blocked(self.cfg, entry['ref'], entry['token'], apply=True)
        self.sync(items, self.now+120)
        self.assertEqual((self.state.row('u')['status'], http.imports), ('imported', 1))

    def test_round5_attempted_short_prepared_is_blocked_with_both_copies_retained(self):
        http = self.http()
        raw = mail()
        http.failures['messages.import'] = [429]
        self.sync({'u': raw}, self.now)
        stored = self.state.spool('u').read_bytes()
        self.state.update('u', size=len(raw)+12, prepared_size=None)
        self.sync({'u': raw+b'tail in POP\n'}, self.now+120)
        self.assertEqual(self.state.row('u')['status'], 'blocked')
        self.assertEqual((http.imports, self.state.spool('u').read_bytes()), (0, stored))
        self.assertTrue(cli.ignore_message(self.cfg, core.digest(b'u')[:16])['ignored'])

    def test_round5_rollback_receipt_survives_cleanup_and_rechecks_full_capa(self):
        items = {str(n): mail(f'item{n}@example.org') for n in range(3)}
        core.sync(self.cfg, self.state, self.gmail, Source(items), self.now)
        with self.state.db:
            self.state.db.execute('UPDATE messages SET delivered_at=?', (self.now-31*86400,))
        backup = self.cfg.state/'backup'
        backup.mkdir()
        with sqlite3.connect(backup/'state.sqlite3') as db:
            self.state.db.backup(db)  # schema also used by a rolled-back legacy collector
        flag = ('--legacy-state-dir', str(backup), '--record')
        caps = [b'UIDL', b'LOGIN-DELAY 10', b'TOP', b'SASL LOGIN PLAIN']
        (backup/'collector-revision').write_text('0'*40)
        self.assertEqual(self.rollback(caps, items, *flag), 1)
        (backup/'collector-revision').write_text('5c9ccd56aa5dac3c790336f531885178e12f1572\n')
        self.assertEqual(self.rollback(caps, items, *flag), 0)
        receipt = self.cfg.state/'rollback-receipt.json'
        data = json.loads(receipt.read_bytes())
        self.assertEqual((data['matched'], data['collector_revision'], data['checked_at']),
                         (3, '5c9ccd56aa5dac3c790336f531885178e12f1572', self.now))
        self.assertCountEqual(data['capa'], [line.decode() for line in caps])
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.rollback(list(reversed(caps)), {}), 0)
        self.assertEqual(self.rollback([b'UIDL', b'LOGIN-DELAY 20', b'TOP', b'SASL LOGIN PLAIN'], {}), 1)
        self.assertEqual(self.rollback([*caps, b'EXPIRE 15'], {}), 1)
        self.assertEqual(self.rollback([*caps, b'EXPIRE NEVER'], {}), 0)
        with patch.object(self.cfg, 'pop_account', 'other@example.org'):
            self.assertEqual(self.rollback(caps, {}), 1)

    def test_round5_readme_describes_once_session_reuse(self):
        from pathlib import Path
        repo = Path(__file__).resolve().parents[1]
        ko = repo/'README.ko.md' if (repo/'README.ko.md').exists() else repo/'README.md'
        self.assertIn('RETR를 하지 않은', ko.read_text())
