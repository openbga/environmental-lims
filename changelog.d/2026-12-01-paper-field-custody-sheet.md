---
date: 2026-12-01
type: added
impact: high
title: Print a field custody sheet for a submitted shipment
area: Client submissions
---
Clients and intake staff can select a submitted version and download its paper custody sheet. It lists the samples and containers declared in that version and leaves room for collection details and signed handovers in the field.

## Technical notes

The PDF renders on request. Each sheet supports up to 1 MiB of frozen declaration data and 3,000 test and container entries combined. Shipment instructions and field notes share a limit of 64 KiB and 2,000 line breaks. A download that exceeds these limits or the 10 MiB PDF limit returns a message to arrange a paper copy with the laboratory.
