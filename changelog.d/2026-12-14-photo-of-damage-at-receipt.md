---
date: 2026-12-14
type: added
impact: high
title: Attach a photo of damage when receiving a sample
area: Samples
link: receipt:sample-list
pr: 227
---
When a bottle arrives broken or a seal is damaged, the custodian can attach one original JPEG or PNG in Laboratory receipt photo while receiving a new sample, a sample on an existing chain of custody or an expected sample from a client submission. Staff open the unchanged file from the sample's history, which names who attached it and when and lists any photo the sampler took at the handover separately. Client accounts cannot open it, and a later receipt correction leaves it with the original inspection.

## Technical notes

Migration `receipt.0016_receipt_photo` adds the `receipt_receiptphoto` table, stored in PostgreSQL like handover photos, with a trigger that refuses updates and deletes. Reversing it is refused once any photo exists. `verify_stored_files`, its file inventory and the upgrade notes gain a `Receipt photos` category that checks each photo's byte length and SHA-256; it reports zero until a photo is attached.
