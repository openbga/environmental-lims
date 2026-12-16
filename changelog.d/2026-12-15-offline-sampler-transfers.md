---
date: 2026-12-15
type: added
impact: high
title: Record a bottle transfer on two devices without a connection
area: Submissions
link: client_commercial:submission-list
pr: 264
---
Both samplers can prepare an accepted shipment, then save their own observations in Field work while offline. Either can send first from Field device. Check both names, bottle lists, device times and laboratory times on the shipment. Until the entries agree on who transferred which bottles, they stay unpaired.

## Technical notes

Reopen Field work online after the upgrade. Prepare on each registered browser before leaving coverage. The browser stores other sampler names and bottle choices for the offline period. Unsent entries stay in separate browser storage. Keep this version available to recover entries during a rollback. Earlier releases cannot display the new actions. No database migration is needed.
