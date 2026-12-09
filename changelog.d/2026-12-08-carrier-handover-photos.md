---
date: 2026-12-08
type: added
impact: high
title: Attach photos to a recorded carrier handover
area: Submissions
link: client_commercial:submission-list
---
Samplers can attach photos of bottle labels, seals and coolers to a recorded dispatch while connected on the field browser that recorded it. Clients and intake staff can download each original photo from the shipment.

## Technical notes

Migration `commercial.0016_dispatch_photo` adds immutable PostgreSQL storage for up to six original photos per dispatch. Each file can be up to 10 MiB. The migration refuses reversal once photos are stored. File and trigger inventories now cover handover photos. Verify older backups with their source release before migrating.
