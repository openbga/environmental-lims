---
date: 2026-12-17
type: changed
impact: low
title: Web addresses in announcements are links
area: Announcements
link: announcement-list
---
Web addresses and email addresses in an announcement's message now open as links on the sign-in page, the staff dashboard and the client portal home page. Line breaks are kept and any other formatting is still shown exactly as typed.

## Technical notes

Existing announcements whose message contains a web or email address show it as a link from this release, with no data change. For a public demonstration, `seed_demo --announce-accounts` (and so `reset_demo --announce-accounts`) also posts a second announcement on the sign-in page and the staff dashboard, once, listed below the demo accounts; see Public demonstration in `docs/operations.md`. Without that option nothing new is posted.
