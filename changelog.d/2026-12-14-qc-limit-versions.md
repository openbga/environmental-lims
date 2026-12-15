---
date: 2026-12-14
type: added
impact: high
title: Adopt QC limits from a control chart as a new version with an effective time
area: QC control charts
link: analytical:chart-list
pr: 238
---
On a QC control chart, an administrator can select Adopt limits, tick the points to use, mark any as suspect, and read their count, mean, sample standard deviation and mean ± 3 standard deviations beside the limits in force. The limits they adopt are saved as a new version with a reason and an effective time, which cannot be earlier than the adoption. QC analyzed before that time keeps the limits, evaluation and disposition it had, so adopting creates no hold on approved results; QC analyzed from then on is judged against the new version. Each QC evaluation names the version it used, and Limit history lists every version with who adopted it, when, why and the points behind it. The QC limit form and the setup import still change the version in force and re-evaluate the QC it covers, as before. The batch quality control summary of new report versions prints the limits each QC measurement was judged against, also when it is within them.

## Technical notes

Migration `analytical.0019_qc_limit_versions` adds the table of adopted versions and two database triggers: the adoption record of a version cannot be changed or deleted, and a limit with adopted versions keeps its test, phase, QC type and measure. It changes no existing row. Existing limits are version 1, in force from the start, so QC evaluations, release holds and recorded dispositions are the same after the upgrade. Reversing the migration refuses once a version has been adopted. Older code ignores adopted versions and would judge all QC against version 1, so do not review or release on older code after an adoption (`docs/operations.md`). QC evidence stored on results approved from now on, and the QC summary of new report versions, also carries `limit_versions` (measure to version number) beside the limits used.
