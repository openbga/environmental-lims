---
date: 2026-12-11
type: changed
impact: low
title: Demonstration data is ready for fast pages as soon as it is loaded
area: Dashboard
---
Seeding or resetting the demonstration now refreshes the database's planner statistics when it finishes, so the dashboard pages and their lists open at once on freshly loaded demonstration data.

## Technical notes

`seed_demo` (and therefore `reset_demo`, which calls it) ends with `ANALYZE` on the application's tables. It runs inside the command's own transaction, takes seconds on the demonstration data and needs no setting.
