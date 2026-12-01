from __future__ import annotations

import base64
import contextlib
import dataclasses
import email.policy
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime
import fcntl
import hashlib
import http.client
import itertools
import json
import os
from pathlib import Path
import poplib
import re
import secrets
import shlex
import signal
import sqlite3
import ssl
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import warnings


class BridgeError(Exception):
    """Only static, non-sensitive codes belong in this exception."""


class GmailError(BridgeError):
    def __init__(self, code: str, rejected: bool = False, *, unsent: bool = False):
        super().__init__(code)
        self.rejected = rejected or unsent
        self.unsent = unsent


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_secrets(path: Path, keys: set[str]) -> dict[str, str]:
    """Read selected keys only, without evaluating shell or expanding values.

    Supports KEY=value and KEY: value lines.
    Unquoted # is literal unless preceded by whitespace.
    """
    result = {}
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        m = re.match(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[=:]\s*(.*)$', line)
        if not m or m[1] not in keys:
            continue
        value = m[2].strip()
        if value.startswith(('"', "'")):
            parts = shlex.split(value, comments=True)
            if len(parts) != 1:
                raise BridgeError('invalid_secret_format')
            value = parts[0]
        else:
            value = re.split(r'\s+#', value, maxsplit=1)[0].rstrip()
        result[m[1]] = value
    for key in keys:
        if os.environ.get(key):
            result[key] = os.environ[key]
    if any(not result.get(k) for k in keys):
        raise BridgeError('missing_credentials')
    return result


POP_USER_KEY = 'EMAIL2GMAIL_POP_USER'
POP_PASSWORD_KEY = 'EMAIL2GMAIL_POP_PASSWORD'
DEFAULT_GMAIL_CREDENTIALS_FILE = '~/.config/email2gmail/gmail-oauth.json'


@dataclasses.dataclass
class Config:
    gmail_account: str
    pop_account: str
    pop_host: str
    telegram_chat_id: str
    pop_port: int = 995
    credentials_file: str = '~/.config/email2gmail/secrets.env'
    telegram_file: str = '~/.config/email2gmail/secrets.env'
    state_dir: str = '~/.local/state/email2gmail/runtime'
    gmail_credentials_file: str = DEFAULT_GMAIL_CREDENTIALS_FILE
    gmail_label: str = 'Email2Gmail'
    initial_days: int = 30  # -1 = all, 0 = only future UIDLs
    max_messages: int = 25
    max_message_bytes: int = 150_000_000
    network_timeout: int = 30
    gmail_timeout: int = 120
    summary_seconds: int = 1800
    heartbeat_seconds: int = 21600
    stale_seconds: int = 900
    source_cleanup_enabled: bool = False
    source_retention_days: int = 7
    cleanup_interval_seconds: int = 3600

    @classmethod
    def load(cls, path: Path) -> Config:
        try:
            values = tomllib.loads(path.read_text())
            if 'gws_bin' in values:
                values.pop('gws_bin')
                warnings.warn('gws_bin is deprecated and ignored. Remove it from config.toml.', stacklevel=1)
            cfg = cls(**values)
            if not isinstance(cfg.gmail_credentials_file, str) or not cfg.gmail_credentials_file.strip():
                raise ValueError()
            if cfg.initial_days < -1 or cfg.max_messages < 1 or cfg.network_timeout < 1 or cfg.source_retention_days < 0:
                raise ValueError()
            if type(cfg.source_cleanup_enabled) is not bool or type(cfg.source_retention_days) is not int or cfg.cleanup_interval_seconds < 60:
                raise ValueError()
            # Numeric chat ID as a string: rejects unquoted TOML integers and @names.
            if type(cfg.telegram_chat_id) is not str or not re.fullmatch(r'-?[0-9]+', cfg.telegram_chat_id):
                raise ValueError()
            if not cfg.pop_host or type(cfg.pop_host) is not str:
                raise ValueError()
            return cfg
        except (TypeError, ValueError):
            raise BridgeError('invalid_config') from None

    @property
    def state(self) -> Path:
        return Path(self.state_dir).expanduser()

    @property
    def identity(self) -> str:
        return digest(json.dumps([self.pop_host, self.pop_port, self.pop_account.lower(),
                                  self.gmail_account.lower()]).encode())


def atomic_write(path: Path, data: bytes, *, replace=True, before_publish=None):
    fd, name = tempfile.mkstemp(prefix='.tmp-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if before_publish is not None:
            before_publish()
        if replace:
            os.replace(name, path)
        else:
            os.link(name, path)  # Atomic publish that preserves a concurrently created destination.
        d = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(d)
        finally:
            os.close(d)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


@contextlib.contextmanager
def lock(path: Path):
    with path.open('a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BridgeError('already_running') from None
        yield


class State:
    INVALID_IMPORTED_ID = "status='imported' AND NOT valid_gmail_id(gmail_id)"

    def __init__(self, cfg: Config, readonly=False):
        if readonly:
            self.root = cfg.state
            self.db = sqlite3.connect((cfg.state/'state.sqlite3').resolve().as_uri()+'?mode=ro', uri=True)
            self.db.row_factory = sqlite3.Row
            self.db.create_function('valid_gmail_id', 1, valid_message_id, deterministic=True)
            if self.get('identity') != cfg.identity:
                self.db.close()
                raise BridgeError('state_account_mismatch')
            return
        cfg.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(cfg.state, 0o700)
        (cfg.state / 'spool').mkdir(exist_ok=True, mode=0o700)
        self.root = cfg.state
        self.db = sqlite3.connect(cfg.state / 'state.sqlite3')
        self.db.row_factory = sqlite3.Row
        self.db.create_function('valid_gmail_id', 1, valid_message_id, deterministic=True)
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS messages(
            uid TEXT PRIMARY KEY, size INTEGER NOT NULL, initial INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'new', sha TEXT, fingerprint TEXT, mid TEXT,
            marker TEXT, gmail_id TEXT, error TEXT, attempts INTEGER NOT NULL DEFAULT 0,
            next_try REAL NOT NULL DEFAULT 0, delivered_at REAL, present INTEGER NOT NULL DEFAULT 1
          );
          CREATE TABLE IF NOT EXISTS requeue_history(
            token TEXT PRIMARY KEY, uid TEXT NOT NULL, from_status TEXT NOT NULL, from_error TEXT,
            attempts INTEGER NOT NULL, to_status TEXT NOT NULL, requeued_at REAL NOT NULL
          );
          CREATE TRIGGER IF NOT EXISTS requeue_history_no_update
            BEFORE UPDATE ON requeue_history BEGIN SELECT RAISE(ABORT, 'immutable_requeue_history'); END;
          CREATE TRIGGER IF NOT EXISTS requeue_history_no_delete
            BEFORE DELETE ON requeue_history BEGIN SELECT RAISE(ABORT, 'immutable_requeue_history'); END;
          CREATE TABLE IF NOT EXISTS cleanup_unconfirmed_resolutions(
            uid TEXT NOT NULL, gmail_id TEXT, fingerprint TEXT, size INTEGER NOT NULL,
            resolution TEXT NOT NULL, resolved_at REAL NOT NULL
          );
          CREATE TRIGGER IF NOT EXISTS cleanup_unconfirmed_resolutions_no_update
            BEFORE UPDATE ON cleanup_unconfirmed_resolutions BEGIN SELECT RAISE(ABORT, 'immutable_cleanup_history'); END;
          CREATE TRIGGER IF NOT EXISTS cleanup_unconfirmed_resolutions_no_delete
            BEFORE DELETE ON cleanup_unconfirmed_resolutions BEGIN SELECT RAISE(ABORT, 'immutable_cleanup_history'); END;
        ''')
        old = self.get('identity')
        if old and old != cfg.identity:
            self.db.close()
            raise BridgeError('state_account_mismatch')
        self.db.execute("CREATE INDEX IF NOT EXISTS imported_gmail_ids ON messages(gmail_id) WHERE status='imported'")
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(messages)')}
        for name, kind in [('candidate_id', 'TEXT'), ('empty_since', 'REAL'), ('priority_at', 'REAL'),
                           ('size_mismatches', 'INTEGER NOT NULL DEFAULT 0'), ('prepared_size', 'INTEGER'), ('cleanup_state', 'TEXT'), ('source_deleted_at', 'REAL'),
                           ('cleanup_issue', 'TEXT'), ('cleanup_next_try', 'REAL NOT NULL DEFAULT 0'), ('source_issue', 'TEXT')]:
            if name not in columns:
                self.db.execute(f'ALTER TABLE messages ADD COLUMN {name} {kind}')
        self.db.commit()
        self.set('identity', cfg.identity)

    def close(self):
        self.db.close()

    def get(self, key, default=None):
        row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', (key, json.dumps(value)))

    def set_many(self, values):
        """Record several meta keys in one transaction (all or nothing)."""
        with self.db:
            self.db.executemany('INSERT OR REPLACE INTO meta VALUES(?,?)',
                                [(k, json.dumps(v)) for k, v in values.items()])

    def update(self, uid, **values):
        with self.db:
            self.db.execute('UPDATE messages SET '+', '.join(k+'=?' for k in values)+' WHERE uid=?',
                            (*values.values(), uid))

    def row(self, uid):
        return self.db.execute('SELECT * FROM messages WHERE uid=?', (uid,)).fetchone()

    def has_table(self, name):
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None

    def snapshot(self, listing, cfg, now):
        first = self.get('initial_cutoff') is None
        if first:
            # Transactionally seal the entire initial set before any deliveries.
            with self.db:
                self.db.execute('INSERT INTO meta VALUES(?,?)', ('initial_cutoff', json.dumps(now-cfg.initial_days*86400)))
                self.db.execute('INSERT INTO meta VALUES(?,?)', ('initial_days', json.dumps(cfg.initial_days)))
                self.db.executemany('INSERT INTO messages(uid,size,initial,status) VALUES(?,?,1,?)',
                                    [(u, z, 'skipped' if cfg.initial_days == 0 else 'new') for _, u, z in listing])
        else:
            with self.db:
                for _, uid, size in listing:
                    row = self.row(uid)
                    if row is None:
                        self.db.execute('INSERT INTO messages(uid,size,initial) VALUES(?,?,0)', (uid, size))
                    elif row['size'] != size or not row['present']:
                        # Never silently discard a reused UIDL. Human recovery retains prior evidence.
                        self.db.execute(
                            "UPDATE messages SET source_issue='uidl_reappeared_or_changed', "
                            "status=CASE WHEN status IN ('new','skipped') OR (status='ignored' AND size!=?) "
                            "THEN 'blocked' ELSE status END, size=? WHERE uid=?", (size, size, uid))
                self.db.execute('UPDATE messages SET present=0')
                self.db.executemany('UPDATE messages SET present=1 WHERE uid=?', [(u,) for _, u, _ in listing])
        self.set('source_count', len(listing))

    def spool(self, uid):
        return self.root / 'spool' / (digest(uid.encode())+'.eml')

    def counts(self):
        return dict(self.db.execute('SELECT status, count(*) FROM messages GROUP BY status'))

    def invalid_import_id_count(self):
        return self.db.execute(f'SELECT count(*) FROM messages WHERE {self.INVALID_IMPORTED_ID}').fetchone()[0]

    def shared_import_id_rows(self):
        return self.db.execute("""
            SELECT coalesce(sum(n), 0) FROM (
              SELECT count(*) n FROM messages WHERE status='imported' AND valid_gmail_id(gmail_id)
              GROUP BY gmail_id HAVING count(*)>1
            )""").fetchone()[0]

    def other_import_owner(self, uid, gid):
        return self.db.execute("SELECT 1 FROM messages WHERE status='imported' AND gmail_id=? AND uid!=? LIMIT 1",
                               (gid, uid)).fetchone() is not None

    def record_import_id(self, uid, gid, **values):
        # All writers hold sync.lock. Legacy conflicting claims stay visible in health.
        if not valid_message_id(gid):
            raise GmailError('gmail_missing_import_id')
        if self.other_import_owner(uid, gid):
            raise GmailError('gmail_id_conflict')
        self.update(uid, gmail_id=gid, **values)

    def unresolved_count(self):
        return self.db.execute(
            "SELECT count(*) FROM messages WHERE status!='ignored' "
            'AND (error IS NOT NULL OR source_issue IS NOT NULL)').fetchone()[0]

    # Only clean completion may lose its leftover spool.  Everything else may need
    # the payload for recovery: errors, source incidents, any cleanup issue
    # (gmail_missing, fingerprint_mismatch, gmail_unavailable, spam_trash, ...),
    # a delete that is pending or only reconciled by absence, a source that
    # vanished without our confirmed delete, and an unconfirmed-delete history.
    PRUNABLE_SPOOL = """
      SELECT m.uid, m.gmail_id, m.status FROM messages m
      WHERE m.status IN ('imported','existing') AND m.gmail_id IS NOT NULL
        AND m.error IS NULL AND m.source_issue IS NULL AND m.cleanup_issue IS NULL
        AND ((m.present=1 AND m.cleanup_state IS NULL AND m.source_deleted_at IS NULL)
             OR (m.cleanup_state='confirmed' AND m.source_deleted_at IS NOT NULL))
        AND NOT EXISTS (SELECT 1 FROM cleanup_unconfirmed_resolutions r WHERE r.uid=m.uid)"""

    def prune_delivered_spool(self):
        """Remove leftover spool files of cleanly delivered rows only (see PRUNABLE_SPOOL).

        A crash between the imported/existing commit and the unlink leaves mail
        content behind.  Unknown files and temp files are never touched.
        """
        files = {p.name for p in (self.root/'spool').glob('*.eml')}
        if not files:
            return 0
        removed = 0
        for row in self.db.execute(self.PRUNABLE_SPOOL).fetchall():
            path = self.spool(row['uid'])
            if (path.name in files and valid_message_id(row['gmail_id'])
                    and (row['status'] != 'imported' or not self.other_import_owner(row['uid'], row['gmail_id']))):
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def resolve_unconfirmed_delete(self, row, now):
        """A fresh POP session still lists this exact UIDL and size: the earlier
        DELE was never committed.  Keep an immutable record of the attempt and
        return the row to normal re-verification."""
        with self.db:
            self.db.execute('INSERT INTO cleanup_unconfirmed_resolutions VALUES(?,?,?,?,?,?)',
                            (row['uid'], row['gmail_id'], row['fingerprint'], row['size'],
                             'source_present_after_unconfirmed_delete', now))
            self.db.execute("UPDATE messages SET cleanup_state=NULL WHERE uid=? AND cleanup_state='pending'",
                            (row['uid'],))


def parse_pop_listing(list_lines, uidl_lines):
    """A complete one-to-one mapping for this transaction, including the empty maildrop."""
    def numbered(pairs):
        entries = {}
        for number, value in pairs:
            if not number.isdigit():
                raise ValueError()
            number = int(number)
            if number < 1 or number in entries:
                raise ValueError()
            entries[number] = value
        return entries

    try:
        # RFC 1939 permits additional text after the LIST size, but not after a UIDL.
        sizes = numbered(line.split(maxsplit=2)[:2] for line in list_lines)
        uids = numbered(line.split() for line in uidl_lines)
        if sizes.keys() != uids.keys() or len(set(uids.values())) != len(uids):
            raise ValueError()
        if any(not size.isdigit() for size in sizes.values()):
            raise ValueError()
        return [(n, uid.decode('ascii'), int(sizes[n])) for n, uid in uids.items()]
    except ValueError:
        raise BridgeError('inconsistent_pop_listing') from None


def pop_size_matches(raw, size):
    return len(raw) == size


# Audited legacy collector whose ordinary collection sends RETR followed by QUIT.
LEGACY_QUIT_REVISION = '5c9ccd56aa5dac3c790336f531885178e12f1572'


class PopSource:
    def __init__(self, cfg):
        secrets = read_secrets(Path(cfg.credentials_file).expanduser(), {POP_USER_KEY, POP_PASSWORD_KEY})
        if secrets[POP_USER_KEY].lower() != cfg.pop_account.lower():
            raise BridgeError('pop_account_mismatch')
        self.max_bytes = cfg.max_message_bytes
        self._top_rejected = False
        self.p = poplib.POP3_SSL(cfg.pop_host, cfg.pop_port, timeout=cfg.network_timeout,
                                 context=ssl.create_default_context())
        try:
            self.p.user(secrets[POP_USER_KEY])
            self.p.pass_(secrets[POP_PASSWORD_KEY])
        except Exception:
            self.p.close()
            raise BridgeError('pop_login_failed') from None

    def uid_at(self, number):
        fields = self.p.uidl(number).split()
        if len(fields) != 3 or fields[0] != b'+OK' or not fields[1].isdigit() or int(fields[1]) != number:
            raise BridgeError('inconsistent_pop_listing')
        return fields[2].decode('ascii')

    def delete(self, number):
        self.p.dele(number)

    def commit_deletions(self):
        self.p.quit()

    def abort_deletions(self):
        self.close()

    def close(self):
        # Only commit_deletions may enter UPDATE. EXPIRE 0 can make RETR
        # an implicit DELE when the client sends QUIT.
        self.p.close()

    def listing(self):
        return parse_pop_listing(self.p.list()[1], self.p.uidl()[1])

    def check_legacy_rollback(self, cfg, legacy_dir=None, *, record=False):
        # PASS has completed. Keep duplicate CAPA tags visible instead of using poplib.capa().
        try:
            lines = self.p._longcmd('CAPA')[1]
        except poplib.error_proto:
            raise BridgeError('rollback_retention_unknown') from None
        capa = sorted(line.decode('ascii') for line in lines)
        policies = [parts[1:] for parts in map(bytes.split, lines) if parts and parts[0].upper() == b'EXPIRE']
        receipt = cfg.state/'rollback-receipt.json'
        if policies:
            if len(policies) != 1 or len(policies[0]) != 1:
                raise BridgeError('rollback_retention_unknown')
            if policies[0][0].upper() != b'NEVER':
                raise BridgeError('rollback_unsafe_expire')
            evidence = {'basis': 'expire_never', 'matched': 0}
        elif not record and receipt.is_file():
            saved = json.loads(receipt.read_bytes())
            if (saved.get('identity') == cfg.identity and saved.get('capa') == capa
                    and saved.get('collector_revision') == LEGACY_QUIT_REVISION
                    and saved.get('basis') == 'legacy_retained_uids' and type(saved.get('matched')) is int
                    and saved['matched'] >= 3 and isinstance(saved.get('checked_at'), (float, int))
                    and saved['checked_at'] > 0):
                return {'basis': 'cutover_receipt', 'matched': saved['matched']}
        if record or not policies:
            if legacy_dir is None:
                raise BridgeError('rollback_legacy_evidence_required')
            try:
                revision = (legacy_dir/'collector-revision').read_text(encoding='ascii').strip()
            except (OSError, UnicodeError):
                raise BridgeError('rollback_legacy_revision_required') from None
            if not re.fullmatch('[0-9a-f]{40}', revision) or (not policies and revision != LEGACY_QUIT_REVISION):
                raise BridgeError('rollback_legacy_revision_unknown')
        if not policies:
            with contextlib.closing(State(dataclasses.replace(cfg, state_dir=legacy_dir), readonly=True)) as legacy:
                sizes = {uid: size for _, uid, size in self.listing()}
                rows = legacy.db.execute("""SELECT uid, size FROM messages WHERE status='imported' AND attempts>0
                    AND valid_gmail_id(gmail_id) AND present=1 AND source_issue IS NULL AND cleanup_state IS NULL
                    AND source_deleted_at IS NULL AND delivered_at>0 AND delivered_at<=?""", (time.time()-30*86400,))
                matches = sum(sizes.get(uid) == size for uid, size in rows)
            if matches < 3:
                raise BridgeError('rollback_insufficient_retention_evidence')
            evidence = {'basis': 'legacy_retained_uids', 'matched': matches}
        if record:
            data = dict(evidence, checked_at=time.time(), identity=cfg.identity, capa=capa, collector_revision=revision)
            atomic_write(receipt, json.dumps(data).encode())
        return evidence

    def retrieve(self, number):
        # poplib.retr caps each line at 2048 bytes, but real HTML mail exceeds that.
        # Bound the entire response instead, preserving POP dot unstuffing and CRLF.
        self.p._putcmd('RETR %s' % number)
        self.p._getresp()
        return self._read_message()

    def read_for_cleanup(self, number):
        """Read the full message and report whether RETR can affect UPDATE."""
        if not self._top_rejected:
            # Each body line takes at least one wire byte, so this count
            # cannot truncate any message that fits the byte budget.
            self.p._putcmd(f'TOP {number} {self.max_bytes}')
            try:
                self.p._getresp()
            except poplib.error_proto as exc:
                reply = exc.args[0] if exc.args else None
                if not isinstance(reply, bytes) or reply.split(b' ', 1)[0] != b'-ERR':
                    raise
                self._top_rejected = True
            else:
                return self._read_message(), False
        return self.retrieve(number), True

    def _read_message(self):
        data = bytearray()
        while True:
            line = self.p.file.readline(self.max_bytes-len(data)+4)
            if not line:
                raise BridgeError('pop_unexpected_eof')
            if line in (b'.\r\n', b'.\n'):
                return bytes(data)
            if not line.endswith(b'\n'):
                raise BridgeError('message_too_large')
            line = line.removesuffix(b'\n').removesuffix(b'\r')
            if line.startswith(b'..'):
                line = line[1:]
            data.extend(line+b'\r\n')
            if len(data) > self.max_bytes:
                raise BridgeError('message_too_large')


def headers(raw):
    return BytesHeaderParser(policy=email.policy.default).parsebytes(raw)


def message_date(raw):
    try:
        d = parsedate_to_datetime(str(headers(raw).get('Date', '')))
        return d.timestamp() if d.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def message_id(raw):
    mids = headers(raw).get_all('Message-ID', [])
    if len(mids) == 1:
        m = re.fullmatch(r'\s*<([A-Za-z0-9.!#$%&\x27*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+)>\s*', str(mids[0]))
        if m:
            return m[1]
    return None


def fingerprint(raw):
    """Transport headers may change at Gmail; MIME/body bytes must match.

    CRLF canonicalization is solely for comparison, never for upload rewriting.
    """
    normalized = raw.replace(b'\r\n', b'\n')
    h = headers(raw)
    transport = {'received', 'return-path', 'delivered-to', 'authentication-results',
                 'received-spf', 'x-email2gmail-key', 'x-received', 'x-forwarded-encrypted'}
    try:
        items = list(h.items())
    except (OverflowError, ValueError):
        items = list(BytesHeaderParser(policy=email.policy.compat32).parsebytes(raw).items())
    stable = sorted((k.lower(), str(v)) for k, v in items
                    if k.lower() not in transport and not k.lower().startswith(('x-google-', 'x-gm-')))
    body = normalized.partition(b'\n\n')[2]
    return digest(json.dumps(stable, ensure_ascii=False).encode() + b'\0' + body)


# A header line the stdlib parser accepts: "name:" (no space before the colon) or a
# folded continuation.  Anything else ends the parsed header block early.
_HEADER_LINE = re.compile(rb'[\x21-\x39\x3b-\x7e]+:|[ \t]')
# Control bytes other than TAB/LF, searched after CRLF->LF, so every CR left is a
# lone CR.  The parser treats a lone CR as a line break while fingerprint() splits
# only on LF, so any of these in the header region can hide header bytes.
_HEADER_CONTROL = re.compile(rb'[\x00-\x08\x0b-\x1f\x7f]')
# Cleanup holds that keep the source safely and need no operator alert.
RETAINED_HOLDS = frozenset({'spam_trash', 'header_boundary_ambiguous'})


def header_boundary_ambiguous(raw):
    """True when bytes before the first blank line could escape fingerprint().

    fingerprint() covers parsed headers plus the bytes after the first blank
    line; a line the parser rejects ends its header block, and a line break the
    parser sees but fingerprint() does not (lone CR) splits it differently.
    Besides the line grammar, the number of header fields must match what the
    parser reports, so an unforeseen interpretation difference is also held.
    Such mail is never auto-deleted.
    """
    head = raw.replace(b'\r\n', b'\n').partition(b'\n\n')[0]
    if _HEADER_CONTROL.search(head):
        return True
    lines = [line for line in head.split(b'\n') if line]
    if any(not _HEADER_LINE.match(line) for line in lines):
        return True
    fields = sum(1 for line in lines if line[:1] not in (b' ', b'\t'))
    try:
        try:
            parsed = len(list(headers(raw).items()))
        except (OverflowError, ValueError):
            parsed = len(BytesHeaderParser(policy=email.policy.compat32).parsebytes(raw).items())
    except Exception:
        return True
    return parsed != fields


def source_marker(raw, identity, uid):
    return digest((identity+'\0'+uid+'\0'+digest(raw)).encode())


def prepare(raw, identity, uid):
    # Preserve all original bytes, adding only trace and (if absent/invalid) identity headers.
    marker = source_marker(raw, identity, uid)
    mid = message_id(raw)
    prefix = f'X-Email2Gmail-Key: {marker}\r\n'.encode()
    if not mid:
        # Invalid/duplicate existing Message-ID headers stay untouched; reconciliation uses marker fallback scan.
        if not headers(raw).get_all('Message-ID'):
            mid = f'{digest(identity.encode()+raw)}@email2gmail.invalid'
            prefix += f'Message-ID: <{mid}>\r\n'.encode()
    return prefix+raw, mid, marker


def copy_match_kind(row, remote):
    """Only the first top-level bridge header identifies the owner of matching content."""
    if fingerprint(remote) != row['fingerprint']:
        return None
    markers = headers(remote).get_all('X-Email2Gmail-Key', [])
    return 'own' if markers and str(markers[0]) == row['marker'] else 'matching'


def source_content_issue(cfg, row, size, original):
    if not pop_size_matches(original, size):
        return 'pop_size_mismatch'
    if header_boundary_ambiguous(original):
        return 'header_boundary_ambiguous'
    payload, _, marker = prepare(original, cfg.identity, row['uid'])
    if row['size'] != size or row['marker'] != marker or row['fingerprint'] != fingerprint(payload):
        return 'fingerprint_mismatch'
    return None


def deletion_evidence_issue(cfg, state, row, size, original, remote):
    """Content and ownership proof for a listed UID; the POP transaction checks labels and commits."""
    issue = source_content_issue(cfg, row, size, original)
    if issue:
        return issue
    if header_boundary_ambiguous(remote):
        return 'header_boundary_ambiguous'
    if copy_match_kind(row, remote) != 'own':
        return 'fingerprint_mismatch'
    if not valid_message_id(row['gmail_id']):
        return 'gmail_missing_import_id'
    if state.other_import_owner(row['uid'], row['gmail_id']):
        return 'gmail_id_conflict'
    return None


GOOGLE_TOKEN_URL = 'https://oauth2.googleapis.com/token'
GMAIL_API_ROOT = 'https://gmail.googleapis.com'
IMPORT_MIN_SECONDS = 30


class _NoGoogleRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _GoogleDeadlineExceeded(Exception):
    # socket.create_connection catches OSError and tries another address.
    # A wall-clock timeout must escape that loop.
    pass


class _GoogleConnectError(OSError):
    """Connection failed before any Gmail or OAuth request could be sent."""

    def __init__(self, code):
        super().__init__()
        self.code = code


class _GoogleHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, import_start_by=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.import_start_by = import_start_by

    def connect(self):
        deadline = time.monotonic()+self.timeout
        self.timeout = min(self.timeout, 10)
        try:
            super().connect()
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                raise _GoogleDeadlineExceeded()
            self.sock.settimeout(remaining)
        except (OSError, _GoogleDeadlineExceeded) as exc:
            with contextlib.suppress(OSError):
                self.close()
            code = 'timeout' if isinstance(exc, (TimeoutError, _GoogleDeadlineExceeded)) else 'connection_failed'
            raise _GoogleConnectError(code) from None
        if self.import_start_by is not None and time.monotonic() > self.import_start_by:
            with contextlib.suppress(OSError):
                self.close()
            raise _GoogleConnectError('cycle_time_budget')


class _GoogleHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_GoogleHTTPSConnection, req, context=self._context,
                            import_start_by=getattr(req, 'import_start_by', None))


# Never forward a bearer token or replay an upload to a redirect target.
google_http_open = urllib.request.build_opener(_GoogleHTTPSHandler(), _NoGoogleRedirect()).open


def _raise_gmail_timeout(signum, frame):
    raise _GoogleDeadlineExceeded()


def valid_access_token(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9._~+/-]+=*', value) is not None


def valid_message_id(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', value) is not None


def _valid_label_id(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]+', value) is not None


@contextlib.contextmanager
def _gmail_wall_timeout(seconds):
    # urllib's socket timeout only measures inactivity. Enforce the wall-clock
    # budget on the CLI's main thread, including during a slow upload or read.
    if threading.current_thread() is not threading.main_thread() or any(signal.getitimer(signal.ITIMER_REAL)):
        yield
        return
    previous = signal.signal(signal.SIGALRM, _raise_gmail_timeout)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class Gmail:
    def __init__(self, cfg):
        self.cfg = cfg
        self.deadline = time.monotonic()+240
        self._refresh_data = None
        self._access_token = ''
        self._refresh_at = 0.0

    def time_left(self):
        return self.deadline-time.monotonic()

    def _remaining(self, deadline):
        seconds = deadline-time.monotonic()
        if seconds <= 0:
            code = 'cycle_time_budget' if deadline == self.deadline else 'gmail_timeout'
            raise GmailError(code, unsent=True)
        return seconds

    def _request_json(self, req, deadline, *, oauth=False):
        timeout = self._remaining(deadline)
        prefix = 'gmail_oauth' if oauth else 'gmail'
        try:
            with _gmail_wall_timeout(timeout), google_http_open(req, timeout=timeout) as response:
                obj = json.load(response)
        except urllib.error.HTTPError as exc:
            exc.close()
            rejected = oauth or exc.code in (400, 401, 403, 404, 413, 429)
            raise GmailError(f'{prefix}_http_{exc.code}', rejected=rejected) from None
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, _GoogleConnectError):
                code = reason.code if reason.code == 'cycle_time_budget' else f'{prefix}_{reason.code}'
                raise GmailError(code, unsent=True) from None
            code = 'timeout' if isinstance(reason, TimeoutError) else 'connection_failed'
            raise GmailError(f'{prefix}_{code}', rejected=oauth) from None
        except (TimeoutError, _GoogleDeadlineExceeded):
            raise GmailError(f'{prefix}_timeout', rejected=oauth) from None
        except (OSError, http.client.HTTPException):
            raise GmailError(f'{prefix}_connection_failed', rejected=oauth) from None
        except ValueError:
            raise GmailError(f'{prefix}_invalid_response', rejected=oauth) from None
        if not isinstance(obj, dict) or 'error' in obj:
            raise GmailError(f'{prefix}_invalid_response', rejected=oauth)
        return obj

    def _token(self, deadline):
        now = time.monotonic()
        if self._access_token and now < self._refresh_at:
            return self._access_token
        if self._refresh_data is None:
            # Keep the same credentials for this instance even if the file is
            # replaced during a run after getProfile verified the account.
            keys = ('client_id', 'client_secret', 'refresh_token')
            try:
                path = Path(self.cfg.gmail_credentials_file).expanduser()
                data = json.loads(path.read_text(encoding='utf-8'))
                fields = {key: data[key] for key in keys}
                if any(not isinstance(value, str) or not value.strip() for value in fields.values()):
                    raise ValueError()
                self._refresh_data = urllib.parse.urlencode({'grant_type': 'refresh_token', **fields}).encode()
            except (OSError, RuntimeError):
                raise GmailError('gmail_credentials_unreadable', rejected=True) from None
            except (KeyError, TypeError, ValueError):
                raise GmailError('gmail_credentials_invalid', rejected=True) from None
        req = urllib.request.Request(GOOGLE_TOKEN_URL, self._refresh_data,
                                     {'Content-Type': 'application/x-www-form-urlencoded'})
        result = self._request_json(req, deadline, oauth=True)
        token, expires_in = result.get('access_token'), result.get('expires_in')
        if (not valid_access_token(token)
                or type(expires_in) is not int or expires_in <= 0):
            raise GmailError('gmail_oauth_invalid_response', rejected=True)
        self._access_token = token
        self._refresh_at = now + max(expires_in-30, 0)
        return token

    def _upload(self, url, request_headers, body, path, deadline):
        boundary = 'email2gmail-' + secrets.token_hex(24)
        prefix = (f'--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n'.encode()
                  + json.dumps(body).encode()
                  + f'\r\n--{boundary}\r\nContent-Type: message/rfc822\r\n\r\n'.encode())
        suffix = f'\r\n--{boundary}--\r\n'.encode()
        try:
            source = Path(path).open('rb')
        except OSError:
            raise GmailError('gmail_upload_unreadable', unsent=True) from None
        with source:
            try:
                length = os.fstat(source.fileno()).st_size
            except OSError:
                raise GmailError('gmail_upload_unreadable', unsent=True) from None
            data = itertools.chain((prefix,), iter(lambda: source.read(64*1024), b''), (suffix,))
            request_headers.update({'Content-Type': f'multipart/related; boundary={boundary}',
                                    'Content-Length': str(len(prefix)+length+len(suffix))})
            req = urllib.request.Request(url, data, request_headers, method='POST')
            # Keep a bounded minimum window even when the operator configured
            # a single HTTP call shorter than the import's cycle reserve.
            request_reserve = min(IMPORT_MIN_SECONDS, self.cfg.gmail_timeout/2)
            req.import_start_by = min(self.deadline-IMPORT_MIN_SECONDS, deadline-request_reserve)
            if time.monotonic() > req.import_start_by:
                raise GmailError('cycle_time_budget', unsent=True)
            return self._request_json(req, deadline)

    def call(self, resource, method, params=None, body=None, upload=None):
        deadline = min(self.deadline, time.monotonic()+self.cfg.gmail_timeout)
        self._remaining(deadline)
        params = dict(params or {})
        parts = ['gmail', 'v1', 'users', self.cfg.gmail_account, *resource]
        if method in ('get', 'modify'):
            gid = params.pop('id', None)
            if not valid_message_id(gid):
                raise GmailError('gmail_invalid_id', rejected=True)
            parts.append(gid)
        if method in ('getProfile', 'modify', 'import'):
            parts.append('profile' if method == 'getProfile' else method)
        if method == 'import':
            parts.insert(0, 'upload')
            params['uploadType'] = 'multipart'
        url = GMAIL_API_ROOT + '/' + '/'.join(urllib.parse.quote(p, safe='') for p in parts)
        if params:
            query = {key: str(val).lower() if isinstance(val, bool) else val for key, val in params.items()}
            url += '?' + urllib.parse.urlencode(query, doseq=True)
        try:
            token = self._token(deadline)
        except GmailError as exc:
            if method == 'import':
                # The token exchange cannot have sent any Gmail import bytes.
                raise GmailError(str(exc), unsent=True) from None
            raise
        request_headers = {'Authorization': 'Bearer '+token}
        if method == 'import':
            # An import whose reply was lost must be reconciled from SQLite.
            return self._upload(url, request_headers, body, upload, deadline)
        if method in ('create', 'modify'):
            request_headers['Content-Type'] = 'application/json'
            req = urllib.request.Request(url, json.dumps(body).encode(), request_headers, method='POST')
            return self._request_json(req, deadline)

        req = urllib.request.Request(url, headers=request_headers, method='GET')
        for delay in (1, 2, None):
            try:
                return self._request_json(req, deadline)
            except GmailError as exc:
                if (delay is None or deadline-time.monotonic() <= delay
                        or not re.fullmatch(r'gmail_http_(429|5[0-9]{2})', str(exc))):
                    raise
                time.sleep(delay)

    def verify_account(self):
        address = self.call([], 'getProfile').get('emailAddress')
        if not isinstance(address, str) or address.lower() != self.cfg.gmail_account.lower():
            raise BridgeError('gmail_account_mismatch')

    def label(self):
        matches = [x.get('id') for x in self.call(['labels'], 'list').get('labels', []) if x['name'] == self.cfg.gmail_label]
        if len(matches) > 1:
            raise BridgeError('ambiguous_gmail_label')
        if matches:
            lid = matches[0]
        else:
            result = self.call(['labels'], 'create', body={'name': self.cfg.gmail_label,
                               'labelListVisibility': 'labelShow', 'messageListVisibility': 'show'})
            lid = result.get('id')
        if not _valid_label_id(lid):
            raise GmailError('gmail_invalid_response')
        return lid

    @staticmethod
    def _message_labels(gid, obj):
        labels = obj.get('labelIds')
        if (obj.get('id') != gid or not isinstance(labels, list)
                or any(not _valid_label_id(label) for label in labels)):
            raise GmailError('gmail_invalid_response')
        return labels

    def current_labels(self, gid):
        obj = self.call(['messages'], 'get', {'id': gid, 'format': 'minimal'})
        return self._message_labels(gid, obj)

    def raw_with_labels(self, gid):
        obj = self.call(['messages'], 'get', {'id': gid, 'format': 'raw'})
        labels = self._message_labels(gid, obj)
        data = obj.get('raw')
        if not isinstance(data, str):
            raise GmailError('gmail_invalid_response')
        try:
            return base64.b64decode(data+'='*(-len(data)%4), altchars=b'-_', validate=True), labels
        except ValueError:
            raise GmailError('gmail_invalid_response') from None

    def raw(self, gid):
        return self.raw_with_labels(gid)[0]

    def find_match(self, row, label, with_kind=False, *, with_empty=False):
        """Gmail copy matching this row, preferring one that carries its own marker.

        A Message-ID+fingerprint match without the marker is someone else's identical
        copy (another UIDL, or a forwarded one).  ``with_kind`` returns (id, own).
        """
        found = self._find_match(row, label)
        if with_empty:
            return found  # (ID, owned copy, query returned zero rows)
        return found[:2] if with_kind else found[0]

    def _find_match(self, row, label):
        params = {'maxResults': 25, 'includeSpamTrash': True}
        if row['mid']:
            params['q'] = 'rfc822msgid:'+row['mid']
        else:
            params['labelIds'] = [label]
        data = self.call(['messages'], 'list', params)
        ids = self._search_ids(data, params['maxResults'])
        foreign = None
        for gid in ids:
            if self.time_left() < 5:
                # Out of time for this run, not an oversized result: the caller keeps
                # prepared/importing and searches again next run (never a resend).
                raise GmailError('cycle_time_budget', rejected=True)
            if not row['mid']:
                metadata = self.call(['messages'], 'get', {'id': gid, 'format': 'metadata',
                                     'metadataHeaders': ['X-Email2Gmail-Key']})
                if metadata.get('id') != gid:
                    raise GmailError('gmail_invalid_response')
                markers = [h['value'] for h in metadata.get('payload', {}).get('headers', [])
                           if h.get('name', '').lower() == 'x-email2gmail-key']
                # Metadata only narrows downloads. Ownership is decided on the ordered raw headers.
                if row['marker'] not in markers:
                    continue
            raw = self.raw(gid)
            kind = copy_match_kind(row, raw)
            if kind == 'own':
                return gid, True, False
            if kind == 'matching' and row['mid'] and foreign is None:
                foreign = gid
        if data.get('nextPageToken'):
            raise BridgeError('gmail_search_limit')
        if foreign is not None:
            return foreign, False, False
        return None, False, not ids

    @staticmethod
    def _search_ids(data, limit):
        messages = data.get('messages', [])
        estimate = data.get('resultSizeEstimate', 0)
        next_page = data.get('nextPageToken', '')
        if ('messages' not in data and 'resultSizeEstimate' not in data
                or not isinstance(messages, list) or len(messages) > limit
                or type(estimate) is not int or not 0 <= estimate <= 0xffffffff
                or not isinstance(next_page, str)):
            raise GmailError('gmail_invalid_response')
        # The count is an estimate. A positive estimate with an empty page, or
        # more estimated results without a continuation, cannot prove absence.
        if (not messages and (estimate or next_page)) or (estimate > len(messages) and not next_page):
            raise GmailError('gmail_invalid_response')
        ids = []
        for msg in messages:
            if not isinstance(msg, dict) or not valid_message_id(msg.get('id')):
                raise GmailError('gmail_invalid_response')
            ids.append(msg['id'])
        if len(set(ids)) != len(ids):
            raise GmailError('gmail_invalid_response')
        return ids

    def add_label(self, gid, label):
        if not _valid_label_id(label):
            raise GmailError('gmail_invalid_id', rejected=True)
        result = self.call(['messages'], 'modify', {'id': gid}, {'addLabelIds': [label]})
        if result.get('id') != gid:
            raise GmailError('gmail_invalid_response')

    def import_mail(self, path, label, dated):
        result = self.call(['messages'], 'import',
                           {'internalDateSource': 'dateHeader' if dated else 'receivedTime',
                            'neverMarkSpam': False, 'processForCalendar': False, 'deleted': False},
                           {'labelIds': ['INBOX', 'UNREAD', label]}, upload=path)
        if not valid_message_id(result.get('id')):
            raise GmailError('gmail_missing_import_id')
        return result['id']


class Telegram:
    def __init__(self, cfg):
        self.cfg = cfg

    def send(self, text):
        token = read_secrets(Path(self.cfg.telegram_file).expanduser(), {'EMAIL2GMAIL_TELEGRAM_TOKEN'})['EMAIL2GMAIL_TELEGRAM_TOKEN']
        payload = json.dumps({'chat_id': self.cfg.telegram_chat_id, 'text': text[:4000],
                              'link_preview_options': {'is_disabled': True}}).encode()
        req = urllib.request.Request('https://api.telegram.org/bot'+token+'/sendMessage', payload,
                                     {'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.network_timeout) as r:
                result = json.load(r)
            if not result.get('ok'):
                raise BridgeError('telegram_api_failed')
            return result['result']['message_id']
        except urllib.error.HTTPError as e:
            raise BridgeError('telegram_http_'+str(e.code)) from None
        except (urllib.error.URLError, TimeoutError, ValueError):
            raise BridgeError('telegram_connection_failed') from None


def safe_error(exc):
    return str(exc) if isinstance(exc, BridgeError) else type(exc).__name__


def notify(cfg, state, telegram, now, force=False):
    counts = state.counts()
    last_notice = state.get('last_notice', 0)
    pending = sum(v for k, v in counts.items() if k in ('new', 'prepared', 'importing', 'blocked'))
    last_summary = state.get('last_summary', 0)
    delivered = state.db.execute('SELECT count(*) FROM messages WHERE delivered_at>?', (last_summary,)).fetchone()[0]
    error = state.get('last_error') or (state.get('cleanup_error') if cfg.source_cleanup_enabled else None)
    item_errors = state.unresolved_count()
    cleanup_result = state.get('last_cleanup_result', {}) if cfg.source_cleanup_enabled else {}
    cleanup_issues = dict(state.db.execute("SELECT cleanup_issue,count(*) FROM messages WHERE present=1 AND cleanup_issue IS NOT NULL GROUP BY cleanup_issue")) if cfg.source_cleanup_enabled else {}
    cleanup_pending = state.db.execute("SELECT count(*) FROM messages WHERE cleanup_state='pending'").fetchone()[0] if cfg.source_cleanup_enabled else 0
    alert = bool(error or cleanup_result.get('mismatch') or any(k not in RETAINED_HOLDS for k in cleanup_issues) or cleanup_pending or item_errors or counts.get('blocked') or counts.get('importing'))
    due = force or (alert and now-state.get('last_alert', 0) >= 3600) or (
        delivered and now-last_summary >= cfg.summary_seconds) or now-last_notice >= cfg.heartbeat_seconds
    if not due:
        return
    last_ok = state.get('last_scan_ok')
    stamp = time.strftime('%Y-%m-%d %H:%M:%S KST', time.gmtime(last_ok+9*3600)) if last_ok else '아직 없음'
    kind = '확인 필요' if alert else '정상 동작'
    text = (f'Email2Gmail · {kind}\n'
            f'최근 처리 {delivered}건 / 누적 가져옴 {counts.get("imported", 0)}건\n'
            f'기존 Gmail 확인 {counts.get("existing", 0)}건 / 대기 {pending}건\n'
            f'서버 보관 {state.get("source_count", 0)}건 · 마지막 점검 {stamp}\n'
            '메일 확인 2분 · 요약 30분 · heartbeat 6시간')
    deleted = state.db.execute('SELECT count(*) FROM messages WHERE source_deleted_at IS NOT NULL').fetchone()[0]
    text += f'\n서버 정리 누적 {deleted}건 · 자동 삭제 '+('켜짐' if cfg.source_cleanup_enabled else '꺼짐')
    if cleanup_result.get('held_spam_trash') or cleanup_result.get('mismatch') or cleanup_pending:
        text += (f'\n서버 정리 보류: 스팸/휴지통 {cleanup_result.get("held_spam_trash", 0)}건 · '
                 f'검증 불일치 {cleanup_result.get("mismatch", 0)}건 · 삭제 결과 미확정 {cleanup_pending}건')
    if cleanup_issues.get('gmail_missing'):
        text += f'\n서버 원본 보존: Gmail 사본 없음 {cleanup_issues["gmail_missing"]}건'
    if cleanup_issues.get('header_boundary_ambiguous'):
        text += f'\n서버 원본 보존: 헤더 경계 불명확 {cleanup_issues["header_boundary_ambiguous"]}건 (자동 정리 제외)'
    if cleanup_issues.get('gmail_unavailable'):
        text += f'\nGmail 확인 재시도 대기 {cleanup_issues["gmail_unavailable"]}건'
    if error:
        text += '\n오류: '+error
    if counts.get('importing'):
        text += '\n전송 결과 미확정: 중복 방지를 위해 재전송을 보류하고 Gmail에서 확인 중'
    if counts.get('blocked') or item_errors:
        text += '\n개별 메일 오류: 로컬 status에서 확인 필요'
    mid = telegram.send(text)
    # One commit right after the send.  A crash or lost reply between send and
    # commit can still repeat this message (Telegram has no idempotency key).
    record = {'last_notice': now, 'last_summary': now, 'last_telegram_id': mid, 'telegram_error': None}
    if alert:
        record['last_alert'] = now
    state.set_many(record)


def verified_spool(identity, row, path):
    raw = path.read_bytes()
    if digest(raw) != row['sha']:
        raise BridgeError('spool_hash_mismatch')
    # Includes legacy prepared payloads. prepare() prepends headers, preserving the
    # exact original as the final LIST-size octets, even when it adds a Message-ID.
    size = row['prepared_size'] if row['prepared_size'] is not None else row['size']
    original = memoryview(raw)[len(raw)-size:]
    if not 0 <= size < len(raw) or source_marker(original, identity, row['uid']) != row['marker']:
        raise BridgeError('pop_size_mismatch')
    return raw


def check_legacy_spool(cfg, row, path):
    # A legacy capture may predate the LIST-size check. Keep any contradictory
    # spool evidence even if the same partial copy can be found in Gmail.
    if row['prepared_size'] is None and path.is_file():
        verified_spool(cfg.identity, row, path)


def preserve_partial_spool(cfg, row, path, original):
    # A crash after replacing the .eml but before updating SQLite can repeat this step.
    partial = path.with_suffix('.partial')
    captured = (partial if partial.exists() else path).read_bytes()
    if digest(captured) != row['sha']:
        raise BridgeError('spool_hash_mismatch')
    # prepare() prepended the marker and, for missing Message-ID, one generated header.
    after_marker = captured.partition(b'\r\n')[2]
    for prefix in (after_marker, after_marker.partition(b'\r\n')[2]):
        if original.startswith(prefix) and source_marker(prefix, cfg.identity, row['uid']) == row['marker']:
            if not partial.exists():
                os.link(path, partial)
            return
    raise BridgeError('source_content_changed')


def lookup_import(gmail, row, label):
    candidate = row['candidate_id']
    mismatch = False
    if candidate:
        try:
            if copy_match_kind(row, gmail.raw(candidate)) == 'own':
                return candidate, True, False
            mismatch = True
        except GmailError as exc:
            if str(exc) != 'gmail_http_404':
                raise
    match = gmail.find_match(row, label, with_empty=True)
    if mismatch and not match[1]:
        raise GmailError('gmail_import_copy_mismatch')
    return match


def deliver(cfg, state, gmail, row, label, now):
    uid = row['uid']
    pending = row['status'] == 'importing'
    if not pending and (row['status'] != 'prepared' or row['next_try'] > now):
        return
    path = state.spool(uid)
    raw = None if pending else verified_spool(cfg.identity, row, path)
    gid, own, empty = lookup_import(gmail, row, label)
    if gid and (own or not row['candidate_id']):
        if pending:
            check_legacy_spool(cfg, row, path)
        if own:
            state.record_import_id(uid, gid, status='imported', candidate_id=None, empty_since=None,
                                   error=None, delivered_at=now)
        else:
            gmail.add_label(gid, label)
            state.update(uid, status='existing', gmail_id=gid, error=None)
        path.unlink(missing_ok=True)
        return
    if pending:
        # For a saved ID, an empty exact search counts only after its direct GET returned 404.
        since = (row['empty_since'] or now) if row['mid'] and empty else None
        state.update(uid, empty_since=since, next_try=now+120)
        return
    if not empty:
        state.update(uid, status='blocked', error='gmail_search_conflict')
        return
    dated = message_date(raw) is not None
    del raw
    if hasattr(gmail, 'time_left') and gmail.time_left() < IMPORT_MIN_SECONDS:
        raise GmailError('cycle_time_budget', unsent=True)
    state.update(uid, status='importing', attempts=row['attempts']+1, candidate_id=None, error=None, empty_since=None, next_try=now+120)
    try:
        gid = gmail.import_mail(path, label, dated)
    except GmailError as e:
        if e.rejected:
            permanent = str(e) in ('gmail_http_400', 'gmail_http_413')
            delay = min(3600, 120*2**min(row['attempts'], 5))
            state.update(uid, status='blocked' if permanent else 'prepared',
                         attempts=row['attempts']+int(not e.unsent), error=str(e), next_try=now+delay)
        else:
            state.update(uid, error=str(e))
        return
    # Durable even if the first GET is a transient 404. Only confirmation confers ownership.
    state.update(uid, candidate_id=gid)
    if copy_match_kind(row, gmail.raw(gid)) != 'own':
        raise GmailError('gmail_import_copy_mismatch')
    state.record_import_id(uid, gid, status='imported', candidate_id=None, empty_since=None, error=None, delivered_at=now)
    path.unlink(missing_ok=True)


def relink_invalid_import(cfg, state, gmail, row, label):
    if not row['marker'] or not row['fingerprint']:
        return
    # The row has evidence of an earlier delivery even if an old database
    # did not track its attempt count. Search-only, with the exact own marker.
    search_row = dict(row, attempts=max(1, row['attempts']))
    gid, own = gmail.find_match(search_row, label, with_kind=True)
    if own:
        check_legacy_spool(cfg, row, state.spool(row['uid']))
        state.record_import_id(row['uid'], gid)


def recover(cfg, state, gmail, now, max_messages=None, *, reserve_for_new=False):
    gmail.verify_account()
    label = gmail.label()
    budget = max_messages or cfg.max_messages
    waiting = state.db.execute(
        f"SELECT *, CASE WHEN priority_at<=? THEN priority_at END AS overdue FROM messages "
        f"WHERE (status IN ('importing','prepared') OR ({state.INVALID_IMPORTED_ID})) AND next_try<=? "
        "ORDER BY overdue IS NULL, overdue, next_try, rowid LIMIT ?", (now, now, budget)).fetchall()
    # An overdue row gets a whole turn. Consecutive full turns must still leave room for arrivals.
    new_turn = state.get('reserve_next_recovery', False)
    full_turn = bool(reserve_for_new and waiting and waiting[0]['overdue'] is not None and not new_turn)
    if full_turn != new_turn:
        state.set('reserve_next_recovery', full_turn)
    if full_turn:
        waiting = waiting[:1]
    deadline = getattr(gmail, 'deadline', None)
    try:
        if reserve_for_new and not full_turn and deadline is not None:
            gmail.deadline -= max(0, gmail.time_left()) / 2
        for row in waiting:
            if hasattr(gmail, 'time_left') and gmail.time_left() < 5:
                break
            # Fairness survives a hard service timeout during a remote call.
            priority_at = row['priority_at']
            if priority_at is None or full_turn or (not reserve_for_new and row['overdue'] is not None):
                priority_at = now+1800
            state.update(row['uid'], next_try=now+120, priority_at=priority_at)
            repair = row['status'] == 'imported'
            try:
                if repair:
                    relink_invalid_import(cfg, state, gmail, row, label)
                else:
                    deliver(cfg, state, gmail, row, label, now)
            except Exception as e:
                if repair:
                    # Preserve the delivery record and its existing incident evidence.
                    # The invalid ID remains visible in health and will be retried.
                    continue
                values = {'error': safe_error(e), 'next_try': now+120, 'empty_since': None}
                if str(e) == 'pop_size_mismatch' and row['status'] == 'prepared':
                    recapture = row['attempts'] == 0 and row['prepared_size'] is None and not row['source_issue']
                    values.update(status='new' if recapture else 'blocked', next_try=0)
                if str(e) == 'gmail_search_limit':
                    values['status'] = 'importing' if row['candidate_id'] else 'blocked'
                if str(e) == 'gmail_import_copy_mismatch' and row['candidate_id']:
                    values['status'] = 'importing'
                state.update(row['uid'], **values)
    finally:
        if deadline is not None:
            gmail.deadline = deadline
    return label


def sync(cfg, state, gmail, source, now, max_messages=None, label=None, *, scan_only=False):
    """Collect a snapshot. Return True if a body read requires disconnecting without QUIT."""
    try:
        listing = source.listing()
    except Exception:
        if label is None:
            recover(cfg, state, gmail, now, max_messages)  # the spool is independent of POP
        raise
    if label is None:
        reserve = not scan_only and any(
            (row := state.row(uid)) is None or (row['status'] == 'new' and row['next_try'] <= now)
            for _, uid, _ in listing)
        label = recover(cfg, state, gmail, now, max_messages, reserve_for_new=reserve)
    state.snapshot(listing, cfg, now)
    budget = 0 if scan_only else (max_messages or cfg.max_messages)
    # A separate quota prevents uncertain imports from starving newly arrived mail.
    fetched = 0
    must_close = False
    # Unattempted mail (next_try=0) precedes failed downloads; oldest retry rotates first.
    for number, uid, size in sorted(listing, key=lambda item: (state.row(item[1])['next_try'], -item[0])):
        row = state.row(uid)
        if row['status'] != 'new' or row['next_try'] > now:
            continue
        if fetched >= budget or (hasattr(gmail, 'time_left') and gmail.time_left() < 5):
            break
        fetched += 1
        state.update(uid, next_try=now+120)
        try:
            if size > cfg.max_message_bytes:
                raise BridgeError('message_too_large')
            must_close = True
            try:
                original = source.retrieve(number)
            except Exception as exc:
                # A partial multi-line response leaves the POP stream desynchronized.
                state.update(uid, status='blocked' if str(exc) == 'message_too_large' else 'new',
                             error=safe_error(exc), next_try=now+120)
                break
            if len(original) > cfg.max_message_bytes:
                raise BridgeError('message_too_large')
            if not pop_size_matches(original, size):
                count = row['size_mismatches']+1
                state.update(uid, status='blocked' if count >= 3 else 'new', size_mismatches=count,
                             error='pop_size_mismatch', next_try=now+120)
                continue
            if row['sha']:
                preserve_partial_spool(cfg, row, state.spool(uid), original)
            date = message_date(original)
            days = state.get('initial_days')
            if not row['sha'] and row['initial'] and days > 0 and date is not None and date < state.get('initial_cutoff'):
                state.update(uid, status='skipped')
                continue
            # Missing dates are included, never silently discarded.
            payload, mid, marker = prepare(original, cfg.identity, uid)
            atomic_write(state.spool(uid), payload)
            state.update(uid, status='prepared', prepared_size=size, size_mismatches=0, error=None,
                         next_try=0, priority_at=now+1800, sha=digest(payload), fingerprint=fingerprint(payload),
                         mid=mid, marker=marker)
            del original, payload
            deliver(cfg, state, gmail, state.row(uid), label, now)
        except Exception as e:
            if str(e) in ('message_too_large', 'gmail_search_limit', 'source_content_changed', 'spool_hash_mismatch'):
                state.update(uid, status='blocked', error=str(e))
            else:
                state.update(uid, error=safe_error(e), next_try=now+120)
    missing = state.db.execute("SELECT uid FROM messages WHERE present=0 AND status='new'").fetchall()
    for row in missing:
        state.update(row['uid'], status='blocked', error='source_removed_before_download')
    state.set('last_scan_ok', now)
    state.set('last_error', None)
    return must_close
