# Operations: backup, restore and recovery

Runbook for operators of a self-hosted deployment. It covers what to protect and how to prove
a restore. Settings and setup steps live in the [README](../README.md); design rationale in
[architecture](architecture.md). Commands use placeholder credentials; keep real ones in your
shell or secret manager, never in Git, tickets or logs.

## What is protected

All state is in PostgreSQL: results and revisions, custody and audit events, issued report PDFs
and snapshots, stored custody sheet PDFs, handover and field collection photos, subcontract source PDFs, EDD exports and confirmed
result import uploads. Allow up to 1 MiB of source data per confirmed file import when sizing
the database and its backups, including separate imports of worksheets from one file. Each
carrier dispatch or direct handover to intake, and each field collection, can hold up to six original
photos of up to 10 MiB each.
There is no file storage to back up separately. The container filesystem is disposable.

Treat every dump as sensitive. It holds lab records and account data, including each user's
authenticator-app (TOTP) secret and recovery codes: the installed django-allauth stores them
unencrypted unless the deployment configures its encryption hook, which this project does not.
Encrypt backups and restrict who can read them.

`SECRET_KEY` is not stored in the database; keep it in your secret manager. Changing it signs
users out and invalidates outstanding password-reset and email-confirmation links, sign-in codes
and CSRF tokens. It does not make MFA enrolments unusable, because allauth does not derive MFA
secrets from it. Keep the same key when recovering unless you intend those effects.

**Immutability protection, exactly.** Row triggers named `*_immutable` on the history tables
(among them audit and custody events, result revisions, issued reports, invoices and files,
stored custody sheets, EDD exports, subcontract and external results, MDL records, storage
temperature readings and uploaded laboratory logos; `verify_history_triggers` inventories all of them) raise an error on
`UPDATE` or `DELETE`. Three of them reject only an `UPDATE`: one that changes an analytical
batch's identity columns, a QC measurement's analytical batch, or the test, phase, QC type or
measure of a QC limit that has versions adopted from a control chart. A fourth, on those adopted
versions, rejects a `DELETE` and any `UPDATE` other than to the bounds and the active switch, which
the QC limit form and the setup import correct while the version is in force. They do not block `INSERT`, so `pg_restore` works. They do not block
`TRUNCATE`, `DROP TABLE` or schema changes, and the table owner or a superuser can disable them
(`ALTER TABLE ... DISABLE TRIGGER`, `session_replication_role`). Use a separate runtime login
for multiple labs. Do not repair history in place. Restore into a new database
and compare instead. This is not tamper evidence against database administrators.

## Multi-lab operation

Upgrading leaves the original lab, sample identifiers, users, file bytes and issued versions
in place. A single-lab installation can keep its existing database login. Before adding
another lab, rehearse the upgrade on a restored copy. Allow a maintenance window for new
indexes and foreign keys and check space on the target. Take a current paired backup.

1. Run `python manage.py migrate --noinput` as the schema owner. Use the owner for every
   whole-database backup, restore and inventory check, including after adding labs.
2. Provision a separate web login on the **same database** with no ownership, owner group
   membership, schema creation, superuser, `BYPASSRLS` or `TRUNCATE` privilege. Keep the
   login private. In a database dedicated to this application, the following grants are
   sufficient for an existing login named `lims_web`. Repeat after migrations add objects.

   ```sql
   GRANT USAGE ON SCHEMA public TO lims_web;
   GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO lims_web;
   GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO lims_web;
   ```

3. Supply that login as `DATABASE_URL` to the web process. When using the packaged
   Gunicorn service with a shared environment for pre-deploy and runtime, leave the owner
   in `DATABASE_URL` for commands and set `WEB_DATABASE_URL` to the web login for Gunicorn.
   The latter override applies only at WSGI startup. Restart all web workers on the same
   release. Run `python manage.py check_lab_access` with the **web** login as `DATABASE_URL`
   before expansion and after upgrades. For the packaged service use
   `DATABASE_URL="$WEB_DATABASE_URL" python manage.py check_lab_access`.
4. Verify `/ready/` and sign in to the original lab. A staff superuser with the admin role
   adds a lab under **Setup → Laboratory profile → Add lab**. Verify its empty queues,
   set up its profile and methods, then choose **Manage access** to assign staff. Review
   the role and release permissions that will apply at every assigned lab. Test a user
   assigned to only one lab and a client account with records in both.

The first expansion assigns existing staff to the original laboratory. Each new lab starts
with its creator. All labs use the deployment time zone. A web login that bypasses row
security blocks expansion, and on a multi-lab deployment makes `/ready/` return 503 and
prevents operational access. Check the login and rerun the preflight if this happens.
Do not run old workers or demo seed/reset jobs against a multi-lab database.

To correct a laboratory name, run `setup_lab` as the database owner with
`--for-lab "Current name" --update-lab --lab-name "Corrected name" --admin-username owner`.
Name a staff superuser assigned to that laboratory with the admin role. Omitting
`--for-lab` selects the original laboratory. Issued reports keep their earlier identity.
Use the same selector with `--sync-timezone` to align each recorded zone after a
deployment-wide time zone change. Account roles always apply to all assigned labs.

After restoring a backup, run `ANALYZE;` on the restored database as its owner
before serving requests. A dump does not include the planner statistics needed
for report and dashboard queries on laboratory data.

Before expansion, an earlier compatible release can use the original records. **After
expansion, never roll back to single-lab code.** The isolation migration refuses reversal
with multiple labs. Recover with a compatible release or restore a verified pre-expansion
backup into a separate database and reconcile later changes before cutover.

## Decisions the operator must make

The software does not choose these. Record them before real data.

