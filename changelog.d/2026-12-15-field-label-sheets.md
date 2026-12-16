---
date: 2026-12-15
type: added
impact: high
title: Print field labels, record codes offline and match bottles at receipt
area: Submissions
link: commercial:field-label-list
pr: 267
---
From Client submissions, open Field label sheets to issue up to 200 numbered barcodes for a client. Print one per bottle. The register records who issued the sheet and when. Check with the field crew before reprinting unused labels because a collection can still be on a device without a connection.

On a new collection, choose Use preprinted field labels. Enter one code per bottle or scan it in Field work offline. Check the codes beside the containers on the saved copy. Intake sees the same codes on the submitted version and can scan them at receipt. A refusal leaves the collection and photo on the browser for correction. A replacement marked FIELD COPY belongs only on the original bottle.

## Technical notes

Migration `commercial.0021_field_label_sheets` creates two tables with history triggers for issued numbers and their assignments. Keep both during rollback. Stop application traffic before reversing the migration. Reversal refuses once a sheet exists. Older code cannot identify these field labels. Pause edits to affected shipments, including returned samples, until compatible code is running. The recovery summary adds `field_label_sheets` and `field_label_claims`. It accepts complete earlier summaries and identifies the missing groups. Reopen Field work and prepare projects again. Saving field labels updates local storage in place. Use a compatible version to send saved entries and retain browser data on rollback.
