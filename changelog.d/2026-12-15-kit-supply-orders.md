---
date: 2026-12-15
type: added
impact: high
title: Check a Lab Ops supply order when packing a bottle kit
area: Bottle kits
link: receipt:kit-list
pr: 258
---
When packing, check an open supply order for the project’s client and confirm the match. The kit shows the status, shipping details and check time. Filter Bottle kits for pending links to retry, or pack with a typed reference without connecting. If the template changes after a failed lookup, check its new contents before packing.

## Technical notes

Optional. Set LAB_OPS_URL and PUBLIC_BASE_URL to HTTPS origins and LAB_OPS_SUPPLY_TOKEN to a token with orders and links scopes on a supply-only Lab Ops connection. See the supply order section in Operations for account matching and field grants. No database migration is required.
