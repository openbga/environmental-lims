import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from receipt.models import CustodyEvent, Sample

from .test_direct_handover import handover
from .test_dispatch_photos import upload
from .test_field_dispatch import receive_direct
from .test_field_shipment_submission import register
from .test_receipt_bottle_code_views import _receive_data, _receive_url
from .test_receipt_clock_confirmation import accept
from .test_submissions import accepted, add_sample, draft

pytestmark = pytest.mark.django_db


def test_receipt_keeps_photos_with_the_expected_samples_handover(client, lab):
    shipment = draft(lab)
    expected = add_sample(lab, shipment)
    other = add_sample(lab, shipment, client_sample_id="Sibling sample")
    shipment = accept(lab, shipment)
    sampler = lab["a"]["user"]
    device = register(sampler)
    sender = handover(shipment, sampler, device, sample_id=expected.pk)
    sibling = handover(shipment, sampler, device, sample_id=other.pk)
    sibling_photo, _ = upload((shipment, sampler, device, sibling), kind="cooler")
    sibling_url = reverse(
        "commercial:dispatch-photo-download", args=[shipment.pk, sibling.pk, sibling_photo.pk]
    )
    client.force_login(lab["custodian"])
    url = _receive_url(shipment, expected)
    page = client.get(url)
    assert b"No photos recorded." in page.content
    assert sibling_url.encode() not in page.content
    assert not page.context["form"]["direct_handover_id"].value()

    photo, _ = upload((shipment, sampler, device, sender), kind="seal")
    photo_url = reverse(
        "commercial:dispatch-photo-download", args=[shipment.pk, sender.pk, photo.pk]
    )
    for headers in ({}, {"X-VR-Form": "1"}):
        with CaptureQueriesContext(connection) as queries:
            page = client.get(url, headers=headers)
        photo_queries = [q["sql"] for q in queries if '"commercial_dispatchphoto"' in q["sql"]]
        assert len(photo_queries) == 1 and '"content"' not in photo_queries[0]
        section = page.content.split(b'aria-labelledby="receipt-direct-handover"', 1)[1].split(
            b"</section>", 1
        )[0]
        for value in (
            b"Handover photos (1)",
            b"Download custody seal",
            b"Uploaded ",
            photo_url.encode(),
        ):
            assert value in section
        assert sibling_url.encode() not in page.content
        assert not page.context["form"]["direct_handover_id"].value()

    rows = [{"description": "Bottle", "condition": "Intact"}]
    invalid = client.post(
        url, {**_receive_data(lab, shipment, expected, rows), "seal_condition": ""}
    )
    assert invalid.context["form"].errors["seal_condition"]
    assert photo_url.encode() in invalid.content
    assert not CustodyEvent.objects.exists()


def test_prior_independent_receipt_closes_confirmation_on_open_form(client, lab):
    shipment = accepted(lab)
    expected = shipment.samples.get()
    sampler = lab["a"]["user"]
    sender = handover(shipment, sampler, register(sampler))
    client.force_login(lab["custodian"])
    url = _receive_url(shipment, expected)
    form = client.get(url).context["form"]
    assert form["relinquished_by"].value() == sender.after["sampler_name"]
    assert list(form.fields["direct_handover_id"].choices)[0][0] == str(sender.pk)
    assert not form["direct_handover_id"].value()

    independent = receive_direct(lab, shipment, expected.client_sample_id)
    shipment.order.refresh_from_db()
    page = client.get(url)
    assert b"Direct handover confirmation is closed" in page.content
    assert "direct_handover_id" not in page.context["form"].fields
    assert not page.context["form"]["relinquished_by"].value()

    # A custodian submitting the original open form must see an error before a second receipt.
    data = _receive_data(
        lab, shipment, expected, [{"description": "Bottle", "condition": "Intact"}]
    )
    page = client.post(url, {**data, "direct_handover_id": str(sender.pk)})
    assert page.context["form"].errors["direct_handover_id"]
    assert list(Sample.objects.all()) == [independent]
