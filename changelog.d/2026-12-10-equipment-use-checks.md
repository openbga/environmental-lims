---
date: 2026-12-10
type: added
impact: high
title: Check equipment when it is chosen for a batch
area: Equipment
link: laboratory:equipment-list
---
An admin can turn on use checks from Equipment, under Use checks. Choosing equipment for a batch is then refused, with the reason, when it is out of service or retired, has no calibration recorded, failed its latest calibration or is past its calibration due date. A calibration without a due date passes. Each passing choice keeps its evidence on the batch under Equipment use checks and on the equipment record under Use in batches, and that evidence cannot be changed. Checks are off until an admin turns them on, and equipment on a batch stays informational while they are off.

## Technical notes

Migrations `laboratory.0002` (the equipment setting, one row created off by default and recreated on demand if a reset removes it, plus the event trigger) and `analytical.0016` (`BatchEquipmentCheck` with the trigger `batch_equipment_check_immutable`, depending on `laboratory.0002`). Both refuse to reverse, before anything is dropped, once there is something to lose: while any evidence exists or once the setting was turned on or changed (`analytical.0016` checks both, because it is reversed first). A reversal takes its locks in the same order as the application (setting, then evidence) and gives up after 5 seconds with "Stop the application or wait for work in progress, then retry." when staff are working. Supported rollback: roll back the application release and keep the schema; the earlier release ignores the new tables and the trigger keeps protecting events. Reverse the migrations only on a database where checks were never turned on, or restore a backup taken before the upgrade. No setting or environment variable to configure.
