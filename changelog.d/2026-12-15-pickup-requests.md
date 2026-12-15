---
date: 2026-12-15
type: added
impact: high
title: Match a shipment to a pickup request and check the courier at receipt
area: Submissions
link: commercial:submission-list
pr: 260
---
Registered client samplers and intake staff can record a pickup reference on a submitted or accepted shipment. With a pickup connection, they can confirm an open request for the same client and check it again later. Intake can review the latest details even if Lab Ops is unavailable, retry a pending custody link and confirm or change the suggested courier at receipt.

## Technical notes

The optional connection is off by default. Use a separate pickup-only grant with `LAB_OPS_PICKUP_TOKEN`, the existing HTTPS origins and an optional `LAB_OPS_PICKUP_FORM_PATH`. The API omits ticket category. Limit each connection to its own categories for both reads and links. Identical pickup and supply tokens disable both integrations. Keep connections disabled on restored test copies. See the Lab Ops pickups section in the operations guide.
