---
date: 2026-12-19
type: added
impact: high
title: Work in several laboratories with one account
area: Laboratory profile
link: lab-profile
---
Staff can switch between assigned laboratories, each with its own projects, samples, methods, work queues and report identity. The organization shares clients and contacts. Client users can switch laboratories in the portal and see only their own work.

## Technical notes

Run migrations with the database owner. Existing records belong to the original laboratory. Before adding another lab, configure a separate web login subject to PostgreSQL row security and run check_lab_access with that login. Gunicorn accepts WEB_DATABASE_URL when commands use the owner’s DATABASE_URL. Follow Multi-lab operation in docs/operations.md. Use the owner for backups and verification. For setup corrections, --for-lab selects an existing laboratory by name. After adding a second lab, rollback requires a compatible release or a backup restore.
