---
date: 2026-12-15
type: security
impact: high
title: Update Django to 5.2.20
pr: 253
---
This release includes the Django 5.2.20 security update.

## Technical notes

Rebuild the application image or run `uv sync --locked --no-dev` with the updated lockfile. Restart the application on the new build. This patch requires no database migration.
