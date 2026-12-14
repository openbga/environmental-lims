"""The client's printable copy of what the laboratory recorded at receipt (#222)."""

import hashlib
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from pytest_django.asserts import assertContains, assertNotContains

from commercial import submissions
from commercial.models import CustodySheetFile
from core.audit import record_event
from receipt import corrections
from receipt import services as receipt
from receipt.models import Sample

from .conftest import CONTAINERS
from .test_submissions import add_sample, draft, receipt_data, submit

pytestmark = pytest.mark.django_db

DISCREPANCY = "Synthetic discrepancy: bottle 2 cracked along the shoulder"
DISPOSITION_NOTE = "Synthetic disposition note: analyse remaining bottle, flag results"
CORRECTION_REASON = "Synthetic correction reason: seal re-inspected under light"
HOLD_REASON = "Synthetic hold reason: awaiting client instruction"


def two_sample_shipment(lab):
    sub = draft(lab)
    add_sample(lab, sub, client_sample_id="OF001-0001")
    add_sample(lab, sub, client_sample_id="OF001-0002")
    submit(lab, sub)
    submissions.accept_submission(actor=lab["pm"], submission_id=sub.pk, snapshot_number=1)
    sub.refresh_from_db()
    return sub


def receive_first(lab, sub, **overrides):
    custodian = lab["custodian"]
    if custodian.username == "custodian":  # a name that appears nowhere else on the page
        custodian.username, custodian.email = "rcv_q7731", "rcv_q7731@example.invalid"
    custodian.first_name, custodian.last_name = "Quinn", "Custodiansson"
    custodian.save(update_fields=["username", "email", "first_name", "last_name"])
    expected = sub.samples.get(client_sample_id="OF001-0001")
    code = sub.snapshots.get().data["samples"][0]["containers"][0]["bottle_codes"][0]
    data = receipt_data(
        lab,
        containers=[
            {"description": "250 mL HDPE", "condition": "Intact", "preservation": "HNO3"},
            {
                "description": "250 mL HDPE",
                "condition": "Broken in transit",
                "preservation": "HNO3",
                "planned_bottle_code": code,
            },
        ],
        temperature_instrument="IR-THERMO-7731",
        discrepancy=DISCREPANCY,
        disposition="qualify",
        disposition_note=DISPOSITION_NOTE,
        relinquished_by="Courier R. Synthetic",
        current_location="Walk-in cooler 1",
    )
    data.update(overrides)
    sub.order.refresh_from_db()
    sample = submissions.receive_expected_sample(
        actor=custodian,
        submission_sample_id=expected.pk,
        expected_revision=sub.order.revision,
        **data,
    )
    return sample, code


def copy_url(sub):
    return reverse("client_commercial:submission-receipt-copy", args=[sub.pk])


def test_before_receipt_the_portal_offers_no_copy_and_the_copy_says_nothing_arrived(client, lab):
    sub = two_sample_shipment(lab)
    client.force_login(lab["a"]["user"])

    detail = client.get(reverse("client_commercial:submission-detail", args=[sub.pk]))
    assertNotContains(detail, copy_url(sub))

    response = client.get(copy_url(sub))
    assertContains(response, "Nothing received yet")
    assertNotContains(response, "data-vr-print")
    assertNotContains(response, 'id="expected-heading"')


def test_copy_shows_the_allowed_receipt_facts_and_nothing_written_by_staff(client, lab):
    sub = two_sample_shipment(lab)
    sample, code = receive_first(lab, sub)
    client.force_login(lab["a"]["user"])

    detail = client.get(reverse("client_commercial:submission-detail", args=[sub.pk]))
    assertContains(detail, f'href="{copy_url(sub)}"')

    response = client.get(copy_url(sub))
    assert response.status_code == 200
    html = response.content.decode()
    for shown in (
        "OF001-0001",
        sample.lab_id,
        f"{sample.lab_id}-01",
        f"{sample.lab_id}-02",
        "Broken in transit",
        code,
        "Qualify",
        "Intact",
        "pH &lt; 2 verified",
        "5.4",
        "data-vr-print",
    ):
        assert shown in html, shown
    assertContains(response, timezone.localtime(sample.received_at).strftime("%Y-%m-%d %H:%M"))
    # The second declared sample is listed separately as still expected.
    assertContains(response, 'id="expected-heading"')
    assertContains(response, "OF001-0002")
    assertContains(response, "1 of 2 samples received")
    list_url = reverse("client_commercial:submission-list")
    assertContains(response, f'href="{list_url}" aria-current="page"')  # Submissions is current
    for hidden in (
        DISCREPANCY,
        DISPOSITION_NOTE,
        "Quinn",
        "Custodiansson",
        lab["custodian"].username,
        lab["custodian"].email,
        "IR-THERMO-7731",
        "Courier R. Synthetic",
        "Walk-in cooler 1",
        "Lab-verified collector",
        "Checked collector and collection time",
    ):
        assert hidden not in html, hidden


