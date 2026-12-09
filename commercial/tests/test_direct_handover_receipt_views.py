import pytest

from receipt.models import Sample

from .test_direct_handover import handover
from .test_field_dispatch import receive_direct
from .test_field_shipment_submission import register
from .test_receipt_bottle_code_views import _receive_data, _receive_url
from .test_submissions import accepted

pytestmark = pytest.mark.django_db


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
