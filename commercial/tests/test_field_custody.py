"""The delivery record grows by signed actions. Earlier files remain readable."""

import importlib
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.apps import apps
from django.db import DatabaseError, connection, transaction
from django.urls import reverse

from commercial import custody_pdf, field_custody, submissions
from commercial.models import FieldCustodyFile, Submission

from .test_concurrency import race
from .test_custody_pdf import page_text
from .test_direct_handover import handover, receive
from .test_field_dispatch import deliver, dispatch
from .test_field_new_collection_send import entry, register, send
from .test_sampler_transfers import decide, offer
from .test_sampler_transfers import pair as pair
from .test_submissions import accepted

pytestmark = pytest.mark.django_db


def url(snapshot, copy=None, *, staff=False):
    namespace = "commercial" if staff else "client_commercial"
    args = [snapshot.submission_id, snapshot.number]
    if copy:
        return reverse(f"{namespace}:field-custody-copy", args=[*args, copy.pk])
    return reverse(f"{namespace}:field-custody-record", args=args)


def test_latest_and_prior_copies_are_shared_only_with_intake_and_this_client(pair, client, lab):
    shipment, sender, receiver = pair
    snapshot = shipment.snapshots.get()
    paper = custody_pdf.custody_sheet_bytes(snapshot, persist=True)
    client.force_login(sender.owner)
    assert client.get(url(snapshot)).status_code == 404
    first = offer(pair)
    assert client.head(url(snapshot)).status_code == 200
    assert not FieldCustodyFile.objects.exists()
    initial = client.get(url(snapshot))
    assert initial.status_code == 200 and initial.content.startswith(b"%PDF-")
    assert initial["Cache-Control"] == "private, no-store"
    saved = FieldCustodyFile.objects.get()
    assert saved.event_ids == [str(first.pk)]
    assert saved.sha256 == sha256(initial.content).hexdigest()
    assert saved.action_count == 1
    assert client.get(url(snapshot)).content == initial.content

    confirm = decide(pair, first)
    client.force_login(receiver.owner)
    final = client.get(url(snapshot))
    assert final.content.startswith(b"%PDF-") and final.content != initial.content
    assert FieldCustodyFile.objects.get(action_count=2).event_ids == [
        str(first.pk),
        str(confirm.pk),
    ]
    assert client.get(url(snapshot, saved)).content == initial.content
    page = client.get(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    assert url(snapshot) in page.content.decode() and url(snapshot, saved) in page.content.decode()
    client.force_login(lab["custodian"])
    page = client.get(reverse("commercial:submission-detail", args=[shipment.pk]))
    assert url(snapshot, staff=True) in page.content.decode()
    assert url(snapshot, saved, staff=True) in page.content.decode()
    assert client.get(url(snapshot, staff=True)).content == final.content
    assert client.get(url(snapshot, saved, staff=True)).content == initial.content
    other = accepted(lab).snapshots.get()
    assert client.get(url(other, saved, staff=True)).status_code == 404
    assert custody_pdf.custody_sheet_bytes(snapshot, persist=True) == paper
    for user in (lab["b"]["user"], lab["analyst"]):
        client.force_login(user)
        for copy in (saved, None):
            assert client.get(url(snapshot, copy)).status_code == (
                403 if user == lab["analyst"] else 404
            )
            assert client.get(url(snapshot, copy, staff=True)).status_code == 403
    assert FieldCustodyFile.objects.count() == 2


def test_withdrawal_and_offline_carrier_dispatch_are_distinct(pair):
    shipment, sender, _ = pair
    snapshot = shipment.snapshots.get()
    relinquished = offer(pair)
    decide(pair, relinquished, withdraw=True)
    deliver(shipment, sender.owner, sender, uuid4())
    actions = list(field_custody._actions(snapshot))
    assert len(actions) == 3
    assert actions[0]["status"] == "Withdrawn"
    assert actions[1]["withdrawal"] == "Wrong sampler"
    assert actions[2]["offset_minutes"] == 345 and actions[2]["tracking"] == "000ab-12"
    assert field_custody.record_bytes(snapshot, persist=True).startswith(b"%PDF-")


def test_partial_dispatch_of_hand_labelled_bottles_identifies_each_container(client, lab):
    user = lab["a"]["user"]
    device, scope = register(client, user)
    data = entry(lab["a"]["project"], [lab["tests"]["lead"]])
    data.update(
        {
            "containers-TOTAL_FORMS": "2",
            "containers-1-quantity": "1",
            "containers-1-description": "Glass bottle",
            "containers-1-preservation": "Chilled",
        }
    )
    assert send(client, scope, data).status_code == 200
    shipment = Submission.objects.get()
    shipment = submissions.accept_submission(
        actor=lab["custodian"], submission_id=shipment.pk, snapshot_number=1
    )
    snapshot = shipment.snapshots.get()
    plastic, glass = snapshot.data["samples"][0]["containers"]
    dispatch(shipment, user, device, bottle_codes=glass["bottle_codes"])
    paper = " ".join(map(page_text, custody_pdf.render_document(snapshot).pages))
    assert "PLN-" not in paper
    actions = list(field_custody._actions(snapshot))
    document = custody_pdf.render_document(snapshot, actions=actions)
    rendered = " ".join(map(page_text, document.pages))
    assert "Assigned at submission" in rendered and "Planned bottle codes" not in rendered
    assert all(rendered.count(code) == 1 for code in plastic["bottle_codes"])
    assert rendered.count(glass["bottle_codes"][0]) == 2


def test_long_seal_lists_and_withdrawal_reasons_flow_onto_continuation_pages(pair):
    shipment, _, _ = pair
    snapshot = shipment.snapshots.get()
    lines = [f"{n:03d}" for n in range(110)]
    given = offer(pair, seal_numbers="\n".join(["FIRST-SEAL", *lines, "LAST-SEAL"]))
    decide(pair, given, withdraw=True, reason="\n".join(["FIRST-REASON", *lines, "LAST-REASON"]))
    document = custody_pdf.render_document(snapshot, actions=list(field_custody._actions(snapshot)))
    pages = list(map(page_text, document.pages))
    for kind in ("SEAL", "REASON"):
        start = next(i for i, text in enumerate(pages) if f"FIRST-{kind}" in text)
        assert any(f"LAST-{kind}" in text for text in pages[start + 1 :])


def test_direct_confirmation_includes_the_lab_labels_without_staff_notes(pair, lab):
    shipment, sender, _ = pair
    snapshot = shipment.snapshots.get()
    given = handover(shipment, sender.owner, sender)
    original = field_custody.record_bytes(snapshot, persist=True)
    receive(lab, shipment, given)
    signed = list(field_custody._actions(snapshot))
    assert len(signed) == 2
    assert signed[1]["handover_id"] == str(given.pk)
    assert {row[0] for row in signed[1]["containers"]} == set(given.after["bottle_codes"])
    assert {row[2] for row in signed[1]["containers"]} == {"Cap damaged", "Intact"}
    assert set(signed[1]) == {
        "id",
        "title",
        "recorded",
        "received_at",
        "sampler_name",
        "handover_id",
        "seal_condition",
        "containers",
    }
    assert field_custody.record_bytes(snapshot, persist=True) != original


def test_stored_copies_are_immutable_and_reversal_refuses_to_drop_them(pair):
    snapshot = pair[0].snapshots.get()
    module = importlib.import_module("commercial.migrations.0020_field_custody_file")
    schema = SimpleNamespace(connection=connection)
    module.preserve_records(apps, schema)
    offer(pair)
    field_custody.record_bytes(snapshot, persist=True)
    with pytest.raises(RuntimeError, match="Keep the field custody"):
        module.preserve_records(apps, schema)
    with pytest.raises(DatabaseError, match="Historical records"), transaction.atomic():
        FieldCustodyFile.objects.update(event_ids=[])
    with pytest.raises(DatabaseError, match="Historical records"), transaction.atomic():
        FieldCustodyFile.objects.all().delete()
    saved = FieldCustodyFile.objects.get()
    saved.content = b"Corrupt"
    with pytest.raises(custody_pdf.CustodySheetIntegrityError):
        field_custody._checked(saved)


@pytest.mark.django_db(transaction=True)
def test_competing_downloads_keep_one_copy(pair):
    offer(pair)
    snapshot = pair[0].snapshots.get()

    def download():
        return field_custody.record_bytes(snapshot, persist=True)

    left, right = race(download, download)
    assert left == right == bytes(FieldCustodyFile.objects.get().content)
