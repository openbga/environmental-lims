---
date: 2026-12-10
type: security
impact: medium
title: Submitted versions of a custody record can no longer be changed in the database
area: Client submissions
link: commercial:submission-list
---
Once a client sends a chain of custody, the laboratory database refuses any change to what was submitted or to who submitted it, and refuses to delete a submitted version. Intake, the paper custody sheet and receipt therefore always read what the client actually sent. Accepting or returning a version works as before.

## Technical notes

Migration `commercial` 0017 adds a PostgreSQL trigger `submission_snapshot_immutable` on the submitted versions table. It allows only the review decision columns (outcome, decided at, decided by, decision note) to change and refuses every other update and any delete. It reads any populated database as it is and rewrites no row. Reversing the migration drops only the trigger and its function, so reversal stays allowed. The history-trigger inventory discovers the new trigger by its name (it ends in `_immutable`). Comparing an inventory saved before this release reports the trigger as Added, as for any release that adds one, so take a new inventory after upgrading.
