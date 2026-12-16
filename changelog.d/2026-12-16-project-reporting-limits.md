---
date: 2026-12-16
type: added
impact: high
title: Flag results above a project’s required reporting limit
area: Projects
link: receipt:project-list
---
Project managers can record reporting limit requirements and keep a history of changes. Staff see advisory comparisons on results, in technical review and in draft release readiness.

## Technical notes

Migration `receipt.0018_project_reporting_limit` adds the project reporting limit table. Existing results and issued report versions require no data migration.
