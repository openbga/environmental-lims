import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection
from django.utils import timezone

from analytical import services as analytical
from analytical.models import Result
from commercial.models import InvoiceDraft, IssuedInvoice, PriceList
from core.models import AuditEvent
from receipt.models import CustodyEvent
from receipt.services import receive_sample
from reporting.models import Report, ReportFile, ReportVersion

GROUPS = (
    "audit",
    "custody",
    "result_revisions",
    "report_versions",
    "report_files",
    "issued_invoices",
    "kits",
    "kit_lines",
    "kit_bottles",
    "equipment_events",
    "batch_equipment_checks",
    "calibration_acceptances",
    "failure_reviews",
    "failure_review_items",
    "failure_review_decisions",
    "failure_review_closures",
    "kit_custody_links",
    "kit_custody_bottles",
    "field_label_sheets",
    "field_label_claims",
    "storage_temperature_readings",
)
CORE_GROUPS = GROUPS[:6]
KIT_GROUPS = GROUPS[6:9]
EQUIPMENT_GROUPS = GROUPS[9:11]
ACCEPTANCE_GROUPS = GROUPS[11:16]
CUSTODY_GROUPS = GROUPS[16:18]
FIELD_LABEL_GROUPS = GROUPS[18:20]


@pytest.fixture
def people_for_summary(staff):
    """One accepted calibration and one closed review with a decision on one batch."""
    from laboratory.tests.test_calibration import closed_review_scenario

    return closed_review_scenario(
        staff("rec-analyst", "analyst"),
        staff("rec-reviewer", "reviewer"),
        staff("rec-admin", "admin"),
    )


def _capture(*args):
    stdout = StringIO()
    call_command("verify_backup_records", *args, stdout=stdout)
    return stdout.getvalue()


def _empty_summary():
    return {"version": 1, "records": {key: {"count": 0, "max_id": None} for key in GROUPS}}


def test_empty_summary_matches_saved_copy(db, tmp_path):
    captured = _capture()
    assert json.loads(captured) == _empty_summary()
    reference = tmp_path / "summary.json"
    reference.write_text(captured, encoding="utf-8")
    assert "All twenty-one recovery record groups match" in _capture("--compare", str(reference))


def test_records_match_the_six_recovery_tables(staff, receipt_data, django_assert_num_queries):
    custodian = staff("backup-custodian", "custodian")
    analyst = staff("backup-analyst", "analyst")
    sample = receive_sample(actor=custodian, **receipt_data)
    requested = sample.requested_tests.get()
    batch = analytical.create_batch(
        actor=analyst, method=requested.definition.method, matrix="water"
    )
    analytical.add_tests_to_batch(
        actor=analyst, batch_id=batch.pk, requested_test_ids=[requested.pk]
    )
    result = Result.objects.get(requested_test=requested)
    revision = analytical.enter_result(
        actor=analyst,
        result_id=result.pk,
        supplied_text="1.000",
        reporting_limit_applied="0.010",
        dilution_factor="1",
        analysis_started_at=timezone.now(),
    )
    # Cross a decimal digit boundary. Comparing the integer keys as strings would pick 9.
    for pk in (9, 10):
        report = Report.objects.create(project=sample.order.project, created_by=custodian)
        version = ReportVersion.objects.create(
            pk=pk,
            report=report,
            number=1,
            released_by=custodian,
            released_at=timezone.now(),
            pdf_size=1,
            pdf_sha256="a" * 64,
            content_sha256="b" * 64,
        )
    ReportFile.objects.create(version=version, snapshot={}, pdf=b"x")
    draft = InvoiceDraft.objects.create(
        order=sample.order,
        number="DRAFT-SYN",
        status=InvoiceDraft.Status.ISSUED,
        price_list=PriceList.objects.create(name="Synthetic schedule"),
        price_list_revision=1,
        total=0,
        created_by=custodian,
    )
    invoice = IssuedInvoice.objects.create(
        draft=draft,
        number="INV-SYN",
        issued_by=custodian,
        issued_at=timezone.now(),
        snapshot={},
        pdf=b"x",
        sha256="c" * 64,
    )

    from laboratory import equipment as equipment_service

    asset = equipment_service.save_equipment(
        actor=staff("backup-equipment-admin", "admin"),
        asset_id="SYN-BAK-1",
        name="Synthetic balance",
        location="Synthetic bench",
    )
    event = equipment_service.record_equipment_event(
        actor=analyst,
        equipment_id=asset.pk,
        kind="calibration",
        performed_on=timezone.localdate(),
        performed_by=analyst,
        outcome="acceptable",
    )
    with django_assert_num_queries(1):
        summary = json.loads(_capture())
    assert summary["records"]["equipment_events"] == {"count": 1, "max_id": str(event.pk)}
    assert summary["records"]["batch_equipment_checks"] == {"count": 0, "max_id": None}
    for key, model in [("audit", AuditEvent), ("custody", CustodyEvent)]:
        ids = [str(pk) for pk in model.objects.values_list("pk", flat=True)]
        assert summary["records"][key] == {"count": len(ids), "max_id": max(ids)}
    assert summary["records"]["result_revisions"] == {"count": 1, "max_id": str(revision.pk)}
    assert summary["records"]["report_versions"] == {"count": 2, "max_id": "10"}
    assert summary["records"]["report_files"] == {"count": 1, "max_id": None}
    assert summary["records"]["issued_invoices"] == {"count": 1, "max_id": str(invoice.pk)}


