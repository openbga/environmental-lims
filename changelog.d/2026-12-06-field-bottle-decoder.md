---
date: 2026-12-06
type: changed
impact: medium
title: Scan planned bottle labels in more browsers
area: Field work
---
Samplers can use Scan with camera on Planned samples and Prepare shipment even when their browser has no built-in barcode reader. They can start a scan after losing signal if the page is still open and the sample is ready offline.

## Technical notes

The lookup pages serve a pinned JavaScript Code 128 reader with the application. Camera frames are processed on the device under the existing content security policy.
