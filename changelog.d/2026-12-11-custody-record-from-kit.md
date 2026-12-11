---
date: 2026-12-11
type: added
impact: high
title: Start a chain of custody from a packed bottle kit
area: Submissions
link: client_commercial:submission-list
---
A client user, including a registered sampler in Field work, can enter a kit number or any bottle code on Submissions → Start from a kit and get a draft chain of custody for the kit's project. Each bottle type in the kit becomes a planned sample with its tests, container type, preservative and exact volume filled in, and the kit's bottle codes are its planned bottle codes: they print on the draft's labels, find the sample in Planned samples (also offline on a prepared device and with the camera), appear in carrier and direct handovers and are matched at receipt. A kit has one record at a time; deleting the draft frees it. Staff see the record on the kit and the kit on the submission and at receipt.

## Technical notes

Commercial migration 0018 adds the link between a submission and its kit (`commercial_submissionkit`, one per kit and one per submission) and the kit bottles assigned to each planned sample (`commercial_submissionbottle`). Stop the application before reversing a migration: the guard protects data, not live traffic, so on a running system a reversal may stop with a lock timeout or a deadlock error, or a request in flight may fail, and no recorded data is lost. Reversal works while neither the link table nor the assigned-bottle table holds a row and refuses once either does, before anything is dropped: it locks the kit, kit bottle, submission, link, sample and assigned-bottle tables in the order a start writes them, fails with a message after five seconds if they are in use, and leaves every table intact when it refuses. Discarding the draft removes the link and frees the kit.

`verify_backup_records` records the links and assigned bottles as two more groups (`kit_custody_links`, `kit_custody_bottles`), a new generation of the summary after the one that added kits. A summary saved by an earlier version still compares and reports the groups it lacks as not recorded. The invalid-code message of the planned bottle lookup no longer says "PLN". No setting is added and nothing calls another system.

Kits packed from now on record the analyte and method version of each test (as `analyte_id` and `method_id` in the packed line, which is data in an existing column, so no schema change). A record can be started only while each packed test is still that test with the same names, unit and matrix. A kit packed before this release has no identifiers, so it can be started only if its names still match and the audit trail shows no change to its test, analyte or method since it was packed.
