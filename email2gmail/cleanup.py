"""Conservative source cleanup. Preview is the default; automation is opt-in."""
from __future__ import annotations

import contextlib
import time

from .core import BridgeError, Gmail, GmailError, PopSource, State, deletion_evidence_issue


def cleanup(cfg, state: State, *, apply=False, gmail=None, source=None, now=None):
    """Delete only aged source copies that match durable, non-expiring Gmail copies.

    Fresh POP UIDL + source body + Gmail body are all verified in one session.
    SPAM/TRASH are ineligible because Gmail can auto-expire those folders.
    TOP verifies candidates without RETR side effects where supported.
    QUIT commits DELE only when every RETR in the session was also staged.
    A lost QUIT reply stays pending and is reconciled from a fresh complete listing.
    """
    now = time.time() if now is None else now
    finished = False
    staging = False
    retry_uids = remaining = set()
    try:
        retry_uids = set(state.get('cleanup_retry_uids', [])) if apply else set()
        remaining = retry_uids.copy()
        # Only a scheduling hint survives a rolled-back transaction. POP numbers,
        # sizes, bodies, account, ledger ownership and labels are all rechecked.
        gmail = gmail or Gmail(cfg)
        gmail.verify_account()
        source = source or PopSource(cfg)
        listing = source.listing()
        available = {uid: (n, size) for n, uid, size in listing}
        retrieved = set()

        def read_source(number):
            data, used_retr = source.read_for_cleanup(number)
            if used_retr:
                retrieved.add(number)
            return data

        result = {'mode': 'apply' if apply else 'preview', 'retention_days': cfg.source_retention_days,
                  'eligible': 0, 'too_recent': 0, 'held_spam_trash': 0, 'mismatch': 0,
                  'absent': 0, 'deleted': 0, 'pending_commit': 0, 'gmail_missing': 0,
                  'gmail_unavailable': 0, 'deferred': 0, 'pop_commit_deferred': 0, 'checked': 0,
                  'pending_resolved': 0, 'pending_unresolved': 0, 'held_header_ambiguous': 0}
        result['held_source_issue'] = 0

        def hold(uid, issue, delay=3600):
            if apply:
                unavailable = issue in ('gmail_unavailable', 'gmail_missing')
                if unavailable and uid in retry_uids:
                    delay = 600
                state.update(uid, cleanup_issue=issue, cleanup_next_try=now+delay)
                if not unavailable:
                    remaining.discard(uid)

        def gmail_failure(uid, exc):
            missing = str(exc) == 'gmail_http_404'
            key = 'gmail_missing' if missing else 'gmail_unavailable'
            result[key] += 1
            hold(uid, key, 86400 if missing else 3600)

        candidates = []
        rows = state.db.execute("SELECT * FROM messages WHERE status='imported' AND gmail_id IS NOT NULL ORDER BY cleanup_next_try, rowid").fetchall()
        # While a deferred UID backs off, other due candidates get ordinary cleanup turns.
        due_retries = {r['uid'] for r in rows if r['uid'] in retry_uids and r['cleanup_next_try'] <= now}
        remaining.intersection_update(r['uid'] for r in rows)
        for row in rows:
            uid = row['uid']
            if due_retries and uid not in due_retries:
                continue
            if row['cleanup_state'] == 'pending' and uid in available:
                # Same UIDL and size in a new session proves the earlier DELE was not
                # committed.  A size change or source incident may be UIDL reuse after
                # a committed delete, so that stays pending (and alerting).
                if apply and available[uid][1] == row['size'] and row['source_issue'] is None:
                    state.resolve_unconfirmed_delete(row, now)
                    result['pending_resolved'] += 1
                else:
                    result['pending_unresolved'] += 1
            if row['source_issue'] is not None:
                remaining.discard(uid)
                result['held_source_issue'] += 1
                continue
            if uid not in available:
                result['absent'] += 1
                if apply and row['cleanup_state'] == 'pending':
                    state.update(uid, cleanup_state='confirmed_absent', source_deleted_at=now)
                remaining.discard(uid)
                continue
            if row['source_deleted_at'] is not None or not row['present']:
                remaining.discard(uid)
                result['held_source_issue'] += 1
                continue
            if row['delivered_at'] is None or now-row['delivered_at'] < cfg.source_retention_days*86400:
                remaining.discard(uid)
                result['too_recent'] += 1
                continue
            if apply and row['cleanup_next_try'] > now:
                result['deferred'] += 1
                continue
            if result['checked'] >= cfg.max_messages:
                break
            result['checked'] += 1
            n, size = available[uid]
            if uid in retry_uids:
                state.update(uid, cleanup_next_try=now+600)  # also covers interrupted POP verification
            try:
                # Cheap metadata check avoids downloading bodies for known spam/trash.
                if {'SPAM', 'TRASH'} & set(gmail.current_labels(row['gmail_id'])):
                    result['held_spam_trash'] += 1
                    hold(uid, 'spam_trash')
                    continue
                remote, labels = gmail.raw_with_labels(row['gmail_id'])
            except GmailError as exc:
                gmail_failure(uid, exc)
                continue
            if {'SPAM', 'TRASH'} & set(labels):
                result['held_spam_trash'] += 1
                hold(uid, 'spam_trash')
                continue
            # Check mapping immediately before reading, never rely on a prior session's number.
            if source.uid_at(n) != uid:
                raise BridgeError('cleanup_uidl_changed')
            issue = deletion_evidence_issue(cfg, state, row, size, read_source(n), remote)
            if issue:
                key = 'held_header_ambiguous' if issue == 'header_boundary_ambiguous' else 'mismatch'
                result[key] += 1
                hold(uid, issue, 86400)
                continue
            candidates.append((n, uid))
        result['eligible'] = len(candidates)
        if not candidates:
            return result
        staged = {}
        staging = apply
        try:
            for number, uid in sorted(candidates, reverse=True):
                # The session stays open throughout verification and staging.
                if source.uid_at(number) != uid:
                    raise BridgeError('cleanup_uidl_changed')
                try:
                    latest_labels = gmail.current_labels(state.row(uid)['gmail_id'])
                except GmailError as exc:
                    gmail_failure(uid, exc)
                    result['eligible'] -= 1
                    continue
                if {'SPAM', 'TRASH'} & set(latest_labels):
                    result['held_spam_trash'] += 1
                    result['eligible'] -= 1
                    hold(uid, 'spam_trash')
                    continue
                if apply:
                    staged[number] = state.row(uid)
                    state.update(uid, cleanup_state='pending', cleanup_issue=None)
                    source.delete(number)
            if not staged:
                return result
            if retrieved.difference(staged):
                # No QUIT was sent. A successful disconnect rolls back DELE
                # and prevents implicit deletion of held RETR messages.
                source.abort_deletions()
                finished = True
                for previous in staged.values():
                    state.update(previous['uid'], cleanup_state=previous['cleanup_state'],
                                 cleanup_issue=previous['cleanup_issue'])
                remaining.update(row['uid'] for row in staged.values())
                result['pop_commit_deferred'] = len(staged)
                result['deferred'] += len(staged)
                result['eligible'] = 0
                return result
            source.commit_deletions()
            finished = True
        except Exception:
            if not staging:
                raise
            # Without a positive QUIT reply the result is unknown; never claim success.
            finished = True
            with contextlib.suppress(Exception):
                source.abort_deletions()
            result['pending_commit'] = len(staged)
            raise BridgeError('cleanup_commit_unconfirmed') from None
        for previous in staged.values():
            uid = previous['uid']
            state.update(uid, cleanup_state='confirmed', source_deleted_at=now, present=0, cleanup_issue=None)
            remaining.discard(uid)
        result['deleted'] = len(staged)
        state.set('last_cleanup_ok', now)
        return result
    finally:
        if source is not None and not finished:
            with contextlib.suppress(Exception):
                source.abort_deletions()
        if remaining != retry_uids:
            state.set('cleanup_retry_uids', sorted(remaining))
