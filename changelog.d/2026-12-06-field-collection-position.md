---
date: 2026-12-06
type: added
impact: medium
title: Capture device position at sample collection
area: Field work
---
Samplers can attach a device position to a collection, including when working offline. The saved reading includes coordinates, accuracy in metres and the time the device took the reading. Intake staff can trace it in shipment history, and clients and staff can read it on the matching paper custody sheet.

## Technical notes

Field pages that host a registered sampler’s collection form allow same-origin geolocation. The browser asks for location permission when needed. Use a release that supports position readings to send saved positions, submit affected shipments and generate their first paper custody PDFs.
