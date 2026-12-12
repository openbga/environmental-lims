---
date: 2026-12-05
type: added
impact: high
title: Confirm the collection time at receipt when the field clock exceeds the lab limit
area: Submissions
link: commercial:submission-list
---
When a sample’s device clock check places it outside the laboratory’s limit, receiving staff must check the collection time against the field record. The submission history shows who confirmed the time, the original clock check and the limit used.

## Technical notes

`FIELD_CLOCK_CONFIRMATION_MINUTES` sets the limit in whole minutes and defaults to 5. A range must lie wholly beyond the limit in either direction to require confirmation. Set it to 0 to require confirmation for any range wholly ahead or behind.
