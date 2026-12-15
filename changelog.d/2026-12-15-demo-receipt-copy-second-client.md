---
date: 2026-12-15
type: added
impact: low
title: The full demonstration shows a client's receipt copy and a second client account
pr: 248
---
The synthetic demonstration now has a portal shipment of demo_client that the laboratory has partly received, with a bottle broken in transit and a later correction, so the receipt copy can be opened and printed without recording a receipt first. A second client account, demo_sewer_client, is listed with the other demo accounts and shows that each client is refused the other's records.

## Technical notes

Only `seed_demo --full` (and `reset_demo --full`) adds these records and the `demo_sewer_client` account, which uses `DEMO_PASSWORD`. With `--announce-accounts`, the sign-in announcement is now posted after the full demonstration is seeded so it can list that account; an announcement already posted on an existing database is left as it is.
