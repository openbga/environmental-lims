---
date: 2026-12-01
type: added
impact: medium
title: Check history protections after restoring a backup
area: Backup and recovery
---
Deployers can check whether a restored database has the same history triggers as the source. The comparison identifies missing and additional triggers, changes to their definitions or functions, and changes to when they fire.

## Technical notes

New paired backups include source-triggers.json. Before upgrading the restored database, run python manage.py verify_history_triggers --compare /path/to/backup/source-triggers.json. A difference causes the command to exit unsuccessfully.
