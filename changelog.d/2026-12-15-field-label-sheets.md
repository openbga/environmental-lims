---
date: 2026-12-15
type: added
impact: high
title: Print single-use bottle labels before a field trip
area: Submissions
link: commercial:field-label-list
---
From Client submissions, open Field label sheets to issue up to 200 numbered barcodes for a client. Print one per bottle. The register records who issued the sheet and when. Check with the field crew before reprinting unused labels because a collection can still be on a device without a connection.

## Technical notes

Migration `commercial.0020_field_label_sheets` creates two tables with history triggers for issued numbers and their assignments. Keep both during rollback. Stop application traffic before reversing the migration. Reversal refuses once a sheet exists. Older code cannot identify these field labels. The recovery summary adds `field_label_sheets` and `field_label_claims`. It accepts complete earlier summaries and identifies the missing groups.