def test_the_equipment_groups_are_compared_when_the_saved_summary_has_them(staff, tmp_path):
    saved = json.loads(_capture())
    saved["records"]["batch_equipment_checks"] = {"count": 3, "max_id": "7"}
    target = tmp_path / "source-records.json"
    target.write_text(json.dumps(saved), encoding="utf-8")
    with pytest.raises(CommandError, match="differs for batch_equipment_checks"):
        _capture("--compare", str(target))


def test_compare_reports_count_and_same_count_id_differences(staff, tmp_path):
    actor = staff("summary-check", "admin")
    AuditEvent.objects.create(
        id="11111111-1111-4111-8111-111111111110", actor=actor, action="synthetic"
    )
    saved = json.loads(_capture())
    other_id = "11111111-1111-4111-8111-111111111111"
    saved["records"]["audit"]["max_id"] = other_id
    saved["records"]["report_files"]["count"] = 1
    target = tmp_path / "source-records.json"
    target.write_text(json.dumps(saved), encoding="utf-8")

    stdout = StringIO()
    with pytest.raises(CommandError) as error:
        call_command("verify_backup_records", "--compare", str(target), stdout=stdout)
    assert "audit" in str(error.value)
    assert "report_files" in str(error.value)
    assert stdout.getvalue() == ""


@pytest.mark.parametrize(
    "group,fields",
    [
        ("custody", {"count": 0, "max_id": "11111111-1111-4111-8111-111111111111"}),
        ("custody", {"count": 1, "max_id": "1"}),
        ("audit", {"count": True, "max_id": None}),
        ("report_files", {"count": 1, "max_id": "1"}),
        ("result_revisions", {"count": 1, "max_id": None}),
        ("report_versions", {"count": 1, "max_id": "1.3"}),
        ("issued_invoices", {"count": 1, "max_id": 1}),
        ("issued_invoices", {"count": -1, "max_id": "1"}),
        ("issued_invoices", {"count": 1, "max_id": "9223372036854775808"}),
        ("issued_invoices", {"count": 1, "max_id": "1", "extra": None}),
        ("equipment_events", {"count": 1, "max_id": "11111111-1111-4111-8111-111111111111"}),
        ("batch_equipment_checks", {"count": 1, "max_id": None}),
    ],
)
def test_invalid_saved_fields_fail_before_querying(group, fields, tmp_path):
    invalid = _empty_summary()
    invalid["records"][group] = fields
    target = tmp_path / "invalid.json"
    target.write_text(json.dumps(invalid), encoding="utf-8")
    with pytest.raises(CommandError, match=f"Invalid count or maximum identifier for {group}"):
        _capture("--compare", str(target))


@pytest.mark.parametrize(
    "payload",
    [
        b'{"version": 1, "version": 1, "records": {}}',
        b'{"version": 2, "records": {}}',
        b'{"version": true, "records": {}}',
        b'{"version": 1, "records": {}}',
        b'{"version": 1, "records": {"private-extra-category": []}}',
        b"\xff",
        b"x" * 65537,
    ],
)
def test_invalid_saved_document_fails_before_querying(payload, tmp_path):
    target = tmp_path / "invalid.json"
    target.write_bytes(payload)
    with pytest.raises(CommandError) as error:
        _capture("--compare", str(target))
    assert "private-extra-category" not in str(error.value)


def test_unreadable_saved_file_fails_before_querying(tmp_path):
    with pytest.raises(CommandError, match="Could not read the saved record summary"):
        _capture("--compare", str(tmp_path / "absent.json"))


