---
date: 2026-12-15
type: security
impact: high
title: Always lock shared accounts added to an announced demonstration
pr: 257
---
A public demonstration that adds a second client later now protects the shared account’s email, password and two-factor settings on every full seed.

## Technical notes

On an existing announced synthetic demo, use `seed_demo --full` with its shared demo password. This leaves the announcement and existing passwords unchanged. No reset or migration is needed.
