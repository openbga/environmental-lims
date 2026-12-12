---
date: 2026-12-01
type: added
impact: medium
title: Check all three backup inventories after a restore
---
Deployers can verify stored files, recovery record counts and history triggers together after restoring a database. A failed comparison identifies the inventory and the difference to investigate.

## Technical notes

Point DATABASE_URL at the restored copy and run `python manage.py verify_paired_restore --inventory-dir PATH` with the three source inventory files. The comparisons share one read-only PostgreSQL snapshot. For an older backup with fewer inventories, use the individual comparison commands.
