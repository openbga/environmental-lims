---
date: 2026-12-10
type: changed
impact: medium
title: Equipment calibration and maintenance history can no longer be changed
area: Equipment
link: laboratory:equipment-list
---
Calibration and maintenance events on an equipment record, with their attached certificates, can no longer be edited or deleted, even outside the application. To fix a mistake, use Correct on the event, which records a new event that names the one it replaces.

## Technical notes

Migration `laboratory.0002` (reversing it drops the trigger; no history rows are removed) adds the PostgreSQL trigger `equipment_event_immutable` to `laboratory_equipmentevent` and applies to a populated database without rewriting rows, audit events or stored certificates. `verify_history_triggers`, and therefore `verify_paired_restore` and the backup inventory, list the trigger, so a restore that lacks it is reported as missing. `verify_backup_records` adds the groups `equipment_events` and `batch_equipment_checks`; a record summary saved by an earlier version lacks them and reads as "not recorded" rather than as a difference. Tooling that edits or deletes equipment events directly (including test or repair scripts) must disable the trigger deliberately first.
