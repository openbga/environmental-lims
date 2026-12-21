---
date: 2026-12-16
type: added
impact: high
title: Invite client contacts to the portal
area: Clients
link: receipt:client-list
---
Administrators can invite someone from the client record. The emailed link lets the person set a password once within seven days. The client record shows who invited them and lets administrators send a new link or deactivate access.

## Technical notes

Migration `accounts.0005_portalinvitation` adds the invitation history table. Keep the schema on a code rollback after invitations are recorded. Delivery uses the deployment’s existing email settings and public application address.
