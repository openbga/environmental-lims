---
date: 2026-12-02
type: added
impact: medium
title: Compare shipment seal numbers at receipt
area: Client submissions
---
Clients can enter custody seal numbers on a shipment and print them on the paper custody sheet for each submitted version. At receipt, staff can compare the accepted numbers with the physical seals and record their condition.

## Technical notes
Apply commercial migration 0013 to add the optional shipment seal field. Earlier submitted versions keep their original declarations. If you roll back the application, resume submission of drafts containing seal numbers after restoring a version that includes this field.
