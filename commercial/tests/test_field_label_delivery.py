"""A sheet is issued to one client. A physical label can identify exactly one bottle."""

from uuid import uuid4

import pytest
from django.db.models import Prefetch
from django.test import Client
from django.urls import reverse

from commercial import custody_pdf, field_custody, field_labels, labels, submissions
from commercial.models import (
    CollectionPhoto,
    FieldCollectionDelivery,
    FieldLabelClaim,
    Submission,
    SubmissionContainer,
)

from .conftest import make_user, sample_data
from .test_concurrency import race
from .test_custody_pdf import page_text
from .test_dispatch_photos import picture
from .test_field_dispatch import dispatch
from .test_field_labels import issue
from .test_field_new_collection_send import bottle_plan, entry, records, register, send
from .test_field_new_collection_send import sampler as sampler
from .test_offline_collection_photos import photo
from .test_submissions import current, submit

pytestmark = pytest.mark.django_db


def labelled(lab, *codes):
    return entry(
        lab["a"]["project"], [lab["tests"]["lead"]], use_field_labels="on", field_labels=list(codes)
    )


def test_ordered_codes_survive_photo_retry_declaration_and_intake(lab, sampler):
    client, _, scope = sampler
    first, second = issue(lab), issue(lab)
    codes = [second.bottle_code(2), first.bottle_code(1)]
    data = labelled(lab, codes[0].lower(), " " + codes[1] + " ")
    image = picture()
    response = send(client, scope, {**data, **photo(image)})
    assert response.status_code == 200, response.content
    assert response.json()["state"] == "recorded"
    shipment = Submission.objects.get()
    version = shipment.snapshots.get()
    [sample] = version.data["samples"]
    assert sample["field_labels"] and sample["containers"][0]["bottle_codes"] == codes
    assert labels.field_codes(shipment.pk) == {sample["id"]: codes}
    assert [label.code for label in field_labels.unused_labels(first)] == [first.bottle_code(2)]
    event = FieldCollectionDelivery.objects.get().event
    assert list(event.field_labels.order_by("position").values_list("sheet", "sequence")) == [
        (second.pk, 2),
        (first.pk, 1),
    ]
    assert bytes(CollectionPhoto.objects.get(collection=event).content) == image
    before = records()
    retry = send(client, scope, {**data, **photo(image)})
    assert retry.status_code == 200 and retry.json()["submission"] == shipment.number
    assert records() == before and FieldLabelClaim.objects.count() == 2
    for changes in ({"field_labels": codes[::-1]}, {"field_labels": [], "use_field_labels": ""}):
        attempt = send(client, scope, {**data, **changes, **photo(image)})
        assert attempt.status_code == 409
    without = {k: v for k, v in data.items() if k not in ("field_labels", "use_field_labels")}
    assert send(client, scope, {**without, **photo(image)}).status_code == 409
    assert CollectionPhoto.objects.count() == 1
    text = " ".join(map(page_text, custody_pdf.render_document(version).pages))
    assert "Field labels" in text and all(code in text for code in codes)
    submissions.accept_submission(
        actor=lab["custodian"], submission_id=shipment.pk, snapshot_number=1
    )
    staff = Client()
    staff.force_login(lab["custodian"])
    receipt = staff.get(reverse("commercial:submission-receive", args=[shipment.pk, sample["id"]]))
    plan = bottle_plan(receipt)
    assert "preprinted field labels" in plan and "labelled its bottles by hand" not in plan
    assert all(code in plan for code in codes)


def test_partial_dispatch_prints_original_field_labels_on_the_custody_record(lab, sampler):
    client, device, scope = sampler
    sheet = issue(lab)
    codes = [sheet.bottle_code(2), sheet.bottle_code(1)]
    assert send(client, scope, labelled(lab, *codes)).status_code == 200
    shipment = submissions.accept_submission(
        actor=lab["custodian"], submission_id=Submission.objects.get().pk, snapshot_number=1
    )
    version = shipment.snapshots.get()
    dispatch(shipment, lab["a"]["user"], device, bottle_codes=[codes[1]])
    actions = list(field_custody._actions(version))
    document = custody_pdf.render_document(version, actions=actions)
    text = " ".join(map(page_text, document.pages))
    assert "Field labels" in text and "Assigned at submission" not in text
    assert "handwritten labels" not in text and "different draft revision" not in text
    assert text.count(codes[0]) == 1 and text.count(codes[1]) == 2


