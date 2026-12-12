---
date: 2026-12-10
type: added
impact: high
title: Email client users when samples arrive, a receipt problem needs their decision, and a report is issued or amended
area: Client notices
link: client-notice-list
---
The laboratory can now email its client portal users about received samples, a sample held for the client's decision, and reports issued or amended. Messages carry no results and link to the portal. Each kind is off until an admin turns it on in Client notice settings, clients can switch kinds off for themselves under Email notices, and project managers and admins can follow delivery and send a failed notice again from Client notices.

## Technical notes

Migration `core.0007_client_notices` adds four switches to the laboratory record (all off) and the notice table. It refuses to reverse once a notice exists or a kind is switched on (the check locks the settings and notice tables first and waits up to five seconds for writers); to return to an earlier release, roll the application code back and leave the migration applied (the earlier code ignores the additive schema). Reverse any migration only with the application stopped: on a running system the reversal may stop with a lock timeout or a deadlock error, or a request in flight may fail, and no recorded data is lost (see "Stop the application before reversing any migration" in `docs/operations.md`). Set `EMAIL_BACKEND` to a real backend and `PUBLIC_BASE_URL` to the portal address; without both nothing is recorded. `CLIENT_NOTICE_INLINE_SECONDS` (default 5, 0 turns it off) is the total time a receipt or release request may spend sending its notices right after it commits: it limits when a new message may start and the request's total wait for database locks, and a mail-server operation already in progress may run to its own timeout. There is no background worker: schedule `python manage.py send_client_notices` to send pending and failed notices. Delivery is at least once. See "Client email notices" in `docs/operations.md`.
