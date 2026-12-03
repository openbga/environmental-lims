---
date: 2026-12-02
type: changed
impact: medium
title: Keep the same paper custody sheet for each submitted version
area: Client submissions
---
The first download saves the paper custody sheet for that submitted version. Clients and intake staff receive the same PDF whenever they download it again, including after a software upgrade.

## Technical notes

Migration commercial.0015 adds an append-only table for custody PDFs and their SHA-256 checksums. Older submitted versions acquire a saved copy on their first download after the upgrade. The file and trigger inventories now include stored custody sheets. Verify pre-upgrade backup inventories with the application version that created them.
