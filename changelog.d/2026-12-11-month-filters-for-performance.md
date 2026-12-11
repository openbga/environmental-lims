---
date: 2026-12-11
type: added
impact: medium
title: Open the records behind a month of performance from the lists
area: Chains of custody
link: receipt:order-list
---
Chains of custody can be filtered by the month they were delivered in and by whether they were delivered on time, late, with a delivery target or with none. Samples can be filtered by the month received and by what happened at receipt, read from the receipt record. Batches & QC can be filtered by the month closed and by a corrective action of reanalysis or rejected data. Two new lists open the same way: Reviewed results lists approved and returned result revisions, and Issued report versions lists every version of every report, with its amendment reason.
## Technical notes
No migration. New query parameters: `delivered`, `delivery` (orders), `received_month`, `at_receipt` (samples), `closed`, `rework` (batches), `reviewed`, `decision`, `approval`, `holding`, `method` (`/analytical/review/history/`) and `released`, `kind` (`/reports/versions/`). Months are written `YYYY-MM` in laboratory time.
