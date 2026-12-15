---
date: 2026-12-15
type: added
impact: high
title: Attach photos to a field collection from the sampler's registered browser
area: Submissions
link: client_commercial:submission-list
pr: 252
---
On the shipment, open Field collections to attach up to six photos of the sampling point, sample or bottle label. Use the registered browser that recorded the collection while connected. Clients and intake staff can download the originals and see when they reached the laboratory without changing the submitted version or custody sheet.

## Technical notes

Migration `commercial.0019_collection_photo` stores the originals in PostgreSQL and protects them from updates and deletion. It cannot be reversed once a collection has a photo. The file inventory, `verify_stored_files` and upgrade notes now include Collection photos. Allow for up to six JPEG or PNG files of 10 MiB each per collection in database and backup storage.
