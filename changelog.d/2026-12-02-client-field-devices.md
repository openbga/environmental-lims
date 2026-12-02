---
date: 2026-12-02
type: added
impact: medium
title: Register and revoke a client sampler’s field browser
area: Client submissions
link: commercial:submission-list
---
From Submissions, client samplers can give their field browser a name and check its registration while online. Intake staff can find a registration under Client submissions and revoke it with a reason when a device is lost or retired.

## Technical notes

Apply the additive commercial migration 0012_client_field_devices. Registrations are scoped to the browser, the signed-in account and its client at enrollment.
