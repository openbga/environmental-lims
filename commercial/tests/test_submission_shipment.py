"""A shipment a client sends carries receipt's own limits, so the laboratory is not offered one it
cannot open an order for: the field's own error is shown when the client saves or sends it."""

import uuid

import pytest
from django.core.exceptions import ValidationError

from commercial import submissions
from commercial.forms import SubmissionForm
from commercial.models import Submission
from receipt import services as receipt

from .test_submissions import add_sample, draft, submit  # noqa: F401

pytestmark = pytest.mark.django_db


def test_receipt_names_the_problems_of_the_shipment_fields_it_transfers():
    assert (
        receipt.shipment_problems(coc_reference="C-1", carrier_tracking="", cooler_count=200) == {}
    )
    assert receipt.shipment_problems(coc_reference="C-1", cooler_count=1) == {}
    assert receipt.shipment_problems(coc_reference="C-1", cooler_count=None) == {}
    assert "cooler_count" in receipt.shipment_problems(coc_reference="C-1", cooler_count=201)
    assert "cooler_count" in receipt.shipment_problems(coc_reference="C-1", cooler_count=0)
    assert "carrier_tracking" in receipt.shipment_problems(
        coc_reference="C-1", carrier_tracking="x" * 161
    )
    assert "coc_reference" in receipt.shipment_problems(coc_reference="x" * 121)


def test_a_shipment_with_too_many_packages_cannot_be_sent(lab):
    sub = draft(lab)
    add_sample(lab, sub)
    Submission.objects.filter(pk=sub.pk).update(cooler_count=201)
    with pytest.raises(ValidationError) as caught:
        submit(lab, sub)
    assert "less than or equal to 200" in " ".join(caught.value.message_dict["cooler_count"])
    sub.refresh_from_db()
    assert sub.status == Submission.Status.DRAFT and not sub.snapshots.exists()


def test_a_shipment_at_receipts_limits_is_sent_and_accepted(lab):
    sub = draft(lab)
    add_sample(lab, sub)
    Submission.objects.filter(pk=sub.pk).update(cooler_count=200)
    submit(lab, sub)
    sub.refresh_from_db()
    accepted = submissions.accept_submission(
        actor=lab["pm"], submission_id=sub.pk, snapshot_number=1
    )
    assert accepted.status == Submission.Status.ACCEPTED and accepted.order.cooler_count == 200


def test_the_submission_form_shows_receipts_limits_on_the_field(lab):
    def form(count):
        return SubmissionForm(
            {
                "token": str(uuid.uuid4()),
                "project": lab["a"]["project"].pk,
                "coc_reference": "COC-1",
                "carrier": "Courier",
                "cooler_count": count,
            },
            user=lab["a"]["user"],
        )

    for count, ok in (("200", True), ("1", True), ("201", False), ("0", False)):
        found = form(count)
        found.is_valid()
        assert ("cooler_count" not in found.errors) is ok, count
    assert "200" in " ".join(form("201").errors["cooler_count"])
