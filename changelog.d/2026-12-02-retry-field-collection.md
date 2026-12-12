---
date: 2026-12-02
type: changed
impact: medium
title: Confirm a field collection after a lost response
area: Planned samples
link: field:planned-samples
---
If a confirmation does not arrive, a registered sampler can send the same open collection form again. The sampler gets confirmation of the original save. If the entries differ, the laboratory keeps the original collection and staff can compare the two entries after the shipment is submitted.

## Technical notes

Migration commercial.0014 adds a device-scoped delivery identifier linked to the original collection audit event. Keep the table during code rollback. Migration reversal refuses once a delivery exists.
