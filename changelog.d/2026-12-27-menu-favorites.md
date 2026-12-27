---
date: 2026-12-27
type: added
impact: high
title: Choose your top bar favorites
area: Menu
link: dashboard
---
Open Menu and select a star to add or remove a top bar link on every staff page. Administrators can choose starting links for each role in Edit role defaults. Select Reset favorites to follow your laboratory’s current defaults again.

## Technical notes

Apply core migration 0010_staff_menu_defaults. It adds a defaulted column to the laboratory record. Existing administrator Quick access pins appear alongside the starting links until the user customizes or resets their favorites.
