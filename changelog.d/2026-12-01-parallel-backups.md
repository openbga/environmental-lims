---
date: 2026-12-01
type: added
impact: medium
title: Back up tables in parallel
area: Backup and restore
---
Deployers can choose how many tables to back up at once. After restoring the archive, they can check the files, record counts and history triggers against the same snapshot.

## Technical notes

Add `--jobs 4` to `backup_with_inventory` for a four-worker directory archive. Keep the entire `database.dump` directory with the three JSON inventories. The default still writes a single custom-format file.
