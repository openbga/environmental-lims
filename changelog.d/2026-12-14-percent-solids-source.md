---
date: 2026-12-14
type: added
impact: high
title: Use the sample's approved percent solids result in a dry-weight calculation
area: Batches & QC
link: analytical:batch-list
pr: 225
---
When a soil result is corrected to dry weight, choose the sample's approved percent solids result under Percent solids result in the entry grid or on the result page instead of typing the number and its source. The result keeps that result's exact value and links to the revision with its weighings, and reviewers see Source corrected if the percent solids result is corrected later; nothing already saved or issued is recalculated. Typing a value and its source stays available for a determination recorded outside the system.

## Technical notes

Migration `analytical.0018_percent_solids_source` adds a nullable `solids_source` column to result revisions and a check that a named source comes with its percent solids. It is additive. Reversing it is refused once a result names a source.
