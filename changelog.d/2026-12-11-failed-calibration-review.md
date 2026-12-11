---
date: 2026-12-11
type: added
impact: high
title: Review the batches that used equipment before it failed a calibration
area: Equipment
link: laboratory:equipment-list
---
Recording a calibration as not acceptable now opens a review listing the batches that used the equipment from its last accepted passing calibration through the day of the failure, with their result revisions and issued reports. A reviewer or admin records a decision and reason for each batch and closes the review. The equipment returns to service only when the review is closed and a later passing calibration has been accepted by someone else. A batch recorded only under an asset ID that more than one instrument has carried is listed in each such instrument's review as an uncertain item, to be decided like any other. The Equipment list shows and filters open reviews.

## Technical notes

Migration `laboratory.0003` adds the review tables, which PostgreSQL protects as history: a review is sealed when its batches are written (items cannot be added later, and a review left unsealed cannot commit), decisions and the closing are append-only, a decision cannot follow a closing and a closing needs every item decided. Reviews are not opened retroactively for failures recorded before this release, but return to service and the use check still require an accepted passing calibration after such a failure. New batch assignment audit events carry the equipment id. Reversal guidance as for the calibration acceptance entry.