def test_another_client_and_staff_are_refused_without_learning_about_either_sample(client, lab):
    sub = two_sample_shipment(lab)
    sample, _ = receive_first(lab, sub)

    client.force_login(lab["b"]["user"])
    response = client.get(copy_url(sub))
    assert response.status_code == 404
    for hidden in ("OF001-0001", "OF001-0002", sample.lab_id, sub.number, "Broken in transit"):
        assertNotContains(response, hidden, status_code=404)
    missing = client.get(reverse("client_commercial:submission-receipt-copy", args=[sub.pk + 999]))
    assert missing.status_code == 404
    assert response.templates[0].name == missing.templates[0].name  # the same "not found" page

    client.force_login(lab["custodian"])
    assert client.get(copy_url(sub)).status_code == 403


def test_receipt_and_corrections_leave_the_declaration_and_custody_sheet_unchanged(client, lab):
    sub = two_sample_shipment(lab)
    snapshot = sub.snapshots.get()
    declaration = snapshot.data
    sheet_url = reverse("client_commercial:submission-custody-sheet", args=[sub.pk, 1])
    client.force_login(lab["a"]["user"])
    before = client.get(sheet_url)
    assert before.status_code == 200
    before_bytes = b"".join(before.streaming_content) if before.streaming else before.content

    sample, _ = receive_first(lab, sub)
    corrections.correct_sample(
        actor=lab["custodian"],
        sample_id=sample.pk,
        expected_revision=sample.revision,
        section="observations",
        reason=CORRECTION_REASON,
        seal_condition="Broken",
    )
    assert client.get(copy_url(sub)).status_code == 200

    after = client.get(sheet_url)
    after_bytes = b"".join(after.streaming_content) if after.streaming else after.content
    assert hashlib.sha256(after_bytes).digest() == hashlib.sha256(before_bytes).digest()
    assert CustodySheetFile.objects.count() == 1
    snapshot.refresh_from_db()
    assert snapshot.data == declaration


def test_a_corrected_observation_shows_as_a_correction_beside_the_original(client, lab):
    sub = two_sample_shipment(lab)
    sample, _ = receive_first(lab, sub)
    sample = corrections.correct_sample(
        actor=lab["custodian"],
        sample_id=sample.pk,
        expected_revision=sample.revision,
        section="observations",
        reason=CORRECTION_REASON,
        seal_condition="Broken",
        cooler_temperature=Decimal("4.80"),
        cooler_temperature_original="4.80",
    )
    receipt.change_disposition(
        actor=lab["custodian"],
        sample_id=sample.pk,
        expected_revision=sample.revision,
        disposition="hold",
        reason=HOLD_REASON,
    )
    client.force_login(lab["a"]["user"])

    response = client.get(copy_url(sub))
    html = response.content.decode()
    assertContains(response, 'id="corrections-heading"')
    assertContains(response, f"OF001-0001 ({sample.lab_id}) corrected by the laboratory", count=2)
    assertContains(response, '<div class="vr-muted small">Corrected after receipt.', count=3)
    assertContains(response, '<del class="vr-prior">Intact</del>', count=2)
    assertContains(response, '<del class="vr-prior">5.4</del>', count=2)
    assertContains(response, '<del class="vr-prior">Qualify</del>', count=2)
    for shown in ("Broken", "4.80", "Hold"):
        assert shown in html
    for hidden in (CORRECTION_REASON, HOLD_REASON, DISPOSITION_NOTE, DISCREPANCY, "Quinn"):
        assert hidden not in html, hidden


