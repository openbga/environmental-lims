---
date: 2026-12-11
type: added
impact: high
title: A passing calibration counts only after someone else accepts it
area: Equipment
link: laboratory:equipment-list
---
A reviewer or admin can accept a passing calibration from the equipment record with Accept, unless they recorded or performed it. Until then the use check says the calibration awaits acceptance, and the evidence kept with a batch names the acceptance that made it count. The Equipment list marks calibrations awaiting acceptance and can list those you may accept. Calibrations recorded before this release count as accepted, with an audit entry saying so. The calibration due date and the overdue list now follow the calibration that counts. A failed calibration takes effect at once and the equipment goes out of service.

## Technical notes

Migrations `laboratory.0003` (acceptances, with database checks, at insert and again at commit, that the accepting person recorded and performed nothing in the correction chain, and that no new legacy acceptance is made) and `analytical.0017` (the evidence names its acceptance). `laboratory.0003` gives every earlier passing calibration a legacy acceptance and an audit entry `equipment.calibration_accepted_legacy`, attributed to its recorder. `verify_backup_records` adds the groups `calibration_acceptances`, `failure_reviews`, `failure_review_items`, `failure_review_decisions` and `failure_review_closures` (summary generation 4; an earlier summary reads as not recorded). Stop the application before reversing a migration: `analytical.0017` reverses first and refuses, before anything is dropped, while use-check evidence, any acceptance (those counted as accepted at the upgrade included) or a failure review exists, or once the setting was acted on. Roll back the release and keep the schema.
