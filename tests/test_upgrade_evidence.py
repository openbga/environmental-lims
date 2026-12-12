import json
import runpy
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
from django.core.management import call_command
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from psycopg import sql

from analytical.models import (
    QCCorrectiveAction,
    QCMeasurement,
    QCSample,
    ResultKind,
    ResultRevision,
    ResultWorksheet,
    WorksheetReading,
)
from catalog.models import Analyte, Method, TestDefinition
from core.models import AuditEvent, LabLogo
from laboratory.models import (
    Equipment,
    EquipmentEvent,
    Nonconformance,
    NonconformanceEvent,
    TrainingRecord,
)
from receipt.models import Client as LabClient
from receipt.models import Container, CustodyEvent, Order, Sample
from receipt.subcontract_models import Subcontract, SubcontractResult
from reporting.models import EddExport, ReportFile, ReportVersion


@pytest.mark.django_db
def test_upgrade_evidence_preserves_issued_files_and_laboratory_history(monkeypatch, tmp_path):
    monkeypatch.setenv("DEMO_PASSWORD", "synthetic-upgrade-test-password")
    call_command("seed_demo", full=True, verbosity=0)
    evidence_path = tmp_path / "evidence.json"
    counts_path = tmp_path / "verified-counts.json"
    history_path = tmp_path / "history-checks.json"
    monkeypatch.setenv("UPGRADE_EVIDENCE_PATH", str(evidence_path))
    monkeypatch.setenv("UPGRADE_VERIFIED_COUNTS_PATH", str(counts_path))
    monkeypatch.setenv("UPGRADE_HISTORY_CHECKS_PATH", str(history_path))
    script = Path(__file__).resolve().parents[1] / "scripts/ci/upgrade_evidence.py"

    def run(mode):
        monkeypatch.setenv("UPGRADE_EVIDENCE_MODE", mode)
        return runpy.run_path(str(script))

    prepared = run("prepare")
    lead_tests = TestDefinition.objects.select_related("method").filter(
        method__code="DEMO-METALS-AQ", analyte__name="Lead", matrix="water"
    )
    original_test = lead_tests.get(method__version="demo-1", method__is_active=False)
    replacement_test = lead_tests.get(method__version="demo-upgrade-2", method__is_active=True)
    assert original_test.unit == replacement_test.unit
    assert replacement_test.reporting_limit == Decimal("0.12345678")
    assert original_test.reporting_limit != replacement_test.reporting_limit
    assert ResultRevision.objects.filter(
        status=ResultRevision.Status.APPROVED,
        result__requested_test__definition=original_test,
        definition=original_test,
        method_version=original_test.method.version,
        unit=original_test.unit,
        method_reporting_limit=original_test.reporting_limit,
    ).exists()
    action = QCCorrectiveAction.objects.get(
        qc_sample__label=prepared["QC_SAMPLE_LABEL"],
        disposition=QCCorrectiveAction.Disposition.REANALYZE,
    )
    failed = action.measurement
    correction = QCMeasurement.objects.get(supersedes=failed)
    assert not failed.is_current and correction.is_current
    assert action.qc_sample_id == failed.qc_sample_id == correction.qc_sample_id

    sample = Sample.objects.get(order__coc_reference=prepared["SUBCONTRACT_REFERENCE"])
    container = sample.containers.get()
    receipt, transfer = sample.custody_events.all()
    events = AuditEvent.objects.filter(object_type="receipt.sample", object_id=str(sample.pk))
    original_receipt = events.get(action="sample.received").after
    sample_correction = events.get(action="sample.identity_corrected")
    assert original_receipt["client_sample_id"] == sample_correction.before["client_sample_id"]
    assert original_receipt["client_sample_id"] != sample.client_sample_id
    assert sample_correction.after["client_sample_id"] == sample.client_sample_id
    assert original_receipt["containers"][0]["id"] == container.pk
    assert original_receipt["custody_event_id"] == str(receipt.pk)
    assert events.get(action="sample.transferred").after["custody_event_id"] == str(transfer.pk)
    assert transfer.from_location == receipt.to_location
    assert transfer.to_location == sample.current_location

    export = EddExport.objects.select_related("version__report__project").get()
    assert export.version.number == 1 < export.version.report.latest_version
    attachment_reference = prepared["LABORATORY_ATTACHMENT_REFERENCE"]
    calibration, training, opened = (
        model.objects.with_evidence().get(reference=attachment_reference)
        for model in (EquipmentEvent, TrainingRecord, NonconformanceEvent)
    )
    note = NonconformanceEvent.objects.with_evidence().get(
        reference=prepared["NONCONFORMANCE_NOTE_REFERENCE"]
    )
    assert calibration.equipment.asset_id == "SYN-UPGRADE-BAL-01"
    assert opened.nonconformance.equipment_id == calibration.equipment_id
    assert opened.kind == NonconformanceEvent.Kind.OPENED
    assert note.kind == NonconformanceEvent.Kind.NOTE
    assert opened.nonconformance_id == note.nonconformance_id
    assert (opened.actor.username, note.actor.username) == ("demo_analyst", "demo_custodian")
    note_audit = AuditEvent.objects.get(
        action="nonconformance.note_added",
        object_type="laboratory.nonconformance",
        object_id=str(note.nonconformance_id),
    )
    assert note_audit.actor_id == note.actor_id
    assert note_audit.after == {"event": note.pk, "evidence": note.evidence_sha256}
    assert note_audit.reason == note.note == prepared["NONCONFORMANCE_NOTE"]
    assert training.staff.username == "demo_analyst"
    assert training.reviewed_by.username == "demo_reviewer"

    edd_label = "electronic deliverable exports"
    with monkeypatch.context() as missing:
        missing.setattr(EddExport.objects, "all", EddExport.objects.none)
        with pytest.raises(SystemExit, match=f"Baseline has no {edd_label}"):
            run("capture")
    assert not evidence_path.exists()

    with monkeypatch.context() as missing:
        missing.setattr(LabLogo.objects, "with_image", LabLogo.objects.none)
        with pytest.raises(SystemExit, match="The stored logo must match the image recorded"):
            run("capture")
    assert not evidence_path.exists()

    with transaction.atomic():
        NonconformanceEvent.objects.filter(pk=note.pk).update(evidence_data=None)
        with pytest.raises(
            SystemExit, match="baseline needs synthetic attachments for nonconformance-note"
        ):
            run("capture")
        transaction.set_rollback(True)
    assert not evidence_path.exists()

    run("capture")
    assert not counts_path.exists()
    assert not history_path.exists()
    manifest = json.loads(evidence_path.read_text(encoding="utf-8"))
    for name, model in (
        ("method versions", Method),
        ("analytes", Analyte),
        ("test definitions", TestDefinition),
        ("orders", Order),
        ("samples", Sample),
        ("containers", Container),
        ("QC samples", QCSample),
        ("QC measurements", QCMeasurement),
        ("QC corrective actions", QCCorrectiveAction),
        ("subcontract dispatches", Subcontract),
        ("external source results", SubcontractResult),
        ("laboratory logos", LabLogo),
        (edd_label, EddExport),
    ):
        assert manifest[name]["rows"].keys() == {
            str(pk) for pk in model.objects.values_list("pk", flat=True)
        }
    edd_evidence = manifest[edd_label]
    assert {"version_id", "mapping", "manifest", "row_counts", "data", "sha256", "size"} <= set(
        edd_evidence["fields"]
    )
    assert str(export.version_id) in manifest["issued report versions"]["rows"]

    laboratory_urls = {}
    nc_label = "nonconformance event attachments"
    for kind, label, records, link in (
        ("equipment", "equipment event attachments", {"equipment": calibration}, "equipment_id"),
        ("training", "staff training attachments", {"training": training}, "staff_id"),
        (
            "nonconformance",
            nc_label,
            {"nonconformance": opened, "nonconformance-note": note},
            "nonconformance_id",
        ),
    ):
        assert manifest[label]["rows"].keys() == {str(record.pk) for record in records.values()}
        assert {
            link,
            "evidence_name",
            "evidence_content_type",
            "evidence_size",
            "evidence_sha256",
            "evidence_data",
        } <= set(manifest[label]["fields"])
        for upload_kind, record in records.items():
            url = reverse("laboratory:evidence", args=[kind, record.pk])
            original_bytes = f"Synthetic upgrade evidence for {upload_kind}.\r\n".encode()
            assert original_bytes == bytes(record.evidence_data)
            laboratory_urls[url] = original_bytes
    assert {"actor_id", "kind", "note", "reference", "occurred_at"} <= set(
        manifest[nc_label]["fields"]
    )
    assert str(note_audit.pk) in manifest["audit events"]["rows"]

    edd_url = reverse("portal:edd-download", args=[export.version.report_id, export.pk])
    get = Client.get
    edd_responses = []
    laboratory_responses = []

    def observe_download(client, path, **kwargs):
        response = get(client, path, **kwargs)
        user = response.wsgi_request.user
        if path == edd_url:
            edd_responses.append((user.client_id, response.status_code))
            if response.status_code == 200:
                assert response.content == bytes(export.data)
        if path in laboratory_urls:
            laboratory_responses.append((path, user.username, response.status_code))
            if response.status_code == 200:
                assert response.content == laboratory_urls[path]
        return response

    history_tables = {
        model._meta.db_table: manifest[label]["rows"]
        for model, label in (
            (AuditEvent, "audit events"),
            (CustodyEvent, "custody events"),
            (ReportVersion, "issued report versions"),
            (ReportFile, "issued report files"),
            (ResultWorksheet, "result worksheets"),
            (WorksheetReading, "worksheet readings"),
        )
    }
    baseline_revisions = ResultRevision.objects.order_by("pk")
    open_revision = baseline_revisions.filter(
        status__in=(ResultRevision.Status.DRAFT, ResultRevision.Status.SUBMITTED)
    ).first()
    approved_revision = baseline_revisions.filter(status=ResultRevision.Status.APPROVED).first()
    assert open_revision is not None and approved_revision is not None
    revision_table = ResultRevision._meta.db_table
    probes = []

    def observe_probe(execute, statement, params, many, context):
        if isinstance(statement, sql.Composed):
            words = statement.as_string().split()
            if words[0] in {"UPDATE", "DELETE"}:
                table = words[1 if words[0] == "UPDATE" else 2].strip('"')
                if table in history_tables or table == revision_table:
                    probes.append((table, words[0], str(params[0])))
        return execute(statement, params, many, context)

    # Candidate migrations may add rows. Verify and probe only the baseline IDs.
    with transaction.atomic(), monkeypatch.context() as download:
        download.setattr(Client, "get", observe_download)
        LabClient.objects.create(name="Additional synthetic upgrade client")
        Container.objects.create(
            sample=sample,
            label=f"{sample.lab_id}-02",
            description="Synthetic additional bottle",
            condition="Intact",
        )
        AuditEvent.objects.create(
            pk=UUID(int=0), actor=receipt.actor, action="synthetic.candidate_event"
        )
        WorksheetReading.objects.create(
            pk=0,
            worksheet=ResultWorksheet.objects.order_by("pk").first(),
            position=100,
            key="candidate-only",
            label="Synthetic candidate reading",
            unit="g",
            supplied_text="1.000",
            kind=ResultKind.DETECTED,
            value=Decimal("1.000"),
        )
        for pk, original_revision in ((-1, open_revision), (-2, approved_revision)):
            candidate = {
                field.attname: getattr(original_revision, field.attname)
                for field in ResultRevision._meta.concrete_fields
                if not field.primary_key
            }
            candidate.update(number=100 - pk, correction_reason="Synthetic candidate-only revision")
            ResultRevision.objects.create(pk=pk, **candidate)
        with connection.execute_wrapper(observe_probe):
            run("verify")
        transaction.set_rollback(True)
    assert len(probes) == 16
    targets = {}
    for table, baseline_ids in history_tables.items():
        update, delete = [(action, pk) for name, action, pk in probes if name == table]
        assert (update[0], delete[0]) == ("UPDATE", "DELETE")
        assert update[1] == delete[1] and update[1] in baseline_ids
        targets[table] = update[1]
    worksheet = ResultWorksheet.objects.get(pk=targets[ResultWorksheet._meta.db_table])
    reading = worksheet.readings.get(pk=targets[WorksheetReading._meta.db_table])
    assert [(action, pk) for table, action, pk in probes if table == revision_table] == [
        (action, str(record.pk))
        for record in (open_revision, approved_revision)
        for action in ("UPDATE", "DELETE")
    ]
    assert all(
        str(record.pk) in manifest["result revisions"]["rows"]
        for record in (open_revision, approved_revision)
    )
    assert json.loads(history_path.read_text(encoding="utf-8")) == [
        "Audit events",
        "Custody events",
        "Issued report versions",
        "Stored report PDFs",
        "Result worksheets",
        "Worksheet readings",
        "Open result revisions",
        "Approved result revisions",
    ]
    assert edd_responses == [
        (export.version.report.project.client_id, 200),
        (LabClient.objects.get(account_number="EXCSD").pk, 404),
    ]
    assert laboratory_responses == [
        *((url, "demo_reviewer", 200) for url in laboratory_urls),
        *((url, "demo_client", 403) for url in laboratory_urls),
    ]
    assert json.loads(counts_path.read_text(encoding="utf-8")) == {
        label: len(evidence["rows"]) for label, evidence in manifest.items()
    }

    original, corrected = SubcontractResult.objects.filter(
        subcontract__external_reference=prepared["SUBCONTRACT_REFERENCE"]
    ).order_by("number")
    assert (original.observed_text, corrected.observed_text) == ("4.200", "4.100")
    failed_counts_path = tmp_path / "failed-counts.json"
    failed_history_path = tmp_path / "failed-history-checks.json"
    monkeypatch.setenv("UPGRADE_VERIFIED_COUNTS_PATH", str(failed_counts_path))
    monkeypatch.setenv("UPGRADE_HISTORY_CHECKS_PATH", str(failed_history_path))

    # Force deferred constraints to run before changing trigger definitions in this test.
    # Each failed probe must leave the database usable and preserve the row.
    audit_rows = AuditEvent.objects.filter(pk=min(manifest["audit events"]["rows"]))
    original_reason = audit_rows.get().reason
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cursor.execute("ALTER TABLE core_auditevent DISABLE TRIGGER audit_immutable")
        cursor.execute(
            "CREATE TRIGGER rehearsal_key_update_only BEFORE UPDATE OF id ON core_auditevent "
            "FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation()"
        )
        with pytest.raises(SystemExit, match=r"Audit events .* \(UPDATE\).*row count 1"):
            run("verify")
        assert audit_rows.get().reason == original_reason
        cursor.execute(
            "CREATE TRIGGER rehearsal_update_only BEFORE UPDATE ON core_auditevent "
            "FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation()"
        )
        with pytest.raises(SystemExit, match=r"Audit events .* \(DELETE\).*row count 1"):
            run("verify")
        assert audit_rows.get().reason == original_reason
        with monkeypatch.context() as opt_out:
            opt_out.delenv("UPGRADE_HISTORY_CHECKS_PATH")
            opt_out.delenv("UPGRADE_VERIFIED_COUNTS_PATH")
            run("verify")
        transaction.set_rollback(True)

    # A foreign-key violation cannot substitute for the original history guard.
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cursor.execute(
            "ALTER TABLE reporting_reportversion DISABLE TRIGGER issued_record_immutable"
        )
        cursor.execute(
            "CREATE TRIGGER rehearsal_update_only BEFORE UPDATE ON reporting_reportversion "
            "FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation()"
        )
        with pytest.raises(SystemExit, match=r"Issued report versions .* \(DELETE\).*23503"):
            run("verify")
        version_pk = min(manifest["issued report versions"]["rows"])
        assert ReportVersion.objects.filter(pk=version_pk).exists()
        transaction.set_rollback(True)

    for record, label, guard, column, delete_failure in (
        (
            worksheet,
            "Result worksheets",
            "result_worksheet_immutable",
            "formula",
            "SQLSTATE 23503",
        ),
        (
            reading,
            "Worksheet readings",
            "worksheet_reading_immutable",
            "supplied_text",
            "row count 1",
        ),
    ):
        table = sql.Identifier(record._meta.db_table)
        field = sql.Identifier(column)
        original_value = getattr(record, column)
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute(
                sql.SQL("ALTER TABLE {} DISABLE TRIGGER {}").format(table, sql.Identifier(guard))
            )
            with pytest.raises(SystemExit, match=rf"{label} .* \(UPDATE\).*row count 1"):
                run("verify")
            record.refresh_from_db()
            assert getattr(record, column) == original_value

            # Only a changed formula or original observation reaches this update-only guard.
            cursor.execute(
                sql.SQL(
                    "CREATE TRIGGER rehearsal_update_only BEFORE UPDATE OF {field} ON {table} "
                    "FOR EACH ROW WHEN (OLD.{field} IS DISTINCT FROM NEW.{field}) "
                    "EXECUTE FUNCTION prevent_record_mutation()"
                ).format(table=table, field=field)
            )
            with pytest.raises(SystemExit, match=rf"{label} .* \(DELETE\).*{delete_failure}"):
                run("verify")
            record.refresh_from_db()
            assert getattr(record, column) == original_value
            transaction.set_rollback(True)

    check_history = prepared["verify_history_protections"]
    revision_checks = (
        (open_revision, "Open result revisions", "supplied_text"),
        (approved_revision, "Approved result revisions", "review_note"),
    )
    for record, label, column in revision_checks:
        table = sql.Identifier(revision_table)
        field = sql.Identifier(column)
        target = sql.Literal(record.pk)
        original_value = getattr(record, column)
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute(
                "ALTER TABLE analytical_resultrevision DISABLE TRIGGER result_revision_immutable"
            )
            cursor.execute(
                sql.SQL(
                    "CREATE TRIGGER rehearsal_other_revisions BEFORE UPDATE OR DELETE ON {} "
                    "FOR EACH ROW WHEN (OLD.id <> {}) EXECUTE FUNCTION protect_result_revision()"
                ).format(table, target)
            )
            with pytest.raises(SystemExit, match=rf"{label} .* \(UPDATE\).*row count 1"):
                run("verify")
            record.refresh_from_db()
            assert getattr(record, column) == original_value

            # This preserves only the update guard and fires only for a changed value.
            cursor.execute(
                sql.SQL(
                    "CREATE TRIGGER rehearsal_update_only BEFORE UPDATE OF {field} ON {table} "
                    "FOR EACH ROW WHEN (OLD.id = {target} AND OLD.{field} IS DISTINCT FROM "
                    "NEW.{field}) EXECUTE FUNCTION protect_result_revision()"
                ).format(table=table, target=target, field=field)
            )
            with pytest.raises(SystemExit, match=rf"{label} .* \(DELETE\).*row count 1"):
                check_history(manifest)
            record.refresh_from_db()
            assert getattr(record, column) == original_value
            transaction.set_rollback(True)

    # Both the SQLSTATE and the exact primary message must identify the observation guard.
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cursor.execute(
            "ALTER TABLE analytical_resultrevision DISABLE TRIGGER result_revision_immutable"
        )
        cursor.execute(
            "CREATE FUNCTION pg_temp.rehearsal_reject() RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN RAISE EXCEPTION USING ERRCODE = TG_ARGV[0], MESSAGE = TG_ARGV[1]; END; $$"
        )
        for sqlstate, message in (
            ("23514", "Synthetic unrelated check violation"),
            ("P0001", "Result observations cannot be changed"),
        ):
            cursor.execute(
                sql.SQL(
                    "CREATE TRIGGER rehearsal_wrong_rejection BEFORE UPDATE "
                    "ON analytical_resultrevision FOR EACH ROW "
                    "EXECUTE FUNCTION pg_temp.rehearsal_reject({}, {})"
                ).format(sql.Literal(sqlstate), sql.Literal(message))
            )
            with pytest.raises(
                SystemExit,
                match=rf"Open result revisions .* \(UPDATE\).*SQLSTATE {sqlstate}",
            ):
                check_history(manifest)
            cursor.execute("DROP TRIGGER rehearsal_wrong_rejection ON analytical_resultrevision")
        transaction.set_rollback(True)
    assert not failed_history_path.exists()
    assert not failed_counts_path.exists()

    # A migration can change catalog or receiving records without touching their history.
    other_sample = Sample.objects.exclude(pk=sample.pk).first()
    for name, records, changes in (
        (
            "test definitions",
            TestDefinition.objects.filter(pk=original_test.pk),
            {"reporting_limit": original_test.reporting_limit + Decimal("0.00000001")},
        ),
        ("orders", Order.objects.filter(pk=sample.order_id), {"instructions": "Changed"}),
        (
            "samples",
            Sample.objects.filter(pk=sample.pk),
            {"client_sample_id": original_receipt["client_sample_id"]},
        ),
        ("containers", Container.objects.filter(pk=container.pk), {"sample": other_sample}),
    ):
        with transaction.atomic():
            records.update(**changes)
            with pytest.raises(SystemExit, match=rf"{name}: 0 missing, 0 added, and 1 changed"):
                run("verify")
            transaction.set_rollback(True)
    assert not failed_counts_path.exists()
    assert not failed_history_path.exists()

    source_url = reverse("receipt:subcontract-source-download", args=[corrected.pk])
    note_url = reverse("laboratory:evidence", args=["nonconformance", note.pk])

    def corrupt_download_at(download_url):
        def corrupt_download(client, path, **kwargs):
            response = get(client, path, **kwargs)
            if path == download_url:
                response.content = b"different bytes"
            return response

        return corrupt_download

    for download_url, error in (
        (source_url, "Staff download differs from the stored external source"),
        (edd_url, "Client download differs from the stored EDD ZIP"),
        (note_url, "Staff download differs from the stored laboratory nonconformance attachment"),
    ):
        with monkeypatch.context() as download:
            download.setattr(Client, "get", corrupt_download_at(download_url))
            with pytest.raises(SystemExit, match=error):
                run("verify")

    def allow_client_note_download(client, path, **kwargs):
        response = get(client, path, **kwargs)
        if path == note_url and response.wsgi_request.user.username == "demo_client":
            response.status_code = 200
        return response

    with monkeypatch.context() as download:
        download.setattr(Client, "get", allow_client_note_download)
        with pytest.raises(SystemExit, match=r"client requested laboratory nonconformance .* 200"):
            run("verify")
    assert not failed_counts_path.exists()

    # Reject reattachment, substituted bytes and changed metadata in the candidate database.
    other_nc = (
        Nonconformance.objects.exclude(pk=opened.nonconformance_id)
        .exclude(title__startswith="Synthetic: corrective action")  # the performance history's
        .get()
    )
    for label, records, changes in (
        (
            "equipment event attachments",
            EquipmentEvent.objects.filter(pk=calibration.pk),
            {"equipment": Equipment.objects.exclude(pk=calibration.equipment_id).first()},
        ),
        (
            "staff training attachments",
            TrainingRecord.objects.filter(pk=training.pk),
            {"evidence_data": bytes(calibration.evidence_data)},
        ),
        (
            nc_label,
            NonconformanceEvent.objects.filter(pk=opened.pk),
            {"evidence_name": "changed.txt"},
        ),
        (
            nc_label,
            NonconformanceEvent.objects.filter(pk=note.pk),
            {"nonconformance": other_nc},
        ),
        (
            nc_label,
            NonconformanceEvent.objects.filter(pk=note.pk),
            {"evidence_data": bytes(opened.evidence_data)},
        ),
    ):
        with transaction.atomic():
            if records.model is EquipmentEvent:  # tamper below the history protection
                with connection.cursor() as cursor:
                    cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
                    cursor.execute(
                        "ALTER TABLE laboratory_equipmentevent "
                        "DISABLE TRIGGER equipment_event_immutable"
                    )
            records.update(**changes)
            with pytest.raises(SystemExit, match=rf"{label}: 0 missing, 0 added, and 1 changed"):
                run("verify")
            transaction.set_rollback(True)

    # A substituted ZIP must alter the evidence even when its recorded SHA-256 stays the same.
    substituted_zip = EddExport.objects.filter(pk=export.pk).extra(
        select={"data": "%s::bytea"}, select_params=[b"different bytes"]
    )
    assert (
        prepared["collect"](substituted_zip)["rows"][str(export.pk)]
        != edd_evidence["rows"][str(export.pk)]
    )

    # Hash the bytes as well as the stored digest. Substitute only the historical
    # source PDF in the baseline projection, without modifying the immutable row.
    historical_pdf = SubcontractResult.objects.filter(pk=original.pk).extra(
        select={"source_pdf": "%s::bytea"}, select_params=[bytes(corrected.source_pdf)]
    )
    alternate = prepared["collect"](historical_pdf)
    original_rows = manifest["external source results"]["rows"]
    baseline_digest = original_rows[str(original.pk)]
    assert alternate["rows"][str(original.pk)] != baseline_digest
    original_rows.update(alternate["rows"])
    evidence_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(
        SystemExit, match=r"external source results: 0 missing, 0 added, and 1 changed"
    ):
        run("verify")
    original_rows[str(original.pk)] = baseline_digest
    evidence_path.write_text(json.dumps(manifest), encoding="utf-8")

    # The same source records and PDFs still exist when an issued version points
    # to an extra external result. Its original evidence association must be exact.
    with transaction.atomic():
        original.report_versions.get().external_result_revisions.add(corrected)
        with pytest.raises(
            SystemExit, match=r"issued report versions: 0 missing, 0 added, and 1 changed"
        ):
            run("verify")
        transaction.set_rollback(True)

    # A change to the exact supplied text must fail even when the numeric reading is identical.
    QCMeasurement.objects.filter(pk=failed.pk).update(observed_text=f"{failed.observed_text}0")
    with pytest.raises(SystemExit, match=r"QC measurements: 0 missing, 0 added, and 1 changed"):
        run("verify")
    QCMeasurement.objects.filter(pk=failed.pk).update(observed_text=failed.observed_text)

    # Losing the correction still leaves QC records and the corrective action in the database.
    correction.delete()
    with pytest.raises(SystemExit, match=r"QC measurements: 1 missing, 0 added, and 0 changed"):
        run("verify")
    assert not failed_counts_path.exists()
    assert not failed_history_path.exists()
    with pytest.raises(SystemExit, match="The baseline needs a failed QC observation"):
        run("capture")
