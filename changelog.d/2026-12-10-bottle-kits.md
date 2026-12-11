---
date: 2026-12-10
type: added
impact: high
title: Define kit templates and pack bottle kits for client projects
area: Bottle kits
link: receipt:kit-list
---
Project managers can define a kit template for a client project: which bottle types, how many of each and which tests each is for. Custodians and project managers pack a kit from a template, with an optional order number typed as a reference. Each kit keeps its own number and a copy of its bottles and tests, and prints planned bottle labels with unique barcodes.

## Technical notes

Receipt migration 0015 adds kit templates, packed kits and their planned bottle codes. Packed kits, their lines and their codes are protected from changes and deletion in PostgreSQL, and a kit is sealed in the transaction that packs it: PostgreSQL refuses new lines or codes for a kit that is not open in the current transaction, refuses to commit a kit that was left unsealed, and allows no update to a kit except sealing it. Reversing the migration works on an empty database and refuses once a template or kit exists, before anything is dropped. No setting is added and nothing calls another system.

`verify_backup_records` now also records packed kits, kit lines and kit bottles. A summary saved by an earlier version still compares: the groups it lacks are reported as not recorded, not as a difference. The history trigger inventory now lists the packed kit protections and the bottle catalog delete guard (`bottle_type_delete_immutable`).
