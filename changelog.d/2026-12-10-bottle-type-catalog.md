---
date: 2026-12-10
type: added
impact: high
title: Maintain the bottle types the laboratory supplies
area: Catalog
link: catalog:bottle-type-list
---
Staff can find a bottle by code, container type or preservative and check its nominal volume and the tests it serves on the Bottle types tab in Catalog. Administrators can add, edit, retire and reactivate bottle types, and choose the tests each bottle serves, with a history of each change.

## Technical notes

Catalog migration 0003 adds the bottle type table and the table of tests each type serves, and protects bottle type records from deletion. Reversing the migration works on an empty database and refuses once a bottle type exists.