def test_database_error_does_not_emit_a_partial_summary_or_connection_details(monkeypatch):
    def unavailable():
        raise OperationalError("private diagnostic")

    monkeypatch.setattr(connection, "cursor", unavailable)
    stdout = StringIO()
    with pytest.raises(CommandError, match="Could not read the recovery records") as error:
        call_command("verify_backup_records", stdout=stdout)
    assert "private diagnostic" not in str(error.value)
    assert stdout.getvalue() == ""


def _kit(staff):
    from decimal import Decimal

    from catalog.models import Analyte, BottleType, BottleTypeTest, Method, TestDefinition
    from receipt.kits import pack_kit, save_kit_template
    from receipt.models import Client, Project

    project = Project.objects.create(client=Client.objects.create(name="Synthetic"), name="P")
    test = TestDefinition.objects.create(
        method=Method.objects.create(code="SYN", version="1", title="t"),
        analyte=Analyte.objects.create(name="Synthetic analyte"),
        matrix="water",
        unit="mg/L",
    )
    bottle = BottleType.objects.create(
        code="B-1",
        name="b",
        container_type="c",
        preservative="None",
        nominal_volume=Decimal("1"),
        volume_unit="L",
    )
    BottleTypeTest.objects.create(bottle_type=bottle, test=test)
    manager = staff("kit-summary-pm", "project_manager")
    template, _ = save_kit_template(
        actor=manager,
        project=project,
        name="T",
        lines=[{"bottle_type": bottle, "quantity": 2, "tests": [test]}],
    )
    return pack_kit(actor=manager, template=template)


def test_packed_kits_lines_and_bottle_codes_are_counted(staff, tmp_path):
    from receipt.kit_models import KitBottle, KitLine

    kit = _kit(staff)
    summary = json.loads(_capture())["records"]
    last = KitBottle.objects.order_by("-pk").first()
    assert summary["kits"] == {"count": 1, "max_id": str(kit.pk)}
    assert summary["kit_lines"] == {"count": 1, "max_id": str(KitLine.objects.get().pk)}
    assert summary["kit_bottles"] == {"count": 2, "max_id": str(last.pk)}
    saved = tmp_path / "source-records.json"
    saved.write_text(_capture(), encoding="utf-8")
    assert "All twenty-one recovery record groups match" in _capture("--compare", str(saved))
    # A restore that lost bottle codes (the saved summary holds more than the restored database)
    # is a difference, named.
    saved_summary = json.loads(saved.read_text(encoding="utf-8"))
    saved_summary["records"]["kit_bottles"]["count"] += 1
    saved.write_text(json.dumps(saved_summary), encoding="utf-8")
    with pytest.raises(CommandError, match="differs for kit_bottles"):
        _capture("--compare", str(saved))


def test_a_summary_saved_before_kits_existed_reads_as_not_recorded(staff, tmp_path):
    _kit(staff)
    legacy = _empty_summary()
    legacy["records"] = {key: legacy["records"][key] for key in CORE_GROUPS}
    current = json.loads(_capture())["records"]
    for key in CORE_GROUPS:
        legacy["records"][key] = current[key]
    saved = tmp_path / "legacy.json"
    saved.write_text(json.dumps(legacy), encoding="utf-8")
    output = _capture("--compare", str(saved))
    assert "All six recovery record groups match" in output
    assert "Not recorded" in output and "kits, kit_lines, kit_bottles" in output
    # The six groups it does record are still compared.
    legacy["records"]["audit"]["count"] += 1
    saved.write_text(json.dumps(legacy), encoding="utf-8")
    with pytest.raises(CommandError, match="differs for audit"):
        _capture("--compare", str(saved))


def _saved(tmp_path, records):
    target = tmp_path / "summary.json"
    target.write_text(json.dumps({"version": 1, "records": records}), encoding="utf-8")
    return str(target)


def test_each_known_generation_of_the_summary_is_accepted(db, tmp_path):
    current = json.loads(_capture())["records"]
    generation_one = {key: current[key] for key in CORE_GROUPS}
    assert "All six recovery record groups match" in _capture(
        "--compare", _saved(tmp_path, generation_one)
    )
    generation_two = {key: current[key] for key in (*CORE_GROUPS, *KIT_GROUPS)}
    output = _capture("--compare", _saved(tmp_path, generation_two))
    assert "All nine recovery record groups match" in output
    assert "Not recorded" in output and "equipment_events, batch_equipment_checks" in output
    generation_three = {key: current[key] for key in GROUPS[:11]}
    output = _capture("--compare", _saved(tmp_path, generation_three))
    assert "All eleven recovery record groups match" in output
    assert "Not recorded" in output and "calibration_acceptances" in output
    generation_four = {key: current[key] for key in GROUPS[:16]}
    output = _capture("--compare", _saved(tmp_path, generation_four))
    assert "All sixteen recovery record groups match" in output
    assert "Not recorded" in output and "kit_custody_links, kit_custody_bottles" in output
    generation_five = {key: current[key] for key in GROUPS[:18]}
    output = _capture("--compare", _saved(tmp_path, generation_five))
    assert "All eighteen recovery record groups match" in output
    assert "Not recorded" in output and "field_label_sheets, field_label_claims" in output
    generation_six = {key: current[key] for key in GROUPS[:20]}
    output = _capture("--compare", _saved(tmp_path, generation_six))
    assert "All twenty recovery record groups match" in output
    assert "Not recorded" in output and "storage_temperature_readings" in output
    output = _capture("--compare", _saved(tmp_path, current))
    assert "All twenty-one recovery record groups match" in output
    assert "Not recorded" not in output