| Decision | Notes |
| --- | --- |
| Recovery point and time objectives | Render point-in-time recovery covers 3 days on Hobby workspaces and 7 on Pro or higher; Free databases have none ([Render backups](https://render.com/docs/postgresql-backups), checked 2026-11-09). |
| Off-provider destination and encryption | Render keeps logical exports seven days only. Store your own copies encrypted (for example `age` or `gpg`) at a location you control. |
| Retention period and responsible person | Lab policy and regulation decide; the software infers none. |
| Restore-test cadence | Suggested minimum: before go-live and after any major version or migration change. |

## Take a backup

Use PostgreSQL client tools of the same major version as the server (17).
`SOURCE_URL` is the database's external connection string; the Render dashboard shows it, and
your IP must be on the database allow list (the Blueprint default is empty, so none).
If you cannot connect externally, use the dashboard **Recovery → Create export**
instead, which yields a `.dir.tar.gz` directory-format archive for `pg_restore`.

For a backup with a comparable file inventory, use the shared snapshot procedure below.
For a dump alone, run:

```sh
export SOURCE_URL='postgresql://USER@HOST/roots'   # placeholder; put the password in .pgpass
pg_dump --format=directory --jobs=4 --no-owner --file=roots-$(date -u +%Y%m%dT%H%MZ).dump "$SOURCE_URL"
```

Encrypt and copy the result off-provider, then record its date and size. Also capture a
verification summary (see below) beside it so a later restore can be compared.

### Take a backup with a matching file inventory

On a Linux or macOS backup host, install the source application and put PostgreSQL 17
`pg_dump` on `PATH`. The web image does not include PostgreSQL client tools. Point
`DATABASE_URL` at the source database. Use your usual PostgreSQL password file.
Choose a new directory inside an existing private backup location outside the checkout.
Run between deployments and keep the schema, triggers and their functions unchanged until
the backup finishes. Staff can continue entering records.

```sh
backup_dir="/path/to/private/backups/roots-$(date -u +%Y%m%dT%H%M%SZ)"
python manage.py backup_with_inventory --output "$backup_dir"
```

The default creates a single custom-format archive at `database.dump`. For a larger
database, add `--jobs 4` to dump up to four tables at once. With more than one job,
`database.dump` is a directory. Choose the job count to fit the server's capacity.
Four jobs use six source connections in total, including the dump leader and the
application connection that holds the snapshot. [PostgreSQL 17 parallel dumps](https://www.postgresql.org/docs/17/app-pgdump.html)

Both modes save `source-files.json` (verified file inventory), `source-records.json`
(recovery record summary) and `source-triggers.json` (history trigger inventory) from
the archive's snapshot. Check the exit status, then encrypt and retain the entire backup
directory, including every file inside a directory archive. An interrupted run can
leave partial output. Retry with a fresh path.

On macOS a parallel dump uses a private temporary connection file named
`openbga-backup-service-*` in the backup user's temporary directory. It can contain
database credentials. The command removes it on normal exit and on handled errors. If
the process is killed, check for a file left by that run and remove it once its workers
have stopped.

To verify the backup, [create an empty restore database](#restore-into-an-isolated-database)
and set `TARGET_URL` to its connection string. Run the source application against that copy.

```sh
pg_restore --dbname="${TARGET_URL:?Set TARGET_URL to the empty restore database}" \
  --single-transaction --exit-on-error --no-owner --no-privileges "$backup_dir/database.dump" &&
  DATABASE_URL="$TARGET_URL" python manage.py verify_paired_restore --inventory-dir "$backup_dir"
```

#### Parallel directory-format dumps

Use `backup_with_inventory --jobs` as described above for a parallel dump with all three
inventories. If you run `pg_dump` yourself, you can capture the same three inventories
from its snapshot while staff continue working. Use the source application version and
keep the schema, triggers and their functions unchanged until all four commands finish.
Supply the same password-free `SOURCE_URL` in both terminals.

In the first terminal, run `psql -X --dbname="$SOURCE_URL"` and export a snapshot:

```sql
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT pg_export_snapshot();
```

Leave that session open. In a second terminal, in the source application environment, run
the following, pasting the returned ID at the prompt. Set `backup_root` to an existing
private backup directory outside the source checkout.

```sh
backup_root=/path/to/private/backups
printf 'PostgreSQL snapshot ID: '
read -r backup_snapshot
backup_dir=$(mktemp -d "$backup_root/roots-backup-XXXXXXXX") &&
  pg_dump --dbname="$SOURCE_URL" --snapshot="$backup_snapshot" --format=directory --jobs=4 --no-owner \
    --file="$backup_dir/database.dump" &&
  DATABASE_URL="$SOURCE_URL" python manage.py verify_stored_files --snapshot "$backup_snapshot" --format manifest \
    > "$backup_dir/source-files.json" &&
  DATABASE_URL="$SOURCE_URL" python manage.py verify_backup_records --snapshot "$backup_snapshot" \
    > "$backup_dir/source-records.json" &&
  DATABASE_URL="$SOURCE_URL" python manage.py verify_history_triggers --snapshot "$backup_snapshot" \
    > "$backup_dir/source-triggers.json"
```

Check the exit status of the command chain. Keep the exporting session open until the
commands finish, then enter `ROLLBACK;` there. If any command fails, start again with a
fresh snapshot and directory. Shell redirection can leave empty or incomplete files.
Encrypt and retain the successful dump and its three inventories together. After
restoring `database.dump`, run `verify_paired_restore` against the restored copy.

PostgreSQL makes an exported snapshot available for import while its transaction is open.
Each reader sees the same committed records, even when another session adds a file
or an audit event between the dump and an inventory check. [PostgreSQL 17 snapshot synchronization](https://www.postgresql.org/docs/17/functions-admin.html#FUNCTIONS-SNAPSHOT-SYNCHRONIZATION-TABLE) · [pg_dump snapshot option](https://www.postgresql.org/docs/17/app-pgdump.html)

## Restore into an isolated database

Never restore over the live database. Create an empty, separate PostgreSQL 17 database (a
second Render database, or the local Compose database on port 55432) and an app environment
that points only at it.

```sh
export TARGET_URL='postgresql://roots:roots@127.0.0.1:55432/roots_restore_check'   # placeholder
psql 'postgresql://roots:roots@127.0.0.1:55432/postgres' -c 'CREATE DATABASE roots_restore_check'
pg_restore --exit-on-error --no-owner --no-privileges --jobs=4 --dbname="$TARGET_URL" roots-YYYYMMDDTHHMMZ.dump
```

- `pg_restore` targets an empty database; `--clean` drops objects first and is not needed here.
- `--single-transaction` gives all-or-nothing behaviour but cannot be combined with `--jobs`.
- Roles named in the dump may not exist on the target; `--no-owner` makes you the owner.
  The runtime role then needs ordinary table privileges on the restored objects.
- Source of semantics: [pg_restore](https://www.postgresql.org/docs/17/app-pgrestore.html).

For a Render point-in-time recovery, the platform creates a **new** database instance; do
not delete the original until you have verified the new one.

## Verify the restore

For a source comparison, capture the inventories from the backup snapshot as described
above. Alternatively, pause writes before the backup and keep them paused through all
source checks. With a provider export that does not share its snapshot, this
pause is necessary to compare a separately captured inventory or summary. The restored
database can also be checked on its own. Run the restore checks with the source application
version, `DEBUG=false` and `DATABASE_URL` pointing to the restored database.

Use `verify_paired_restore --inventory-dir PATH` when the directory contains all three
source inventories. It checks stored file integrity, recovery record counts and history
triggers in one read-only PostgreSQL snapshot. Keep the inventories and schema unchanged
during the comparison. The command prints the three summaries only after all checks pass.
On the first failure it exits with an error. A comparison error names the source inventory
and gives the underlying diagnostic. The directory can contain just the inventories once
the archive has been restored.

If an older backup contains only some of the inventories, run the individual comparisons for
the references available. For example, `verify_backup_records --compare PATH/source-records.json`
names groups whose count or greatest identifier changed. Matching these figures can still
miss edits to individual rows. Compare a complete summary from one version. The comparison
identifies any groups added later as not recorded. Backups before `commercial.0021` lack
`field_label_sheets` and `field_label_claims`. Backups before `laboratory.0005` lack
`storage_temperature_readings`. That group includes original readings and their corrections.

For a separately managed backup with writes paused, save the JSON with
`python manage.py verify_backup_records > source-records.json` on the source. For older backups, compare any
saved SQL figures with this query on the restored copy.
An older paired backup with only a dump and file inventory still supports the file
comparison. Comparing historical counts requires figures saved from the original snapshot.

```sql
select 'audit', count(*), max(id::text) from core_auditevent
union all select 'custody', count(*), max(id::text) from receipt_custodyevent
union all select 'result_revisions', count(*), max(id)::text from analytical_resultrevision
union all select 'report_versions', count(*), max(id)::text from reporting_reportversion
union all select 'report_files', count(*), null from reporting_reportfile
union all select 'issued_invoices', count(*), max(id)::text from commercial_issuedinvoice;
```

1. `python manage.py migrate --check` exits successfully (no unapplied migrations).
2. The restored record summary matches the source summary saved with the backup.
3. Compare history triggers against the source before upgrading. Use the same application
   version, PostgreSQL 17 and schema names on both sides. For a paired backup, run
   `python manage.py verify_history_triggers --compare /path/to/backup/source-triggers.json`.
   It names missing, additional and changed triggers. For each trigger ending in
   `_immutable` on an application table, it compares the firing mode and fingerprints of
   the trigger definition and its directly called function. A match means the restored definitions and
   modes agree with the source, including any protection already disabled there. The
   rehearsal separately exercises history protections on its disposable restored copy.
   For a separately managed dump, capture `source-triggers.json` with the shared
   snapshot procedure above. Older backups can still use
   the file and record comparisons for which they have references. A trigger comparison
   needs an inventory captured from the source at backup time.
4. Run `python manage.py verify_stored_files` on the restored database. This read-only check
   first compares the recorded migrations with those known to the running application. If it
   reports unapplied or unknown migrations, check the database connection and the application
   version used for the backup before retrying. A mismatch stops the scan before it produces
   file counts or an inventory. The migration check uses the same snapshot as the file scan.
   The command compares stored bytes with their recorded SHA-256 and, where available, byte count. A
   standalone run reads every category and its audit records from one PostgreSQL snapshot.
   Files committed after the first read appear on the next run. To match an inventory to a
   concurrent backup, use the [shared snapshot procedure](#take-a-backup-with-a-matching-file-inventory).
   A program that calls the command inside an existing transaction supplies its own isolation
   level. [PostgreSQL 17 transaction isolation](https://www.postgresql.org/docs/17/transaction-iso.html#XACT-REPEATABLE-READ)

   The check covers issued report and invoice PDFs (including amendments and voids), stored
   custody sheet PDFs, subcontract source PDFs, electronic deliverable exports, laboratory
   logos, original result import files and files attached to equipment events, training
   records and nonconformance events. Each issued report version and each issued or voided
   invoice must have its file. Custody sheet checks validate stored PDFs against their
   recorded SHA-256. A submission version gets a stored PDF on its first successful download.
   The `Handover photos` and `Collection photos` (sampler) and `Receipt photos` (laboratory
   receipt) categories check each stored photo’s byte length and SHA-256.
   Compare against the file inventory saved with the backup to detect a missing sheet or photo.
   For each original and amended report, the command also recalculates the checksum of the
   frozen report content used for result downloads. It compares that checksum with the one
   on the issued version and the copy in its snapshot. If the snapshot names a laboratory logo,
   its SHA-256, image type, width and height must match the stored logo identified by that checksum.
   Use the reported version ID to find the original image in the backup, even if the
   laboratory has since replaced or removed its logo. The separate `Laboratory logos`
   check verifies the stored image bytes. Each version must also have exactly one release or
   amendment event with the same issuer, report number, version, predecessor, PDF size,
   PDF checksum and frozen content checksum. Use the report version ID to investigate a
   mismatch. If an event survives without its version, the command reports the audit event
   ID. The `Report PDFs` count includes each version once and each orphan event once.
   For an invoice, the command checks that its draft has exactly one issue event and that
   the recorded invoice number, issue time (to the microsecond) and PDF checksum match.
   The issuer on the invoice must match
   both the staff member who performed the issue action and the issuer recorded in its details.
   A voided invoice must still match its original issue event. Its void event must show
   the transition from issued to voided. The invoice number, PDF checksum, original issuer
   and original issue time must match before and after the void. The staff member, reason and time of the void must agree
   with the restored draft at the precision recorded in the audit event. An invoice still
   marked issued must have no void event.
   Under `Issued invoice PDFs`, use the invoice ID to investigate a status or history
   discrepancy. If the document is missing from an issued or voided draft, the check
   reports the draft once. An issue or void event whose target is missing or invalid
   is reported by audit event ID.
   For an electronic data deliverable, check the `EDD export ZIPs` category. Each ZIP
   must have exactly one original export event with the same ZIP checksum, report number,
   version number and report content checksum. Use the export record ID to investigate
   a mismatch, or the audit event ID to trace a missing export record.
   Under `Subcontract source PDFs`, each original and corrected source needs one matching
   result entry for its dispatch and source version. The staff member, source record ID,
   PDF byte count and SHA-256 must agree with that entry. Use the subcontract result ID
   to trace a file with inconsistent history, or the audit event ID to find an entry whose
   source is missing.
   Under `Equipment event evidence`, the command compares attached calibration and maintenance
   files with the audit entry for the original work or correction. It checks the filename,
   checksum, equipment, event, kind of work, staff member who recorded it and any event it
   corrected. A surviving entry that mentions an attachment can reveal a missing file or
   equipment event. Use the reported equipment event or audit event ID to investigate.
   Under `Training record evidence`, each attached file must match the filename and checksum
   in the original training or correction event. The event must identify the same record,
   trainee, staff member who entered it and, for a correction, the record it corrected.
   If the file or the entire training record is missing, a surviving event that recorded an
   attachment still triggers a failure. Use the reported record or event ID to investigate.
   Training recorded without an attachment passes this check.
   Under `Nonconformance event evidence`, a note attachment needs one matching audit entry
   for the same note, nonconformance, staff member and file checksum. A surviving entry
   can identify a missing note or a note whose attachment fields are all empty. Use the
   reported timeline or audit event ID to investigate. For a file attached when staff open,
   advance, return or reopen a nonconformance, new audit entries record the timeline ID and
   file checksum alongside the status. The check uses that entry to identify a missing or
   replaced attachment, including a file lost with its timeline entry. Earlier opening and
   status entries lack these file references. Compare the restored inventory with the one
   saved at backup to detect a missing file when no audit reference survives.
   An optional evidence attachment with only part of its file or metadata present also fails.
   To save just the counts as JSON, run `python manage.py verify_stored_files --format json > stored-file-counts.json`.
   Each category and the total give the number checked and the number of records with failures.
   Keep the counts with the restore record and check the exit status. A nonzero exit signals a failure.
   Use the reported record IDs to investigate on the restored copy. PostgreSQL reads every
   stored file for this check, so allow time proportional to the volume of files.
   To compare the full set of files, save a source inventory when you take the backup.
   The [shared snapshot procedure](#take-a-backup-with-a-matching-file-inventory) produces
   `source-files.json` while the application is accepting writes. If writes are paused
   throughout the backup and source checks, run this on the source instead:

   ```sh
   python manage.py verify_stored_files --format manifest > source-files.json
   ```

   On the restored copy, before accepting writes or applying migrations, use the same
   application version. Connect it to the restored database and supply the inventory saved
   with that backup:

   ```sh
   python manage.py verify_stored_files --compare-manifest source-files.json
   ```

   A match prints the number of files checked and exits zero. A missing or malformed
   inventory, different category set, changed count or different digest exits nonzero.
   For a count difference, the message gives both counts. For a digest difference at the
   same count, investigate missing or replaced records in the named category. If the
   saved inventory includes categories the application does not recognize, check that
   the two application versions match. If stored
   file verification itself fails, use the affected record IDs printed on standard error.
   Compare backups taken before custody sheet storage with their source release. After
   migrating those backups, a fresh inventory includes the new `Custody sheet PDFs`
   category, initially with zero files, and the history trigger inventory includes the
   new custody sheet trigger. Likewise, backups made before migration
   `commercial.0016_dispatch_photo` use their source release for comparison. After migration,
   new inventories include the handover photo category and its immutable-row trigger.
   Backups made before migration `receipt.0016_receipt_photo` likewise use their source
   release for comparison. After migration, new inventories include the `Receipt photos`
   category and its immutable-row trigger, `receipt_photo_immutable`. Backups made before
   migration `commercial.0019_collection_photo` likewise use their source release. After
   migration, new inventories include the `Collection photos` category and its immutable-row
   trigger, `collection_photo_immutable`. Backups before `commercial.0020_field_custody_file`
   also need their source release for comparison. After migration, expect an empty
   `Field custody PDFs` category and the `field_custody_file_immutable` trigger before new
   downloads. Keep the table during rollback. Older code cannot serve these saved records.
   Reversal refuses after the first download.

   To save the comparison for a recovery script, run:

   ```sh
   python manage.py verify_stored_files --compare-manifest source-files.json --format json > comparison.json
   ```

   Check the exit status and keep standard error for record IDs or a preflight error.
   A completed scan writes one version 1 JSON object. `checked` counts records scanned
   and `failures` counts records that failed integrity checks.

   | `status` | Exit | `differences` |
   | --- | --- | --- |
   | `match` | Zero | Empty list. Every category matched. |
   | `different` | Nonzero | List of differences found after all files passed verification. |
   | `verification_failed` | Nonzero | `null`. At least one record failed verification, so no inventory comparison was possible. |

   Each difference has a `reason`. For `category_count`, the report gives the `category`,
   `saved_count` and `restored_count`. For `category_digest`, it gives the `category` and
   the common `count`. A category missing from the saved inventory has reason
   `missing_from_saved` and its `category` name. `unknown_saved_categories` gives the
   `count` of unrecognized categories without printing names from the input file.
   An unreadable or invalid inventory, a migration mismatch, or an interrupted scan
   exits with an error before writing a JSON report.

   On an older application version that only supports inventory generation, generate
   `restored-files.json` with `--format manifest` and compare it to `source-files.json`
   with `diff -u` after verifying that generation succeeded.
   The inventory contains a count and a SHA-256 digest per category, including empty
   categories. The digest covers the file records' identities, byte lengths and content
   checksums. A difference identifies the affected category even if the file count is
   unchanged. The inventory omits filenames and document contents. Use the other restore
   checks for custody, audit history and metadata outside this inventory.
5. Start the app against the restored database, check `/ready/`, sign in as an administrator
   and download one issued report.
6. On a scratch copy only, an `UPDATE core_auditevent SET reason = reason` must fail with
   "Historical records cannot be updated or deleted".

Record the result (date, backup file, checks passed) in your own change log. A backup that
has not passed these checks is untested.

## Recover production

Pick the situation first; they are different procedures.

**Bad release, database healthy.** Redeploy the previous code if it is compatible with the
current schema. Project policy is backward-compatible migrations, so the previous release usually runs
against a newer schema, but check the migrations added since it (a dropped or renamed column
breaks it). Do not restore the
database: that would discard records entered since the backup.

Migration `analytical.0015` adds storage for new confirmed file imports. When rolling back
application code, keep the migrated schema and its files. Migration reversal is refused
once a source file exists. Older application versions can read the existing results but
cannot download source files or retain new uploads.

One case to check: holding-time rules that name an analyte (migration `analytical.0009`). A
release from before that change reads every active rule as method-wide, so it holds each
analyte of the method to the shortest of those limits (stricter, never a silent pass), and its
rule form, import and seed can refuse or pick the wrong row. Create analyte rules only once no
instance of an older release is running, and deactivate them before running an older release
against the database. The migration's reverse refuses while any rule names an analyte.

Client account-hold notices add defaulted columns in `receipt.0013`; existing clients start
without a hold. Keep the additive schema on a code rollback. Older code does not show these
notices, so staff must check account instructions separately until compatible code returns.
No normal deployment or migration changes an existing client's hold or resets demo data.

Equipment history and checks add `laboratory.0002`, `analytical.0016`, `laboratory.0003` and
`analytical.0017`: protected calibration and maintenance events, the equipment use-check setting and
its evidence, calibration acceptances and failure reviews. Stop the application before reversing a
migration; on a running system the reversal may stop with a lock timeout or a deadlock error, or a
request in flight may fail, and no recorded data is lost. The reversal of `analytical.0017` runs first
and refuses, before anything is dropped, while any use-check evidence, any acceptance (those counted as accepted at the upgrade included), any
failure review exists, or once the setting was turned on or changed. Roll back application code and
keep the schema: the earlier release ignores the new tables, and PostgreSQL keeps protecting the
history. Calibrations recorded before acceptance existed were given a legacy acceptance and an audit
entry by `laboratory.0003`; PostgreSQL refuses any new legacy acceptance, and these rows also stop a
reversal, so the history is never dated again.

Draft invoices add two tables in `commercial.0005`. Reversing refuses once a draft exists;
keep them during a code rollback. Older code can continue running but cannot show or edit
these drafts. Return to compatible code to
use the retained billing snapshots and audit history. Include the tables in normal database
backups; a deploy neither creates invoices nor resets the demonstration.

Quote-based pricing adds nullable provenance fields in `commercial.0006` and permits a quote
instead of a price list. Keep these fields on code rollback; reversal refuses once quote
provenance exists. Earlier code can still create list-priced drafts but cannot correctly present
or edit quote-priced drafts. Use compatible code for those records. Existing invoices and issued
quotes are not rewritten, and deployment does not seed or reset data.

Quote fee and discount lines add a defaulted kind in `commercial.0007` and allow their
sample/test references to be empty. Existing lines remain tests, and a database default supports
previous code inserting test lines during deployment. Reversal refuses once a fee or discount
line exists, including cancelled drafts. Keep the schema on code rollback and use compatible
code to view or edit drafts with these lines: earlier code cannot correctly present or edit them.
This migration does not change accepted quotes or existing draft amounts, and does not reset data.

Manual fees and discounts relax only the quote-source requirement for non-test lines in
`commercial.0008`; no rows or amounts are rewritten. Keep that constraint expansion on code
rollback. Previous code can still read and cancel these drafts, but cannot edit drafts containing manual
lines, add manual lines or label their manual origin. Use compatible code for these records. Reversal
refuses once a manual line exists, including on cancelled drafts; never invent a quote source
to force reversal. Normal backup/restore covers these lines and their audit history.

Draft due dates add a nullable column in `commercial.0009`. Existing drafts stay undated.
Keep the column on code rollback: previous code can create and edit drafts but neither shows
nor changes their dates. Reversal refuses while any draft, including a cancelled one, has a
date. Do not clear dates to force reversal; use compatible code to inspect or change them with
a reason. Normal backup/restore includes the dates and their audit history. Deployment does
not infer dates, seed invoices or reset data.

Manual tax lines expand `commercial.0010`'s invoice line constraint; existing drafts and amounts
are unchanged. Keep the schema on code rollback. Previous code can read, add a fee or discount
to, and cancel a draft with tax lines while preserving its total, but cannot label Tax or edit
those lines; use compatible code for presentation and editing. Reversal refuses while any tax
line exists, including zero amounts and cancelled drafts. Never delete or relabel retained
assessments to force reversal. Normal backup/restore includes tax lines and audit history.
Deployment does not seed invoices or reset data.

Invoice issuance in `commercial.0011` adds immutable snapshots, numbered PDF bytes and
their digests. The database allows one active draft or issued invoice per order. Existing
drafts and cancellations retain their identifiers and amounts. Reversing the migration
refuses once an issued document exists, including a subsequently voided invoice. Keep the
schema on code rollback. Wait until every web instance runs the new code before issuing
the first invoice. Older instances offer to create a draft on an already-issued order, which
the database rejects. Use compatible code for billing on those orders. Include issued PDFs,
void history and the immutability trigger in restore checks.

BOD bottle worksheets add the nullable `bottle_data` column in `analytical.0012`. Keep that column during a code rollback: reversing the migration refuses once any bottle snapshot exists. Older code cannot show or reproduce those bottle observations and cannot accept entries for a BOD calculation rule; deactivate that rule before using older code for new entries, and return to a compatible release to inspect retained worksheets. A normal deploy does not reseed; the synthetic BOD example appears at the demonstration’s next scheduled reset.

Custody records started from kits add two tables in `commercial.0018`: which kit each record
came from and which kit bottles each planned sample holds. Keep them during a code rollback.
Stop the application before reversing a migration; on a running system the reversal may stop
with a lock timeout or a deadlock error, or a request in flight may fail, and no recorded data
is lost. Reversing `commercial.0018` refuses while either table holds a row, and drops nothing.
Older code can run with the additive schema but cannot read the link: a started draft would
print generated `PLN-` codes instead of its kit's codes, and its kit would read as unused. Do not
print labels or hand over bottles from such drafts on older code. To release a kit, delete the
draft started from it (before it is submitted); once a record is submitted the kit stays linked.

Field label sheets add `commercial.0021_field_label_sheets`. Keep both tables and their
history triggers during a code rollback. Reversal refuses once a sheet exists. Older code
cannot recognize assigned field labels and may generate different numbers for those bottles.
Pause edits to affected shipments (including returned samples), label printing, field
submissions, handovers and receipt until compatible code is back in service. An older
worker could replace a returned sample’s container groups without preserving the label
assignments. Preserve unsent collections on each device.

Run calibration evidence adds `analytical.0013`: an immutable calibration table and nullable
result-provenance fields. Keep these objects during a code rollback; reversing refuses once a
calibration record exists. Older code can run with this additive schema but cannot display the
new evidence or enforce its selected-check and contributor gates. Do not review or release
calibration-linked work on older code. Restore a compatible release to inspect and use it.
Normal deployment does not reseed the demonstration.

QC limit versions add `analytical.0019`: a table of the limits adopted from control charts, with
the triggers described above. It changes no existing row, so QC evaluations, release holds and
recorded dispositions are the same after the upgrade. Keep the table during a code rollback;
reversing the migration refuses once a version has been adopted. Older code can run with this
additive schema but does not read the table: it would judge every QC measurement against the
limit as first configured (version 1), which can change evaluations and release holds for QC
analyzed under an adopted version. Do not review, approve or release on older code after limits
have been adopted from a chart. Restore a compatible release instead.

Keep the additive `commercial.0014_field_collection_delivery` table during code rollback. It
links each retry identifier from a registered field browser to its original audit event.
Reversing the migration refuses once it contains a delivery. Older code can record new
collections but cannot confirm a resend of a saved form. Resume retries on a compatible release.

Before rolling back to a version that accepts field collections only in laboratory time,
pause field entry and confirm outstanding saves while the site-zone version is available.
An older server can read a time from an open form as laboratory time even if the sampler
selected another zone. For new entries after rollback, reopen the form and use laboratory
time. If a save is still awaiting confirmation, keep its form open and retry only after a
version that understands the selected zone has been restored.

When moving between releases with and without field device position support, send
collections with positions only when all serving instances understand the reading. An
older instance can acknowledge a collection while omitting its coordinates. Keep
unsent entries in their original browser profile until a compatible release is serving.
For shipments with position readings, use compatible code to submit the declaration
and generate each version’s first paper custody PDF. Those steps freeze the data and
file that future downloads will use. A previously stored PDF keeps its original bytes.

Keep the `commercial.0015_custody_sheet_file` table during code rollback. The migration
refuses reversal once it contains a stored custody sheet. Earlier releases generate custody
sheets from the frozen submission on each download. To retrieve the saved PDF, use a
release that reads the stored bytes.

Keep the thermometer columns from `laboratory.0004` and `receipt.0017` on code
rollback. Reversal refuses to discard a calibration correction or a receipt’s register
thermometer. Earlier code screens the reading as read. For example, against an upper
limit of 8 °C it would treat a reading of 7.8 °C corrected to 8.2 °C as within range.
The recorded decision may then appear out of date. Do not use that code to change
a reading with a correction. The database refuses a new reading without its matching
corrected value and the request can fail with a server error. Return to a compatible
release before correcting observations or reviewing preservation.

If rolling back to a release without local field collection, ask samplers to send their
saved entries first when possible. Outstanding entries live in the sampler’s browser
profile. Keep that profile and its site data until a compatible release can recover them.
An earlier release may also treat a saved collection as stale after another sample on
the same shipment was recorded, or refuse to confirm its original delivery. Keep the
saved entries and resume sending or checking them on a release that recognizes those receipts.

**Data loss or corruption.** Recover into a new database; never overwrite or discard the
current one.

1. Stop writes (suspend the web service) and keep the damaged database untouched.
2. Restore a backup or point-in-time recovery into a new database and verify it as above.
3. Records entered after the backup exist only in the damaged database. Export or
   reconcile them with the lab before choosing which database becomes production.
4. Point `DATABASE_URL` at the chosen database and deploy; pre-deploy runs
   `migrate --noinput`, a no-op if the schema is current.
5. Keep the other database until the lab signs off.

A migration that must be reverted needs a deliberately written reverse or a staged fix, not a
blind restore. Take a backup before each deploy that adds migrations.

**Stop the application before reversing any migration.** Reversing is supported only with the
application stopped: after a reversal the running newer code fails on the older schema whatever
the locks. On a running system the reversal may stop with a lock timeout or a deadlock error, or
a request in flight may fail; a reversal guard still never drops recorded data. To go back to an
earlier release, prefer rolling the application code back and keeping the additive schema.

Receipt migration `0014_order_report_package` adds an order preference with a database default
of false. Earlier report versions keep their original PDF and results. Keep the column during
a code rollback so order preferences survive. Older workers can still insert orders, but omit
QC summary requests when issuing or amending reports, even for an order already marked for a
summary. Use upgraded workers to issue or amend any report that needs the summary.

## Check the rehearsed upgrade

Open the GitHub Actions `checks` run for the revision you plan to deploy. Its application
job summary gives the starting and candidate commits. Compare the starting commit with
your installation. For a pull request, the candidate is the merge commit GitHub tested.
Sign in to GitHub. Under **Artifacts** on the run summary, download `upgrade-rehearsal-<attempt>` for the
successful application job attempt. Extract `upgrade-notes.md` to keep with your upgrade
records. The rehearsal restores a PostgreSQL backup into an empty database, then checks the restored
records, four PDF downloads and an owning client's electronic deliverable ZIP download
with the previous application. A staff reviewer also downloads an equipment event attachment,
a training record attachment and both files from a nonconformance (the opening and a later
note). The files must match the originals, and a signed-in client must be denied each download. CI repeats those checks on
the same copy after migration. The table counts the baseline rows verified at each stage.
A separate table lists the files the candidate checked on the migrated copy with
`verify_stored_files`. A zero identifies a file category absent from that rehearsal.
The verified records table includes method versions, analytes and test definitions. These
counts cover the baseline catalog, including a retired method still referenced by approved
work and a replacement version with a different reporting limit for the same analyte.
The published report confirms that PostgreSQL rejected updates and deletions on a baseline
audit event, custody event, issued report version and stored report PDF at both stages.
It also confirms that a result worksheet and one of the readings used in its calculation
each rejected an edit and a deletion. For an open result revision it checks that the original
observation text cannot be changed. For an approved revision it checks that the review note
cannot be changed. Deletion of either revision must also fail.
The rehearsal runs those checks only on its disposable restored copy.
The synthetic source database stays at its original schema throughout.
Orders, samples and containers have separate counts. The receipt check follows the original
client sample ID, its correction and the custody transfer to the sample’s current location.

Use the migration list and changes to locked package versions to plan the upgrade. Read the
new or revised changelog technical notes for setup and rollback instructions. Each note links
to its entry at the tested candidate commit. If the starting revision predates changelog
entries, the summary includes all candidate technical notes for reference. Check the migration
list to see which migrations this rehearsal applied. Follow the recovery link for rollback
considerations at that revision. The rehearsal
checks a populated synthetic installation. Run acceptance on your own installation after
applying the migrations.

## Acceptance run after installation and upgrade

`run_acceptance` runs scripted checks of the first journey and the controls it rests on (role
refusals, client isolation, independent review, release permission, holding time, QC gates,
a result calculated from its readings, a soil result taken back to the sample on a dry-weight
basis, a two-endpoint titration with retained burette readings and titrant strength, a BOD mean with retained bottle selections and entered seed-correction sources, report
immutability and amendments, audit events) on
synthetic records, and writes an evidence
package for the laboratory to keep. Run it after installing, after each upgrade once the
release's migrations have run, and after changing the database server or container image.

```sh
python manage.py run_acceptance --operator "Full Name" --output /path/to/new-directory
```

It never uses the laboratory's records. It creates a database named
`acceptance_<database name>` on the same server, migrates it from empty, runs the steps and
drops it; this takes well under a minute. The database role needs `CREATEDB`. Where it has not,
create an empty database for acceptance runs, owned by the application's role (the role must
own the database's current schema so the run can empty it), and pass its URL in
`ACCEPTANCE_DATABASE_URL` (or `--scratch-database-url`, which shows the password in the process
list). The run refuses a URL that reaches the working database, however it is written, and a
database that holds anything other than an earlier acceptance run, and empties it afterwards.
On the working database the run only reads the migration table and the server's identity and,
in the default mode, holds an advisory lock and creates and drops the scratch database; a
second run started meanwhile is refused.

Every connection that creates, marks, empties or drops checks first that it reached the
database it should and not the working one. If such a check fails, the run stops and cleans up
nothing; the message names what exists. Ctrl-C ends the run and removes the scratch database.
A killed process leaves `acceptance_<database name>` behind (marked by an
`acceptance_scratch_marker` table); the next run reports it and stops until you pass
`--drop-stale-scratch-database`. `--keep-scratch-database` leaves it for inspection; it then
holds the synthetic accounts' password hashes, so drop it when done.

The run uses the deployment's own settings. Run it with `DEBUG=false` and the production
settings; with `DEBUG=true` the report says the production protections were off. Requests carry
what the configured proxy settings expect: the `X-Forwarded-Proto` header of
`SECURE_PROXY_SSL_HEADER`, and the client-address header named by
`ALLAUTH_TRUSTED_CLIENT_IP_HEADER` or an `X-Forwarded-For` with `ALLAUTH_TRUSTED_PROXY_COUNT`
entries, each with `127.0.0.1`. The run signs in fewer than fifteen times, within the sign-in
rate limits. Inside the container, write to a mounted directory the image's user (uid 10001)
can write, or the package is lost when the container exits; on a hosted service, copy the
package off the instance before the shell closes.

The package, in a new or empty directory (default: `environmental-lims-acceptance-<UTC time>` in the
current directory, never inside the static or website directories). The run creates the
directory and tests that it can write there before anything else:

| File | Contents |
| --- | --- |
| `report.html`, `report.pdf` | Software version and commit (where the environment or a Git checkout supplies it), Python, Django and PostgreSQL versions, time zone and security settings, migrations, the operator as stated, start and finish times, every step with requirement, expected and observed result, and blank Performed by and Reviewed by lines |
| `evidence.json` | The same, with every observation and the full migration list |
| `artifacts/` | The issued and amended report PDFs the run produced |
| `manifest-sha256.txt` | SHA-256 of every other file; check with `sha256sum -c manifest-sha256.txt` |

| Exit status | Meaning |
| --- | --- |
| 0 | Every step passed and the package is complete |
| 1 | The package was written, but a step failed or did not run, `report.pdf` could not be rendered, or the scratch database could not be removed (the report says which) |
| 2 | Refused or stopped before any step ran; the message says whether anything was created |
| 3 | Unexpected failure. No package was written, or files without a manifest were left because the package could not be completed; the message says which |

Keep the package with the laboratory's other records of the installation; sign the printed
report as your procedure requires.

What it does not show: anything about the laboratory's own methods, limits, catalog, accounts
or records (it uses the synthetic `DEMO-` method set), backups and restore, mail delivery,
browser behaviour or performance. Requests are made in process, so TLS, the proxy and Gunicorn
are not exercised; check `/ready/` over the real address separately. A passing run is a record
that these checks passed on this installation at that time, not a validation of the software
or the laboratory; the laboratory decides what it means in its quality system.

## Sign-in limits behind a proxy

Failed sign-ins, password resets and sign-in code requests are limited per account and per
client address. The address is the connecting peer unless `ALLAUTH_TRUSTED_PROXY_COUNT` says how
many trusted proxies append to `X-Forwarded-For`. Behind a hosting platform's proxy the peer is
the proxy for every visitor, so with the default of `0` all visitors share one per-address limit:
repeated failed sign-ins by anyone can block sign-in for everyone until the window passes.

Set `ALLAUTH_TRUSTED_PROXY_COUNT` to the number of proxies you control or trust between the
visitor and the application. Verify it before relying on it: sign in from a known address and
confirm that address is the entry that many places from the end of the `X-Forwarded-For` header
your service receives. A count that is too high lets a visitor forge the address and escape the
limit; if the header has fewer entries than the count, the request fails. The Blueprint does not
set a value because the platform's proxy chain must be confirmed on the running service.

Some platforms instead put the visitor's address in a header of their own and replace whatever a
client sends in it. If yours documents such a header, set `ALLAUTH_TRUSTED_CLIENT_IP_HEADER` to
its name; it is then used instead of the proxy count. Use it only for a header the platform
guarantees: a header that a client can set lets anyone choose the address they are counted under.

Limit counters are kept in each worker process's memory. With several Gunicorn workers or
instances the effective limit is multiplied accordingly; configure a shared Django cache if you
need exact limits.

## Local field collections

Registered field browsers allow local saves of sample collections, transfers between
samplers, carrier dispatches and direct handovers to intake for `FIELD_OFFLINE_CAPTURE_DAYS` days after sign-in (default 7).
This period also limits reopening prepared transfer, carrier dispatch and direct handover forms
after the tab closes. Set it to 0 to disable new local saves. An existing
session from before the upgrade needs a fresh sign-in for this feature. Expiry preserves
saved entries. A revoked registration clears its saved entries when the browser learns
of the revocation. Protect field devices with disk encryption and a screen lock. Database
backups cover only the entries the laboratory has received. A saved collection, carrier dispatch or direct
handover to intake can hold one original photo on the device, up to 10 MiB. This includes
any embedded location or camera details. Allow for multipart uploads of that size plus
the other fields. Samplers send the entry and its photo together after reconnecting. A
refused or unconfirmed send can leave both on a lost device until it learns of revocation.
Before leaving coverage after an upgrade, reopen Field work online and prepare forms again
to get the photo controls. The first local photo save upgrades that collection store in place.
Close and reopen older tabs to use the updated app. This keeps earlier tabs from sending
only the text and deleting the photo. On a rollback, use the photo-capable app to send any
remaining entries. Never clear browser storage to resolve a version mismatch.

A browser prepared for a sampler transfer can hold names of other samplers for that client,
sample identifiers and labelled bottle choices. Each saved entry holds the two parties,
codes, device time and offset, condition and observed seals. There is no transfer photo.
Use the same browser and account after signing in again. Acknowledge delivery of both
entries and check the match on the shipment before retiring a device. Before rollback,
keep transfer-capable code available to send remaining entries and serve custody downloads.
Earlier versions omit these observations from the shipment history and may refuse the latest
custody copy if its event list no longer matches. Keep the saved copies and their event lists intact.

After deploying field labels, prepare the projects again to add the label fields to
the offline form. The first save with FLD codes upgrades the new-collection store
to version 3, preserving earlier entries and registrations. Close older tabs and
use this version or later to send the saved entries. An older tab cannot read the
upgraded store and must not send only the observations without their bottle codes.
Before reprinting any unused labels, check for sheets in the field and unsent entries.

`FIELD_CLOCK_CONFIRMATION_MINUTES` sets the device clock difference that requires a
collection time check at receipt. It accepts whole minutes from zero upward and defaults to 5.
Set it to 0 to require confirmation whenever the entire measured range is ahead of or behind
the laboratory server. A change applies to subsequent receipts. Each confirmation keeps the
limit in effect at the time.

## Lab Ops supply orders

Packing works without a connection. To offer **Check supply order**, set `LAB_OPS_URL`
to the HTTPS origin of the Lab Ops installation and `PUBLIC_BASE_URL` to this installation's
HTTPS origin. Use origins without a path, query or credentials. The Render hostname supplies
the latter by default. Keep `LAB_OPS_SUPPLY_TOKEN` in the deployment's secret store.

Use a dedicated [Lab Ops inbound connection](https://github.com/openbga/lab-ops/blob/aa6cd066f1eeaca2868533b42a16e47b024f8e11/docs/inbound-api.md#supply-orders-and-pickups)
with `orders` and `links`, only the intended clients and sites, and **supply-order categories
only** in both the ticket and order grants. This separation matters because the order response
has no ticket type. Opt in to `shipped-on` and `tracking` for those details. Set this LIMS's
HTTPS origin as the external system's base address. The client account codes must match
exactly. The LIMS sends the number and account code for lookup. For the link it sends the
ticket, kit number, reference type and scheme, and the staff kit URL. Access at that URL still
requires staff sign-in.

On multi-lab installations, new kit and pickup links include the originating laboratory
number in the `laboratory` query parameter. Staff assigned to that lab can confirm a
switch before opening the record. Retrying a pending link sends its original URL.
For older links without a lab number, select the correct lab before following the link.

First try a synthetic order. Check the order, confirm packing, and open the kit from Lab Ops.
If Lab Ops does not confirm the link, the kit still exists. Find it under **Bottle kits**
with **More filters** and **Order link** set to **Link pending**. Check the connection, original client and account
code, addresses and grants before using **Retry kit link**. Keep the same connection when
rotating its token so it recognizes a repeated request. A changed address or client code
prevents retry. Removing the token turns matching off. A typed order number still works.
After a restore to a test installation leave the connection off.

## Lab Ops pickups

**Shipment pickup** works with a typed reference by default. To enable ticket checks,
use the same two HTTPS origins as for [supply orders](#lab-ops-supply-orders) and set
`LAB_OPS_PICKUP_TOKEN` in the deployment's secret store. No supply token is required.
Use a **separate pickup-only connection** with `orders` and `links`. Limit both the ticket
and order grants to pickup categories, the intended clients and the intended sites.
An identical token in both settings disables both connections. The order response omits
ticket category, so the grants must keep the projections separate. Opt in to `ready-at`,
`container-count`, `courier` and `picked-up-at` as needed. Only staff see the courier.
Optionally set `LAB_OPS_PICKUP_FORM_PATH` to the actual portal form path on the same Lab Ops
origin, such as `/portal/requests/pickup/`. Use letters, digits, underscores, hyphens and
slashes, with one leading slash. The link appears on an empty final page of requests.

Test with a synthetic shipment and open pickup for the same account code. Check the site,
ready time and container count, confirm the match and follow the link as intake staff.
The request identifies the submission by its laboratory number, reference type and scheme
and sends its staff URL with the ticket number. Check the suggested courier at receipt.
Lab Ops times have no offset. They remain local times as entered.

Under **Client submissions**, filter **Pickup link** to **Link pending** and open
**Shipment pickup**. Check the original account code, origins, scopes and connection before
using **Retry custody link**. A retry uses the original content and idempotency key.
A return or cancellation leaves intake staff able to finish that pending link without
reopening the submission. Keep the same connection on token rotation. **Check pickup again** refreshes the stored
details even after the ticket closes. There is no background synchronization. Remove
the pickup token to stop calls and keep it unset on restored test copies.

## Client portal invitations

Administrators send invitations from the client record. Invitations use the configured
`EMAIL_BACKEND`, `PUBLIC_BASE_URL` and `DEFAULT_FROM_EMAIL` described below. Invitation emails
are sent independently of client notice switches. Use the console backend only with synthetic
data. In a live deployment, use a mail backend that delivers to the invitee without printing
the invitation link to the application log.

## Client email notices

The laboratory can email client users when samples arrive, a receipt problem needs a decision and
a report is issued or amended (Client notices in the Release menu; the admin role turns each kind
on, all are off at first). Delivery needs the deployment's own email setup:

- `EMAIL_BACKEND` set to a real backend (`django.core.mail.backends.smtp.EmailBackend` with the
  `EMAIL_*` values). With the dummy backend nothing is recorded and the settings page says email is
  not configured.
- `PUBLIC_BASE_URL`, the address clients open the portal at, for example
  `https://lims.yourlab.example`. Links in the messages use it. On Render it defaults to the
  service's external host name. Without either, nothing is recorded.
- `DEFAULT_FROM_EMAIL` as the sender.

A notice is written with the receipt, disposition change or report release that causes it. Just
after that commits, the same request tries to send the new notices under one total time budget,
`CLIENT_NOTICE_INLINE_SECONDS` (seconds, default 5). What holds, and no more: the budget limits when
a new message may start (none starts after it is spent, or when the slowest send so far would not
fit in what is left) and how long the request waits for database locks in total (row locks are not
waited for; before each database statement both its lock wait and the statement as a whole are
capped at the time left, so neither separate waits nor one statement waiting on several tables in
turn can add up beyond the budget). A mail-server operation already in progress may run to its own
timeout (the connection is given the time left, with a floor of one second). A notice that is
contended, or that the budget did not reach, stays Waiting to send for the command. Recording the
outcome of a message already attempted may take up to two more seconds, whatever the budget has
left; if it takes longer, the notice stays Sending and the command sends the message again after
ten minutes. A notice that could not be handed back stays Sending until the claim is 10 minutes old and is
then delivered by the command (so it can arrive twice). One mail connection serves the request's messages and is closed before any hand-back.
Everything after a first failure stays Waiting to send. Set it to 0 to turn prompt sending off, so that only the command and Send
again deliver. A failure never undoes the event; the notice stays Failed with the error.

On a multi-lab installation, the command requires the database owner login. It checks
each notice against the originating laboratory’s settings. Portal users’ choices apply
to the same type of notice across all laboratories.

There is no background worker. Schedule `python manage.py send_client_notices` (for example every
few minutes) to send what is pending or failed; it exits with an error when any notice fails again,
so a scheduler can alert. Project managers and admins can also send one failed notice again from
the Client notices page.

Delivery is at least once. A sender first claims a notice in a short transaction: it locks the
notice and its recipient, checks everything again (the kind is still on, the recipient is active,
still belongs to the client, has an address and has not opted out, and a receipt-decision notice's
hold is still the sample's current hold), copies the address it will use onto the notice and marks
it Sending. Mail goes out after that commit, outside any transaction, and a second short
transaction records Sent or Failed. The claim keeps the request, the command and Send again from
sending one notice twice. A notice counts as Sent only when the mail backend reports it accepted
the message. An account change that commits after the claim counts as after the send. If a sender
dies between the claim and the outcome, the notice stays Sending; once the claim is 10 minutes old
the command takes it again, so the recipient can receive that message twice. The same happens
while the first sender is still alive: if the mail server has already accepted a message but
recording that outcome does not finish within its two-second allowance (for example because the
database is very busy), the notice stays Sending, and the command sends the message again after
ten minutes.

Reversing migration `core.0007` is refused while any notice exists or any kind is switched on, since
it would delete queued mail, the delivery record and the laboratory's choices. As for every
migration (see "Stop the application before reversing any migration" under Recover production),
reverse it only with the application stopped. The check locks the laboratory settings table and
then the notice table (`ACCESS EXCLUSIVE`, waiting up to five seconds) and keeps those locks
through the schema change, so no notice and no switched-on kind is ever dropped; on a running
system it may stop with a lock timeout or a deadlock error, or a request in flight may fail. To go back to an
earlier release, roll the application code back and leave the migration applied: its table and
columns are additive and the earlier code ignores them. Notices are ordinary records in the database
backup; they are not part of the history-trigger inventory or the recovery record counts, because
their status changes.

## Browser security headers

Every response carries a Content Security Policy that allows scripts, styles, images, fonts and
connections from the deployment's own origin only (images also from `data:` URLs), with no inline
scripts or styles. The default Permissions-Policy disables camera, microphone, geolocation,
payment and USB access. Field pages that host a registered sampler’s collection form allow
same-origin geolocation so the sampler can request a reading on that device.
Planned samples, draft shipment preparation and Field work offline also allow same-origin
camera access for bottle lookup. Record carrier dispatch allows the camera when the accepted
shipment has eligible bottles. Staff receipt allows it when the accepted sample has planned
bottle codes. The user starts each scan. The browser reads the label on the device using
its native Code 128 reader or the decoder served with those pages. The bundled reader uses
in-memory images and requires the default policy’s `data:` allowance in `img-src`.
If a deployment adds approved sources of its own, set
`CONTENT_SECURITY_POLICY` to the complete replacement policy; it is sent as given, so keep
`frame-ancestors 'none'` and avoid `'unsafe-inline'` and `'unsafe-eval'`.

## Request size

The application refuses a request that declares a body larger than `MAX_REQUEST_BODY_BYTES`
(12 MiB by default; the largest upload a form accepts is 10 MiB) before reading it. This checks
the declared length only. Keep a body limit on the proxy or load balancer in front of the
application as well, because a request without a declared length is not covered here.

## HTTPS policy

With `DEBUG=false` the application redirects HTTP to HTTPS, marks its cookies secure and sends
`Strict-Transport-Security` for one hour. The short default limits the damage of a mistake.
Once every host that serves the deployment works over HTTPS only, raise
`SECURE_HSTS_SECONDS` (one year is `31536000`). Set `SECURE_HSTS_INCLUDE_SUBDOMAINS=true` only if
every subdomain of the host is served over HTTPS as well; browsers remember the policy for the
whole period and it cannot be withdrawn early.

## Logs

Each request writes one line to standard output (retained by the platform) from
`core/request_logging.py`: request ID, method, matched URL route pattern, status and duration.
The raw path is never logged because URL segments carry reset and confirmation tokens and record
identifiers; a request shows `route=accounts/confirm-email/<key>/`, or `<unmatched>` for paths
that match nothing. The ID is generated by the server, never taken from a client header, and is
returned in the `X-Request-ID` response header. Quote it to find related errors.

Sign-in activity writes `roots.signin` lines to the same stdout stream: `signin.success`,
`signin.failed` and `signout`, with the stored username. Unknown or ambiguous identifiers show
`user=<unknown>`; submitted login text, passwords and codes are never logged. Usernames are
URL-escaped so they cannot add log lines or fields. Password failures include attempts refused
by the sign-in rate limit; rejected email sign-in codes for known accounts and rejected MFA
sign-in codes also log a failure. Success is logged once, after all required authentication
stages complete. Explicit account and administration sign-outs are logged; anonymous sign-outs,
abandoned authentication stages and browser/session expiry do not emit a sign-out event.
These are operational logs, separate from laboratory audit history and database backups; a demo
database reset does not erase the platform's existing logs. Treat usernames as personal data and
set an appropriate retention period or stream to a controlled destination for longer history.

On Render, open the web service's **Logs** page and search for `roots.signin` (or an event such
as `signin.failed`). Every application log line also has `render_request_id`, the validated
`Rndr-Id` header, or `-` when absent or malformed. This field is for correlation only; it never
replaces the server-generated `request_id` or grants trust to the caller. Search that Render ID
to find the associated HTTP request log when the workspace has Pro or higher. Runtime log
retention follows the workspace's plan. Verify the header reaches the app
with a sign-in after deployment. Source: [Render logging](https://render.com/docs/logging),
checked 2026-11-12.

Django's own error and security records are rewritten to the same ID, status, route and exception
class. Tracebacks keep their frames but exception messages are withheld, because Django and
libraries can embed request details in them. Query strings, bodies, cookies, other headers and
local variables are not logged; usernames appear only in the sign-in activity lines described
above. Frame lines show source code text, never values.

Limit: Gunicorn's access log and the development server's own request line (both log the raw path)
are off, and Gunicorn's error log stays on for worker-level problems. Messages that application code logs itself are not rewritten, so
do not log submitted values. Credentials, `DATABASE_URL`, `SECRET_KEY` and SMTP passwords belong only
in environment settings or the provider's secret store.

## Published container image

The `Publish image` workflow (`.github/workflows/publish-image.yml`) builds the `Dockerfile` for
`linux/amd64` when a `v*` tag is pushed, or when a maintainer runs it by hand from the Actions
tab. Before pushing, it runs the image against a disposable PostgreSQL database: it migrates and
creates a synthetic lab and owner with `accounts.setup.setup_lab` (twice, to show a redeploy
changes nothing), then starts the image's own command on `$PORT` and expects `/ready/` to
return `{"status": "ready"}`. It then pushes `ghcr.io/openbga/environmental-lims:sha-<commit>`
and, for a tag, `:<tag>`. The labels `org.opencontainers.image.source` and
`org.opencontainers.image.revision` name the repository and the 40-character source commit.

Pin a deployment to the `ghcr.io/openbga/environmental-lims@sha256:…` digest and the source
commit in the run's job summary. Tags can be moved; a digest always names the same image.

One-time step for an organization owner: GitHub creates a new package as private, and the
workflow token cannot change that. After the first successful run, open the package from the
organization's **Packages** tab, choose **Package settings**, then **Change visibility** under
"Danger Zone", and select **Public**. A public package cannot be made private again. If public
packages are disabled under the organization's **Settings → Packages**, allow them first. A
platform that pulls without registry credentials, such as a Render image-backed service, needs
the package to be public. Source: [GitHub, configuring a package's access control and
visibility](https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility),
checked 2026-12-15.

## Public demonstration

A public demonstration lets anyone sign in with shared accounts, so it must return to a known
state by itself. This is for a deployment that holds only the seed's synthetic records. Do not
do any of it where a laboratory keeps its records.

`seed_demo --announce-accounts` publishes the shared accounts on the sign-in page and stops them
changing their own credentials (see the README). `DEMO_RESET_NOTE`, if set, ends that
announcement. The same option posts a second announcement, "Free hosting for small labs", on the
sign-in page and the staff dashboard but not in the client portal. It links BGASoft's free hosting
registration for this product (`HOSTING_REGISTRATION_URL` in `seed_demo`). The accounts
announcement is listed above it on the sign-in page. Each is posted once: a rerun leaves one an
administrator changed or withdrew as it is. Without `--announce-accounts`, which a laboratory's
deployment never uses, neither is posted. `reset_demo` then erases every record and runs the seed
again:

```sh
ALLOW_DEMO_RESET=true python manage.py reset_demo --full --announce-accounts
```

It asks for confirmation unless `--noinput` is given, and refuses to run unless all of these hold:

| Check | Why |
| --- | --- |
| `ALLOW_DEMO_RESET=true` in the job's environment | The deployment opts in; a laboratory's deployment never sets it |
| The database's laboratory is the seed's "Example Environmental Lab", or the database is empty | A database set up with `setup_lab` is never erased |
| No migration is pending and none is unknown to the release | A job from another release than the web service would seed the wrong schema |

The erase and the seed are one transaction. Requests that arrive meanwhile wait, usually well
under a minute, then see the fresh demonstration; everyone is signed out. If the seed fails, the
transaction rolls back and nothing changes. The erase empties every application table, including
accounts, sessions, custody and audit history and issued reports, and restarts identifiers such
as sample accession numbers. The database triggers that keep history rows from being updated or
deleted do not apply to this whole-table erase; that is deliberate and is the reason for the
checks above.

On Render the schedule is `render.demo.yaml`, a Blueprint separate from `render.yaml`. The deploy
button and a laboratory's Blueprint never create it. In the workspace that already runs the
demonstration from `render.yaml`:

1. Deploy the release to the web service first; its pre-deploy step migrates.
2. Create a new Blueprint from the same repository and branch with **Blueprint Path**
   `render.demo.yaml`. It adds one paid cron job, `smart-roots-lims-demo-reset`, and refers to the
   existing web service and database by name. Render asks once for `DEMO_PASSWORD`, which will be
   public, and `DEMO_ADMIN_PASSWORD`, which must differ and stay private.
3. Use **Trigger Run** on the job to reset straight away, or wait for the schedule (daily at
   08:00 UTC). Change the time in the file's `schedule` and `DEMO_RESET_NOTE` together.

Both files set auto-deploy off, the right default for a laboratory: deploy the job and the web
service together for every release, or the job refuses to run until they match.

The public demonstration instead shows the current `develop` branch. Its web service and reset job
both track `develop` with Render's **After CI Checks Pass** auto-deploy (`checksPass`), set on the
two services (2026-11-12) rather than in the files. Render waits for the secret scan on the integrated commit.
Keep branch and trigger equal on both services. Syncing the demonstration's Blueprint from `render.yaml` would turn the web service's
auto-deploy off again; its automatic sync is off. A deploy migrates but does not reseed: changed
seed data appears at the next reset.

The job is billed for the time it runs, with a monthly minimum;
check [Render pricing](https://render.com/pricing).

Sources, checked 2026-11-12: a Blueprint file may sit at a custom path and one repository may back
several independent Blueprints ([Render Blueprints](https://render.com/docs/infrastructure-as-code));
cron schedules use UTC, at most one run is active at a time and billing is by running time with a
monthly minimum ([cron jobs](https://render.com/docs/cronjobs)); a Blueprint may reference a
service that exists in the workspace but is not in the file
([Blueprint reference](https://render.com/docs/blueprint-spec)); `checksPass` deploys a commit
only after its CI checks pass ([deploys](https://render.com/docs/deploys)). `render blueprints validate
render.demo.yaml` (CLI 2.36.0) accepted the file against the demonstration's workspace on that
date, planning one new service; it creates nothing.
