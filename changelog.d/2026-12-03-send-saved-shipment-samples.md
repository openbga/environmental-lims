---
date: 2026-12-03
type: fixed
impact: medium
title: Send several saved field samples from one shipment
area: Field device
link: field:planned-samples
---
After reconnecting, a sampler can send saved collections from the same draft in any order. Each remaining sample stays available when the only shipment changes were other collections recorded by the same registered browser. A portal edit or a collection from another registration still requires a fresh review.

## Technical notes

After rolling back, keep unconfirmed entries on their registered browser. Resume retries on a version that recognizes collections recorded against an earlier shipment revision.
