# Gmail REST cutover and rollback

Run these steps as the user that owns the bridge, from its installation directory. If the service uses a custom config, use the same `--config /path/config.toml` before each CLI subcommand.

## Cutover

1. Stop both timers and wait for any running oneshot services to finish. Pause manual syncs and manual deletion during the cutover.

   ```bash
   systemctl --user stop email2gmail.timer email2gmail-watchdog.timer
   systemctl --user is-active email2gmail.service email2gmail-watchdog.service
   python3 -m email2gmail.cli status
   ```

2. Save the previous code revision, units and config. With all writers stopped, make a private backup of the SQLite database, any SQLite sidecar files and `spool/` together from the configured `state_dir`. Keep using that operating directory and its existing `sync.lock`. Set `source_cleanup_enabled = false` to pause automatic POP deletion. Record the previous deletion and retention settings. Set `LEGACY_STATE_DIR` to the absolute path of this frozen backup. Verify the checkout and commit actually used by the stopped collector. Before replacing its code, run this in **that checkout** to record the backup's source. The audited legacy RETR/QUIT revision for this distribution is `5c9ccd5`.

   ```bash
   git rev-parse --verify HEAD > "$LEGACY_STATE_DIR/collector-revision"
   ```
3. Install the new code and service unit, then run `systemctl --user daemon-reload`. Set `gmail_credentials_file` to the existing authorized-user JSON or create a file using the [Desktop OAuth login command](../README.md#setup). The sample config points to the login command's output. If the key is omitted, the bridge reads `~/.config/google-oauth/credentials.json`. When issuing a token for an External app, publish it as **In production** first. Gmail refresh tokens issued in **Testing** expire after seven days. A Personal mode project can authorize its own account without verification. Keep the same destination account and point the login command at the running config with `--config PATH`. Use `--force` for intentional credential replacement. Remove the old `gws_bin` config key once you have saved the previous config.
4. Keep the timers stopped. Space manual POP commands by at least the server's authenticated `LOGIN-DELAY`. Run `python3 -m email2gmail.cli rollback-check --legacy-state-dir "$LEGACY_STATE_DIR" --record` with the new code. On success, the active `state_dir/rollback-receipt.json` holds the check time, account-pair digest, full authenticated CAPA, basis, match count and backup collector revision. Back up this mode-0600 receipt. Resolve a failed check before cutover. Check account access with `probe`, then send a new test message with a recognizable subject, body and attachment to the source mailbox. Run one bounded sync.

   ```bash
   python3 -m email2gmail.cli probe
   python3 -m email2gmail.cli once --max-messages 1
   python3 -m email2gmail.cli status
   ```

   The limit applies separately to recovery and new messages. Verify the selected test message has exactly one Gmail copy, with matching body and attachment contents, attachment filename and the configured label. Verify the POP original is still present. Keep deletion paused while the test mail is `prepared` or `importing`. After its retry interval, run `python3 -m email2gmail.cli once --max-messages 1` and `python3 -m email2gmail.cli status` again until the test mail reaches `imported`. To confirm a specific mail when other items ran in the same cycle, match its `Message-ID` without the enclosing angle brackets against `messages.mid` in a read-only query on the active SQLite database and check `messages.status`. Keep the database and spool intact.
5. Run `python3 -m email2gmail.cli cleanup` to preview aged candidates. Preview and apply both read fresh POP bytes using full-message TOP, with RETR on an explicit TOP rejection. Automatic cleanup in `once` can reuse a collection session that issued no RETR. Preview checks the final UIDL and Gmail labels and disconnects without QUIT. In an apply run, `pop_commit_deferred` counts deletions deferred because the same session used RETR on a message that must be held. Compare missing or unavailable Gmail copies, mismatches, spam/trash holds and unconfirmed deletions against the baseline. The test message follows your existing retention period. Check `invalid_gmail_ids` and `shared_gmail_id_rows` in `status`. The latter counts imported rows claiming the same ID. Investigate collisions and any `pop_size_mismatch` on the test message before enabling deletion. A mixed RETR session schedules its otherwise verified UIDs for an isolated check. Account or network failures and batch limits leave outstanding UIDs in the ledger.
6. After confirming the test mail is `imported` and reviewing the preview, restore the previous deletion and retention settings, start the timers with `systemctl --user start email2gmail.timer email2gmail-watchdog.timer`, and check subsequent runs with `python3 -m email2gmail.cli health`.

## Rollback

1. Stop both timers, wait for running services and manual commands to finish, and pause automatic deletion again.
2. Back up the **latest post-cutover** database and spool, keeping the operating `state_dir` and `sync.lock` in place. Use those latest files with the previous code so its recovery can see imports and pending work created during the cutover.
3. With the new code and active config, run `python3 -m email2gmail.cli rollback-check`. The legacy collector sends QUIT after RETR even with cleanup disabled. The check reads authenticated CAPA and disconnects without QUIT. When EXPIRE is advertised, only a single NEVER policy passes. Zero, positive days, malformed policies and a failed CAPA are refused. With EXPIRE omitted, a receipt for the same account pair and identical full capabilities returns `cutover_receipt` with its original match count, even when cleanup has since removed all witnesses.

   If the receipt is missing or capabilities changed, use `rollback-check --legacy-state-dir "$LEGACY_STATE_DIR"` to compare the frozen backup to the current LIST/UIDL. Empirical evidence requires the audited RETR/QUIT collector revision and at least three distinct healthy imported UIDs with a recorded attempt, an age of at least 30 days and the same current size. Three witnesses avoid relying on one exception. Thirty days exceeds a 15-day read-mail policy. Identical capabilities cannot reveal a silent server policy change. If policy is known to have changed or the check fails, keep both timers stopped and preserve the latest state and spool.
4. Only after a successful check, restore the old code (legacy baseline `5c9ccd5`), units and Gmail credentials. Remove `gmail_credentials_file` from the active config, restore its previous `gws_bin`, check the account pair and latest `state_dir`, and reload the user service manager. Keep automatic cleanup disabled. Space `probe` and `once --max-messages 1` by the advertised login delay and verify `status` before starting both timers for collection and monitoring. Resume source deletion after reinstalling the size and ownership checks and reviewing a fresh preview.
