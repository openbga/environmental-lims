---
date: 2026-12-15
type: added
impact: high
title: Download the accepted declaration with its signed-in handovers
area: Submissions
link: client_commercial:submission-list
pr: 263
---
After a handover, open Field custody record on the shipment. Clients and intake staff can download the declaration with sampler transfers, carrier dispatches, direct handovers and laboratory confirmations. Saved copies keep earlier downloads available. The original paper custody sheet stays unchanged.

## Technical notes

Migration `commercial.0020_field_custody_file` stores one PDF and checksum per downloaded set of actions. The file inventory and upgrade notes include Field custody PDFs. Keep the table on rollback. Reversal refuses once a file exists. Allow for up to 10 MiB per saved copy in the database and backups.
