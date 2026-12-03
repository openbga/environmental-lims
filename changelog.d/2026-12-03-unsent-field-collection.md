---
date: 2026-12-03
type: added
impact: high
title: Save a field collection when the connection drops
area: Submissions
---
A registered sampler can save an unfinished collection on their browser after opening a planned sample online. Once connected again, they can recover the entry, check whether the laboratory already received it and send it from the same account.

## Technical notes

`FIELD_OFFLINE_CAPTURE_DAYS` sets the number of days after sign-in that the field browser can save entries locally. It defaults to 7. Set it to 0 to disable new local saves. Samplers with a session opened before the upgrade need to sign in again for local saving.