def test_unavailable_partial_or_bad_labels_refuse_the_whole_collection(lab, sampler):
    client, _, scope = sampler
    sheet, other = issue(lab), issue(lab, client=lab["b"]["client"])
    one = sheet.bottle_code(1)
    before = records()
    for codes in (
        [],
        [one],
        [one, ""],
        [one, one.lower()],
        [one, "PLN-1-2-03"],
        [one, "FLD-9999999999999999999-001"],
        [one, f"{sheet.number}-003"],
        [one, other.bottle_code(1)],
    ):
        response = send(client, scope, {**labelled(lab, *codes), **photo(picture())})
        assert response.status_code == 422, response.content
        assert response.json()["problems"][0]["field"] == "field_labels"
        assert other.client.name.encode() not in response.content
        assert records() == before
        assert not FieldLabelClaim.objects.exists() and not CollectionPhoto.objects.exists()


def test_receipt_keeps_field_label_order_after_return_and_resubmission(lab, sampler):
    client, _, scope = sampler
    sheet = issue(lab, quantity=3)
    codes = [sheet.bottle_code(i) for i in (2, 3, 1)]
    data = labelled(lab, *codes)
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
    submissions.return_submission(
        actor=lab["custodian"], submission_id=shipment.pk, snapshot_number=1, reason="Recheck"
    )
    submit(lab, shipment)
    submissions.accept_submission(
        actor=lab["custodian"], submission_id=shipment.pk, snapshot_number=2
    )
    expected = shipment.samples.prefetch_related(
        Prefetch("containers", queryset=SubmissionContainer.objects.order_by("-pk"))
    ).get()
    _, rows = submissions.prefill_receipt(expected)
    [sample] = shipment.snapshots.get(number=2).data["samples"]
    expected_pairs = [
        (code, group["description"], group["preservation"])
        for group in sample["containers"]
        for code in group["bottle_codes"]
    ]
    assert [
        (code, row["description"], row["preservation"])
        for code, row in zip(codes, rows, strict=True)
    ] == expected_pairs
    assert expected_pairs[-1] == (codes[2], "Glass bottle", "Chilled")


def test_returned_sample_cannot_reassign_or_free_the_printed_codes(lab, sampler):
    client, _, scope = sampler
    sheet = issue(lab)
    codes = [sheet.bottle_code(2), sheet.bottle_code(1)]
    data = labelled(lab, *codes)
    assert send(client, scope, data).status_code == 200
    shipment = Submission.objects.get()
    sample = shipment.samples.get()
    submissions.return_submission(
        actor=lab["custodian"],
        submission_id=shipment.pk,
        snapshot_number=1,
        reason="Correct location",
    )
    page = client.get(reverse("client_commercial:sample-edit", args=[shipment.pk, sample.pk]))
    assert b"These field labels" in page.content and all(
        code.encode() in page.content for code in codes
    )
    assert page.context["container_formset"] is None
    actor = lab["a"]["user"]
    submissions.save_sample(
        actor=actor,
        submission_id=shipment.pk,
        expected_revision=current(shipment),
        sample_id=sample.pk,
        tests=[lab["tests"]["lead"]],
        containers=[{"description": "Different", "preservation": "", "quantity": 1}],
        **sample_data(lab),
    )
    assert sample.containers.get().quantity == 2
    revision = current(shipment)
    copies = labels.planned_labels(shipment, draft_revision=revision)
    assert [label.code for label in copies] == codes
    assert all(label.draft_revision is None for label in copies)
    assert all(
        "FIELD COPY" in label.heading and "Same bottle only" in label.detail for label in copies
    )
    copies_url = reverse("client_commercial:submission-draft-labels", args=[shipment.pk, revision])
    assert client.get(copies_url).content.startswith(b"%PDF-")
    assert (
        submissions.declaration_data(shipment)["samples"][0]["containers"][0]["bottle_codes"]
        == codes
    )
    submissions.delete_sample(
        actor=actor,
        submission_id=shipment.pk,
        sample_id=sample.pk,
        expected_revision=current(shipment),
    )
    assert send(client, scope, data).status_code == 200
    assert send(client, scope, {**data, "delivery_id": str(uuid4())}).status_code == 422
    assert FieldLabelClaim.objects.count() == 2 and Submission.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_overlapping_sends_have_one_whole_winner_and_no_partial_assignment(lab):
    client, other = Client(), Client()
    account = lab["a"]
    _, scope = register(client, account["user"])
    partner = make_user("partner", client=account["client"])
    _, partner_scope = register(other, partner)
    sheet = issue(lab, quantity=3)
    a, b, c = [sheet.bottle_code(i) for i in range(1, 4)]
    results = race(
        lambda: send(client, scope, labelled(lab, a, b)),
        lambda: send(other, partner_scope, labelled(lab, c, b)),
    )
    assert sorted(response.status_code for response in results) == [200, 422]
    assert Submission.objects.count() == FieldCollectionDelivery.objects.count() == 1
    assert FieldLabelClaim.objects.count() == 2
    assert field_labels.unused_labels(sheet)[0].code in (a, c)