@pytest.mark.parametrize(
    "missing",
    [
        "kits",
        "kit_lines",
        "kit_bottles",
        "audit",
        "report_files",
        "equipment_events",
        "batch_equipment_checks",
        *ACCEPTANCE_GROUPS,
        *CUSTODY_GROUPS,
        *FIELD_LABEL_GROUPS,
    ],
)
def test_a_summary_missing_a_group_of_its_generation_is_refused(db, tmp_path, missing):
    records = json.loads(_capture())["records"]
    del records[missing]
    with pytest.raises(CommandError, match="every record group of one known generation"):
        _capture("--compare", _saved(tmp_path, records))


def test_a_generation_one_summary_with_only_some_later_groups_is_refused(db, tmp_path):
    current = json.loads(_capture())["records"]
    records = {key: current[key] for key in (*CORE_GROUPS, "kits")}
    with pytest.raises(CommandError, match="one known generation"):
        _capture("--compare", _saved(tmp_path, records))


@pytest.mark.parametrize("present", EQUIPMENT_GROUPS)
def test_a_generation_two_summary_with_only_one_equipment_group_is_refused(db, tmp_path, present):
    current = json.loads(_capture())["records"]
    records = {key: current[key] for key in (*CORE_GROUPS, *KIT_GROUPS, present)}
    with pytest.raises(CommandError, match="one known generation"):
        _capture("--compare", _saved(tmp_path, records))


@pytest.mark.parametrize("present", ACCEPTANCE_GROUPS)
def test_a_generation_three_summary_with_only_one_acceptance_group_is_refused(
    db, tmp_path, present
):
    current = json.loads(_capture())["records"]
    records = {key: current[key] for key in (*GROUPS[:11], present)}
    with pytest.raises(CommandError, match="one known generation"):
        _capture("--compare", _saved(tmp_path, records))


@pytest.mark.parametrize("present", CUSTODY_GROUPS)
def test_a_generation_four_summary_with_only_one_custody_group_is_refused(db, tmp_path, present):
    current = json.loads(_capture())["records"]
    records = {key: current[key] for key in (*GROUPS[:16], present)}
    with pytest.raises(CommandError, match="one known generation"):
        _capture("--compare", _saved(tmp_path, records))


def test_the_acceptance_and_review_groups_are_counted(people_for_summary):
    summary = json.loads(_capture())["records"]
    assert summary["calibration_acceptances"]["count"] == 1
    assert summary["failure_reviews"]["count"] == 1
    assert summary["failure_review_items"]["count"] == 1
    assert summary["failure_review_decisions"]["count"] == 1
    assert summary["failure_review_closures"]["count"] == 1
    for group in ACCEPTANCE_GROUPS:
        assert summary[group]["max_id"] is not None


def test_a_summary_with_an_unknown_group_is_refused(db, tmp_path):
    records = json.loads(_capture())["records"]
    records["private-extra-category"] = {"count": 0, "max_id": None}
    with pytest.raises(CommandError, match="one known generation") as error:
        _capture("--compare", _saved(tmp_path, records))
    assert "private-extra-category" not in str(error.value)


def test_a_new_generation_is_one_list_entry():
    from core.management.commands import verify_backup_records as command

    assert command._GENERATIONS[0] == tuple(CORE_GROUPS)
    assert command._GENERATIONS[1] == tuple(GROUPS[:9])
    assert command._GENERATIONS[2] == tuple(GROUPS[:11])
    assert command._GENERATIONS[3] == tuple(GROUPS[:16])
    assert command._GENERATIONS[4] == tuple(GROUPS[:18])
    assert command._GENERATIONS[5] == tuple(GROUPS[:20])
    assert command._GENERATIONS[6] == tuple(GROUPS)
    assert command._GROUPS == set(command._GENERATIONS[-1])
