"""Issue and print single-use labels before a sampler creates any sample."""

import importlib
import json
from io import StringIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import DatabaseError, connection, transaction
from django.urls import reverse

from commercial.field_labels import issue_sheet, unused_labels
from commercial.models import FieldLabelClaim, FieldLabelSheet, Submission
from core.models import AuditEvent
from receipt.models import Order, Sample

from .test_concurrency import race

pytestmark = pytest.mark.django_db


def issue(lab, **changes):
    return issue_sheet(
        **{
            "actor": lab["custodian"],
            "client": lab["a"]["client"],
            "quantity": 2,
            "request_id": uuid4(),
            **changes,
        }
    )


def test_issue_print_and_find_a_sheet_without_starting_custody(client, lab):
    client.force_login(lab["pm"])
    register = reverse("commercial:field-label-list")
    create = reverse("commercial:field-label-create")
    assert register in client.get(reverse("commercial:submission-list")).content.decode()
    empty = client.get(register)
    assert b"No field labels issued" in empty.content
    assert create in empty.content.decode()
    dialog = client.get(create, HTTP_X_VR_FORM="1")
    form = dialog.context["form"]
    token = str(form["request_id"].value())
    assert token in dialog.content.decode()
    data = {"client": lab["a"]["client"].pk, "request_id": token, "quantity": "3"}
    for quantity in ("0", "201"):
        invalid = client.post(create, {**data, "quantity": quantity})
        assert "quantity" in invalid.context["form"].errors
        assert token in invalid.content.decode()
        assert not FieldLabelSheet.objects.exists()
    response = client.post(create, data)
    sheet = FieldLabelSheet.objects.get()
    detail = reverse("commercial:field-label-detail", args=[sheet.pk])
    assert response.url == detail
    assert client.post(create, data).url == detail
    assert client.post(create, {**data, "quantity": 2}).context["form"].non_field_errors()
    assert FieldLabelSheet.objects.count() == 1
    event = AuditEvent.objects.get(action="field_label_sheet.issued")
    assert event.actor == sheet.issued_by == lab["pm"]
    assert event.object_id == str(sheet.pk)
    assert event.after["issued_at"] == sheet.issued_at.isoformat()
    assert event.after["client_id"] == sheet.client_id == data["client"]
    assert event.after["quantity"] == sheet.quantity == 3
    assert not (Submission.objects.exists() or Order.objects.exists() or Sample.objects.exists())

    codes = [sheet.bottle_code(i) for i in range(1, 4)]
    assert [label.code for label in unused_labels(sheet)] == codes
    for search in (sheet.number.lower(), codes[2], "Utilities", "pm"):
        page = client.get(register, {"q": search, "sort": "unused", "availability": "unused"})
        assert detail in page.content.decode()
    for params in ({"q": sheet.number + "-004"}, {"availability": "used"}, {"availability": "bad"}):
        assert detail not in client.get(register, params).content.decode()
    newer = issue(lab)
    default = client.get(register, {"sort": "bogus"})
    assert list(default.context["page_obj"]) == [newer, sheet]
    overview = client.get(detail).content.decode()
    assert all(code in overview for code in codes)
    pdf = reverse("commercial:field-label-pdf", args=[sheet.pk])
    assert pdf in overview
    response = client.get(pdf)
    assert response.content.startswith(b"%PDF-")
    assert response["Content-Type"] == "application/pdf"
    assert "no-store" in response["Cache-Control"]


def test_intake_access_and_active_client_rechecked(client, lab):
    sheet = issue(lab, actor=lab["admin"])
    for actor in (lab["analyst"], lab["a"]["user"], lab["b"]["user"]):
        client.force_login(actor)
        for view in ("list", "detail", "create", "pdf"):
            args = [sheet.pk] if view in ("detail", "pdf") else []
            assert (
                client.get(reverse("commercial:field-label-" + view, args=args)).status_code == 403
            )
        assert client.post(reverse("commercial:field-label-create")).status_code == 403
        with pytest.raises(PermissionDenied):
            issue(lab, actor=actor)
    actor = lab["custodian"]
    type(actor).objects.filter(pk=actor.pk).update(is_active=False)
    with pytest.raises(PermissionDenied):
        issue(lab)
    account = lab["a"]["client"]
    type(account).objects.filter(pk=account.pk).update(is_active=False)
    with pytest.raises(ValidationError, match="active client"):
        issue(lab, actor=lab["pm"])
    assert FieldLabelSheet.objects.count() == 1


def test_assigned_numbers_stay_out_of_reprints_and_survive_rollback(client, lab):
    migration = importlib.import_module("commercial.migrations.0021_field_label_sheets")
    schema = SimpleNamespace(connection=connection)
    migration.preserve_sheets(apps, schema)
    sheet = issue(lab)
    client.force_login(lab["custodian"])
    event = AuditEvent.objects.create(
        actor=lab["a"]["user"],
        object_type="commercial.submission",
        object_id="32",
        action="submission.sample_collected",
        after={"client_sample_id": "C-1", "submission_number": "S-32"},
    )
    first = FieldLabelClaim.objects.create(sheet=sheet, sequence=1, collection=event, position=2)
    inventory = StringIO()
    call_command("verify_backup_records", stdout=inventory)
    records = json.loads(inventory.getvalue())["records"]
    assert records["field_label_sheets"] == {"count": 1, "max_id": str(sheet.pk)}
    assert records["field_label_claims"] == {"count": 1, "max_id": str(first.pk)}
    assert [label.code for label in unused_labels(sheet)] == [sheet.bottle_code(2)]
    detail = reverse("commercial:field-label-detail", args=[sheet.pk])
    pdf = reverse("commercial:field-label-pdf", args=[sheet.pk])
    assert "C-1" in client.get(detail).content.decode()
    assert client.get(pdf).status_code == 200
    FieldLabelClaim.objects.create(sheet=sheet, sequence=2, collection=event, position=1)
    full = client.get(detail).content.decode()
    assert "All labels assigned" in full and pdf not in full
    assert client.get(pdf).status_code == 400
    register = reverse("commercial:field-label-list")
    assert detail in client.get(register, {"availability": "used"}).content.decode()
    assert detail not in client.get(register, {"availability": "unused"}).content.decode()
    for obj, changes in [(first, {"sequence": 3}), (sheet, {"quantity": 3})]:
        rows = type(obj).objects.filter(pk=obj.pk)
        with pytest.raises(DatabaseError, match="Historical records"), transaction.atomic():
            rows.update(**changes)
    with pytest.raises(DatabaseError, match="Historical records"), transaction.atomic():
        first.delete()
    with pytest.raises(RuntimeError, match="Keep the field label schema"):
        migration.preserve_sheets(apps, schema)


@pytest.mark.django_db(transaction=True)
def test_double_issue_creates_one_sheet_and_one_audit_record(lab):
    token = uuid4()
    left, right = race(lambda: issue(lab, request_id=token), lambda: issue(lab, request_id=token))
    assert left == right == FieldLabelSheet.objects.get()
    assert AuditEvent.objects.filter(action="field_label_sheet.issued").count() == 1
