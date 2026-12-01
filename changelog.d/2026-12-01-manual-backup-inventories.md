---
date: 2026-12-01
type: added
impact: medium
title: Capture all three recovery inventories with a separately managed backup
---
Deployers running their own PostgreSQL dump can save the file inventory, record counts and history trigger fingerprints as seen by that backup while staff continue entering records. The saved inventories can be compared after a restore.

## Technical notes

`verify_backup_records` and `verify_history_triggers` now accept `--snapshot ID`, as `verify_stored_files` already does. Keep the exporting transaction open through capture and the schema stable throughout the backup. All three commands retain their version 1 inventory formats.
