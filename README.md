# pop3-to-gmail

Copies mail from a POP3 mailbox into Gmail and reports counts and health to Telegram.
It is a self-hosted replacement for Gmail's "Check mail from other accounts" feature, which
[Google is retiring](https://support.google.com/mail/answer/16604719). The Python package and
command are named `email2gmail`.

한국어 문서: [README.ko.md](README.ko.md)

This is a personal project that the author runs for their own mailbox. It is shared as-is, with no
support guarantee.

## What it does

- Polls one POP3 mailbox over TLS and imports each new message into one Gmail account through the
  Gmail API (`users.messages.import`).
- Keeps the original message bytes, attachments and headers. It adds one trace header
  (`X-Email2Gmail-Key`) and, only when the message has no `Message-ID`, a deterministic one.
- Applies `INBOX`, `UNREAD` and a label of your choice. Spam classification is left to Gmail, and
  calendar invitations are not auto-processed.
- Leaves the source mailbox untouched by default. Deleting source mail after a verified copy is
  opt-in (see [Source cleanup](#source-cleanup)).
- Sends Telegram summaries that contain counts and status only: no subjects, bodies, addresses or
  credentials.

## Design choices

The Gmail import call has no documented idempotency key, so a lost response could otherwise lead to
a duplicate or a missing message. The tool is built around that problem:

- The bridge writes the message to a private spool before searching Gmail. A zero-result search
  permits it to commit its import intent in SQLite and then POST the message.
- After a timeout, a 5xx or a lost response, it does not resend. It first looks for the message in
  Gmail by `Message-ID`, the trace header and a body/header fingerprint.
- An explicit rejection (400, 401, 403, 404, 413, 429) is retried with backoff or marked `blocked`.
- A failure proven to have sent zero import bytes leaves the message `prepared` and preserves its
  prior attempt count. `health` counts imported rows with invalid IDs and rows sharing an owned ID (`shared_gmail_id_rows`).
  Recovery searches for the copy with the row's own trace marker and matching fingerprint.
- Source and destination accounts are pinned in the state database. A different account pair is
  refused.
- A changed or reappearing POP UIDL is flagged for review, not silently dropped.

## Requirements

- Linux with systemd user units (the `health` command checks the timers through `systemctl`).
- Python 3.11 or later. There are no Python package dependencies.
- A Google Cloud project with the Gmail API enabled and a Desktop OAuth client. The destination
  Gmail account authorizes the `gmail.modify` scope.
- A POP3 server reachable over TLS (port 995 by default).
- A Telegram bot token and the numeric ID of the chat that receives notices.

## Setup

1. Clone this repository to `~/email2gmail`. If you use another path, edit `WorkingDirectory` in the
   two service units. For an existing installation, follow the [Gmail REST cutover](docs/gmail-rest-cutover.md).
2. Enable the Gmail API in your Google Cloud project and download your Desktop OAuth client JSON.
   For an External app, set the publishing status to **In production** before authorizing.
   Gmail refresh tokens issued in **Testing** expire after seven days. A project configured in
   Personal mode for your own account can authorize without app verification.
   [Google OAuth token expiration](https://developers.google.com/identity/protocols/oauth2#expiration)
   · [Personal mode setup](https://support.google.com/cloud/answer/15544987)

   Run the login command and open its one-time loopback URL. Select the account you will set as
   `gmail_account`.

   ```bash
   cd ~/email2gmail
   python3 -m email2gmail.oauth_login --client-secrets /path/to/desktop-client.json
   ```

   The command checks the Gmail profile with the new token before writing
   `~/.config/email2gmail/gmail-oauth.json` and checks `gmail_account` when it is configured.
   The bridge and the sample config both use that path by default. Use `--config PATH` for a custom
   bridge config. To use a custom credentials location, pass `--output PATH` and set
   `gmail_credentials_file` to the same path. Replacing an existing credentials
   file requires `--force`. If the configured destination or existing file changes during
   login, publishing stops and keeps the current file. On a remote host, run with
   `--port PORT` and forward that loopback
   port through SSH to the browser's machine. [Google Desktop OAuth setup](https://developers.google.com/identity/protocols/oauth2/native-app)

   On upgrade, if you omitted `gmail_credentials_file` and used `~/.config/gws/credentials.json` or `~/.config/google-oauth/credentials.json`, set the key to your current file or move it to `~/.config/email2gmail/gmail-oauth.json`.
3. Create the config directory, copy the example, fill it in and restrict it:

   ```bash
   cd ~/email2gmail
   mkdir -p ~/.config/email2gmail
   cp config.example.toml ~/.config/email2gmail/config.toml
   chmod 600 ~/.config/email2gmail/config.toml
   ```
4. Create the secrets file named in the config (`~/.config/email2gmail/secrets.env` by default) with
   mode 600:

   ```
   EMAIL2GMAIL_POP_USER=you@example.com
   EMAIL2GMAIL_POP_PASSWORD=...
   EMAIL2GMAIL_TELEGRAM_TOKEN=...
   ```

   `EMAIL2GMAIL_POP_USER` must equal `pop_account` in the config. Lines may be `KEY=value` or
   `KEY: value`. Values are never evaluated by a shell. An environment variable with the same name
   overrides the file.
5. Open a chat with your bot in Telegram and press Start, so the bot is allowed to message you.
6. Check, then run:

   ```bash
   cd ~/email2gmail
   python3 -m email2gmail.cli probe                  # read-only POP and Gmail check
   python3 -m email2gmail.cli once --max-messages 1  # import one message
   python3 -m email2gmail.cli once
   python3 -m email2gmail.cli status
   ```

   `--config /absolute/path/config.toml` goes before the subcommand.
7. Install the timers:

   ```bash
   mkdir -p ~/.config/systemd/user
   cp systemd/email2gmail* ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now email2gmail.timer email2gmail-watchdog.timer
   loginctl enable-linger "$USER"
   ```

   The sync unit reads the Gmail OAuth file and writes to the default `state_dir`. Adjust
   `ReadWritePaths` if you set a different state directory. With linger enabled the timers keep
   running after logout and start at boot.

### Initial range

`initial_days = 30` imports the last 30 days on the first run. `-1` imports everything on the
server and `0` imports only mail that arrives later. The range is fixed in the state database on
the first listing, so changing the value afterwards does not re-import older mail.

## Commands

| Command | What it does |
|---|---|
| `probe` | Read-only check of POP login and the Gmail account. Never imports or sends. |
| `once [--max-messages N] [--notify]` | One bounded sync plus any due notification. `--notify` sends a summary now. |
| `status` | Local state as JSON. No network access. |
| `health` | Read-only verdict for monitoring. Exit code 0 when healthy, 1 otherwise. |
| `ignore <ref>` | Acknowledge one reviewed `blocked` message. Source mail and spool are kept. |
| `requeue [<ref>] [--gmail-reviewed] [--token T --apply]` | Preview and apply a token for one reviewed message. |
| `watchdog` | Independent stale-run check that alerts through Telegram. |
| `cleanup [--apply]` | Preview source-deletion candidates. `--apply` deletes them. |

With the shipped timers, mail is checked every 2 minutes (up to 25 new messages and 25 retries per
run) and the watchdog runs every 5 minutes. Telegram gets a summary at most every 30 minutes when
something was delivered, a heartbeat every 6 hours and an alert at most once an hour.

Stopping the timers does not interrupt a run that is already in progress. Killing the service
mid-upload can leave an import in the `importing` state, so let it finish first.

### Operator recovery

A search that exceeds one page can leave a message `blocked` with `gmail_search_limit`. A positive result with no identifiable copy leaves an unsent message `blocked` with `gmail_search_conflict`. Both search blocks require the token-based recovery command. After checking the destination Gmail account, preview and apply the token for one message.

```bash
python3 -m email2gmail.cli requeue
python3 -m email2gmail.cli requeue <ref> --token <token> --apply
```

For a search block, an unsent spool with its trace data and matching hash can return to `prepared`. With prior attempts, the action resumes the search in `importing`. Before every POST the search must return exactly zero results. A matching first trace header and fingerprint recover an `imported` copy. A verified identical foreign copy becomes `existing`. Ambiguous hits retain the POP original and spool. When a Message-ID cannot be searched exactly, the bridge checks up to 25 messages in its destination label. A nonempty label can therefore hold a first import.

For a suspected missing delivery, independently check the intended account, including Spam and Trash. A verified spool becomes eligible for an operator resend token after six hours of empty exact Message-ID searches. Any saved response ID must also return 404. Apply checks the account, token, saved ID and exact search again under the sync lock. The next poll checks the ID and the search again before sending. Approvals are recorded in immutable `requeue_history`.

For an attempted message without a searchable ID, or with an unresolved Gmail response ID, check the mailbox yourself. To close the incident and retain the original and spool, confirm that the preview offers `ignored` and apply its token.

```bash
python3 -m email2gmail.cli requeue <ref> --gmail-reviewed
python3 -m email2gmail.cli requeue <ref> --gmail-reviewed --token <token> --apply
```

A successful import response saves the candidate ID before the first raw GET. Recovery checks that ID first and verifies the first tracking header, fingerprint and exclusive ownership. When new mail is due, recovery generally leaves half of the remaining Gmail time for collection. After 30 minutes the oldest waiting recovery can use the full budget for one poll. The following poll reserves time for new mail.

Three LIST/RETR length mismatches block a UID with `pop_size_mismatch`. A short legacy spool with zero attempts can be recaptured by matching its original prefix and marker to a full LIST-sized RETR. Its partial payload is kept as `*.partial`. A previously attempted short `prepared` spool is blocked and retained. Operators can inspect a size block and use `ignore <ref>`.


## Message states

| State | Meaning |
|---|---|
| `new` | Listed on the server, not downloaded yet. |
| `prepared` | Saved locally, waiting to be sent or retried after an explicit rejection. |
| `importing` | Request sent, outcome unknown. Checked against Gmail before anything is resent. |
| `imported` | Copy confirmed by a Gmail message ID. |
| `existing` | The same message was already in Gmail, so only the label was added. |
| `blocked` | Needs a person: too large, UIDL changed or reappeared, removed before download. |
| `ignored` | Operator closed the incident. The POP original and spool are retained. |
| `skipped` | Outside the initial range. |

State lives in `state.sqlite3` under `state_dir`. Do not delete it or share it between accounts:
resetting it creates a duplicate risk. Message contents, UIDLs and hashes never appear in `status`
output. Each problem message is shown by a 16-character `ref`.

## Monitoring

`health` prints JSON with `healthy`, `liveness_issues`, `queue_issues` and `scan_age_seconds`, and
reads the state database without writing to it. Liveness covers a stale or failing scan, stopped
timers and watchdog or notification failures. Queue issues cover unresolved messages and cleanup problems. Wire
the exit code or the two lists into whatever monitor you use. Only fixed codes and counts are
reported.

The watchdog and Telegram cannot report a host that is down. Use an external heartbeat for that.

## Source cleanup

`source_cleanup_enabled = false` is the default. `cleanup` without `--apply` counts
candidates after a final UIDL and Gmail label check. With `source_cleanup_enabled = true`, the tool checks once an hour
(`cleanup_interval_seconds`). Deleting a source message requires all of the following.

- The import succeeded and its Gmail ID is recorded.
- `source_retention_days` have passed since the copy succeeded (`0` means right after verification).
- LIST and UIDL have unique message numbers and cover the same number set. Each UIDL is unique.
- The UIDL still maps to the same message. Its dot-unstuffed bytes with CRLF match its LIST size.
- The current source, Gmail copy and recorded fingerprint match. The first top-level
  `X-Email2Gmail-Key` matches this UID, and the Gmail ID has one imported owner.
- The Gmail copy is outside Spam and Trash, where Gmail can expire messages.
- Both copies have an unambiguous header block: no header line the parser would reject and no
  lone CR or other control bytes before the first blank line. Otherwise part of the headers could
  escape the fingerprint, so the source is kept as `header_boundary_ambiguous` and rechecked daily.
  Like a Spam/Trash hold, this does not make `health` unhealthy; the Telegram summary shows the
  count.

The delete intent is written to the database first, POP `DELE` is staged, and only a successful
`QUIT` confirms it. If the `QUIT` reply is lost, nothing is assumed: the next listing shows whether
the message is gone. If that listing still has the same UIDL with the same size, the delete was not
committed; the attempt is recorded and the message goes through verification again. A changed size
may mean a reused UIDL, so the delete stays unconfirmed and keeps alerting. An interrupted run
closes the connection without `QUIT`, so the server rolls back the staged deletions.

Normal collection, probes and cleanup previews close the POP connection without `QUIT`.
POP servers with `EXPIRE 0` may delete messages read with `RETR` when the client sends `QUIT`.
Cleanup uses `TOP` first for body verification. When a server rejects `TOP` and a message read
with `RETR` must be held, cleanup drops that session without committing any of its deletions.
`pop_commit_deferred` counts the deferred deletions. Pending UIDs survive transient failures and batch limits. Each `once` uses at most one POP login. Collection always uses RETR and verifies the LIST size. If cleanup is due after a collection RETR, the next poll opens a fresh session for cleanup. When collection has issued no RETR, `once` can reuse its session for cleanup. Preview and apply both read the source again using full-message TOP and fall back to RETR when TOP is rejected.
[POP3 EXPIRE](https://www.rfc-editor.org/rfc/rfc2449.html#section-6.7)

## Limitations

- Notification text is Korean, and timestamps in it are shown in KST.
- The schedule line in the Telegram summary is fixed text that describes the shipped timers.
- The POP login name must equal `pop_account`.
- One config handles one POP mailbox and one Gmail account.
- POP3 exposes only the inbox. Sent mail, other folders and mail already deleted from the server
  cannot be imported.
- Nothing is synced back: reading or deleting in Gmail does not change the source mailbox.
- Sending as the source address is out of scope.
- If a message is replaced on the server by another one with the same UIDL and size between two
  checks, the change is not detected.

## Alternatives

- If your mail provider can forward mail and keep a copy on the server, use that. It needs no host.
- [fetch2gmail](https://github.com/threehappypenguins/fetch2gmail) imports from IMAP through the
  Gmail API with its own OAuth setup.
- [mailpopbox-router](https://github.com/rsesek/mailpopbox) moves mail from POP3 to Gmail as part of
  the mailpopbox server.

## Tests

```bash
python3 -m unittest discover -s tests -v
systemd-analyze --user verify systemd/email2gmail.service systemd/email2gmail.timer \
  systemd/email2gmail-watchdog.service systemd/email2gmail-watchdog.timer
```

The tests use fake POP, Gmail and Telegram endpoints and never send real mail. They cover lost
responses, interrupted runs, duplicate IDs, MIME and attachment preservation, the initial range,
queue fairness, API rejections and Telegram failures.

## References

- [Gmail POP support changes](https://support.google.com/mail/answer/16604719)
- [Gmail API: users.messages.import](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/import)
- [Gmail API: media upload](https://developers.google.com/workspace/gmail/api/guides/uploads)

## License

[MIT](LICENSE)