def test_client_record_reads_only_allowed_fields_from_corrections(lab):
    sub = two_sample_shipment(lab)
    sample, _ = receive_first(lab, sub)
    Sample.objects.filter(pk=sample.pk).update(cooler_temperature_original="")
    sample.refresh_from_db()
    # A discrepancy-only correction changes nothing the client may see.
    corrections.correct_sample(
        actor=lab["custodian"],
        sample_id=sample.pk,
        expected_revision=sample.revision,
        section="observations",
        reason=CORRECTION_REASON,
        discrepancy="Synthetic later discrepancy wording",
    )
    sample.refresh_from_db()
    # Older records may have the decimal only; another event's foreign keys are ignored.
    record_event(
        actor=lab["custodian"],
        action="sample.observations_corrected",
        obj=sample,
        before={"remarks": "x", "discrepancy": "a"},
        after={"remarks": "y", "discrepancy": "b"},
        reason="ignored",
    )
    entry = corrections.client_receipt_record([sample])[sample.pk]
    assert entry["corrections"] == []
    facts = {fact["field"]: fact for fact in entry["facts"]}
    assert list(facts) == list(corrections.CLIENT_RECEIPT_FIELDS)
    assert facts["cooler_temperature"]["value"] == "5.400"
    assert facts["disposition"]["value"] == "Qualify"
    assert all(fact["at_receipt"] is None for fact in facts.values())


def test_copy_reads_in_a_fixed_number_of_queries(client, lab, django_assert_num_queries):
    sub = draft(lab)
    for index in range(6):
        add_sample(lab, sub, client_sample_id=f"OF001-{index:04d}")
    submit(lab, sub)
    submissions.accept_submission(actor=lab["pm"], submission_id=sub.pk, snapshot_number=1)
    sub.refresh_from_db()

    def receive(index):
        expected = sub.samples.get(client_sample_id=f"OF001-{index:04d}")
        sub.order.refresh_from_db()
        sample = submissions.receive_expected_sample(
            actor=lab["custodian"],
            submission_sample_id=expected.pk,
            expected_revision=sub.order.revision,
            **receipt_data(
                lab,
                client_sample_id=expected.client_sample_id,
                containers=[
                    {"description": c["description"], "condition": "Intact"} for c in CONTAINERS
                ],
            ),
        )
        corrections.correct_sample(
            actor=lab["custodian"],
            sample_id=sample.pk,
            expected_revision=sample.revision,
            section="observations",
            reason=CORRECTION_REASON,
            seal_condition="Broken",
        )

    receive(0)
    client.force_login(lab["a"]["user"])
    client.get(copy_url(sub))  # warm per-process caches before counting
    with CaptureQueriesContext(connection) as one:
        client.get(copy_url(sub))
    for index in range(1, 4):
        receive(index)
    with django_assert_num_queries(len(one)):
        response = client.get(copy_url(sub))
    assertContains(response, "4 of 6 samples received")


def test_copy_shows_nothing_of_the_laboratorys_receipt_photo(client, lab):
    """#227 merged after #222: the staff receipt photo stays off the client's copy."""
    from receipt.models import ReceiptPhoto
    from receipt.photos import size_text

    from .test_receipt_photo_intake import photo_file, picture

    sub = two_sample_shipment(lab)
    upload = photo_file(picture())
    upload.name = "damage-q7731.png"
    sample, _ = receive_first(lab, sub, receipt_photo=upload)
    photo = ReceiptPhoto.objects.get(sample=sample)
    download_url = reverse("receipt:sample-receipt-photo", args=[sample.pk])

    client.force_login(lab["a"]["user"])
    response = client.get(copy_url(sub))
    assert response.status_code == 200
    html = response.content.decode()
    assert sample.lab_id in html  # the photographed sample itself is on the copy
    for hidden in (
        download_url,
        "receipt-photo",
        "Receipt photo",
        "receipt photo",
        "Laboratory receipt photo attached",
        "Attached at receipt by",
        "None attached",
        "PNG",
        photo.sha256,
        photo.sha256[:12],
        "damage-q7731",
        size_text(photo.size),
    ):
        assert hidden not in html, hidden
    # Beyond the page help saying laboratory photos are not shown, and the portal-wide dialog
    # route for the client's own dispatch photo upload, no photo wording reaches the copy.
    help_sentence = "laboratory photos and the names or contact details of laboratory staff"
    dialog_route = "/photos/add/$"
    assert html.count(help_sentence) == 1
    rest = html.replace(help_sentence, "").replace(dialog_route, "")
    assert "photo" not in rest.lower()

    assert client.get(download_url).status_code == 403
