# Email2Gmail project rules

- Read README.md for operating commands and recovery semantics.
- Source cleanup defaults off. After explicit enablement and retention expiry, require fresh UIDL, matching source and Gmail content, and a final SPAM/TRASH exclusion. Persist intent before DELE. Confirm by QUIT or reconcile pending absence against a complete listing. Abort interrupted transactions and sessions with any unstaged RETR.
- Accept POP evidence only from matching, unique LIST/UIDL number sets and complete LIST-sized bodies. An imported Gmail ID has one UID owner whose marker is the first top-level X-Email2Gmail-Key. Recheck this evidence when retrying a deferred deletion.
- Keep credentials/config/runtime mail outside the repository and redact API error bodies/URLs.
- Pin both source and destination identity. Durable import intent must precede Gmail mutation.
- Never blindly retry ambiguous Gmail imports; preserve pending payloads and reconcile before declaring success.
- Preserve MIME bytes and original semantic headers. Telegram summaries contain counts/status only.
- Monitoring (`health`) stays read-only and exposes only fixed codes, counts, and scan age. A fresh scan alone does not prove successful delivery.
- Use CLI `ignore` only after operator review of a blocked ref; preserve source, spool, and the recorded error while removing that item from active monitoring.
- Requeue one operator-reviewed token under the sync lock and retain immutable history. Resume an uncertain import only with a verified spool, exact empty searches six hours apart and 404 for any saved ID. Recheck before POST and send only on zero results. An operator who checked Gmail can use a flagged token to retain an unsearchable or unresolved candidate as ignored.
- Run `python3 -m unittest discover -s tests -v` for delivery/state changes.
- Keep AGENTS.md, CLAUDE.md, GEMINI.md, and .grok/rules/GROK.md aligned.
