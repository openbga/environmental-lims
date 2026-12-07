import pytest
from django.urls import reverse

from commercial import field_devices, field_dispatch, submissions
from commercial.models import SubmissionContainer, SubmissionSample

from .conftest import sample_data
from .test_field_device_views import _register_browser
from .test_submissions import add_sample, draft, submit

pytestmark = pytest.mark.django_db


def accept(lab, shipment):
    submit(lab, shipment)
    return submissions.accept_submission(
        actor=lab["custodian"], submission_id=shipment.pk, snapshot_number=1
    )


def dispatch_urls(shipment):
    return (
        reverse("field:carrier-dispatch", args=[shipment.pk, 1]),
        reverse("client_commercial:submission-detail", args=[shipment.pk]),
        reverse("commercial:submission-detail", args=[shipment.pk]),
    )


def observed(codes):
    return {
        "bottle_codes": codes,
        "carrier": "Example courier",
        "tracking": "000TEST-7",
        "condition": "Caps secure",
        "seal_numbers": "007\n008",
    }


def test_dispatch_view_requires_client_ownership_accepted_version_and_registration(client, lab):
    shipment = draft(lab)
    add_sample(lab, shipment)
    entry, detail, _ = dispatch_urls(shipment)
    device_url = reverse("field:device")

    assert client.get(entry).status_code == 302
    client.force_login(lab["a"]["user"])
    assert client.get(entry).status_code == 404
    accept(lab, shipment)
    assert client.get(entry)["Location"] == device_url
    assert client.post(entry)["Location"] == device_url
    _register_browser(client, lab["b"]["user"])
    assert client.get(entry).status_code == client.post(entry).status_code == 404
    assert client.get(detail).status_code == 404
    client.force_login(lab["custodian"])
    assert client.get(entry).status_code == client.post(entry).status_code == 403

    device = _register_browser(client, lab["a"]["user"])
    assert client.get(reverse("field:carrier-dispatch", args=[shipment.pk, 2])).status_code == 404
    field_devices.revoke_device(actor=lab["admin"], pk=device.pk, reason="Test retirement")
    assert client.get(entry)["Location"] == client.post(entry)["Location"] == device_url
    assert not field_dispatch.dispatch_events(shipment).exists()


def test_dispatch_form_shows_unavailable_bottles_and_keeps_handover_details(client, lab):
    shipment = draft(lab)
    sample = add_sample(lab, shipment)
    accept(lab, shipment)
    first, second = [f"PLN-{shipment.pk}-{sample.pk}-{n}" for n in ["01", "02"]]
    entry, detail, staff = dispatch_urls(shipment)
    _register_browser(client, lab["a"]["user"])
    assert f'href="{entry}"'.encode() in client.get(detail).content
    ready = client.get(entry)
    assert ready.status_code == 200 and "no-store" in ready["Cache-Control"]
    options = dict(ready.context["form"].fields["bottle_codes"].choices)
    assert set(options) == {first, second} and sample.client_sample_id in options[first]

    # Another tab dispatched the bottles after the sampler opened this form.
    assert client.post(entry, observed([first, second]))["Location"] == detail
    refused = client.post(entry, observed([first, second]))
    assert refused.status_code == 200
    form = refused.context["form"]
    assert not form.has_choices and first in form.errors["bottle_codes"][0]
    assert form["condition"].value() == "Caps secure" and b"Caps secure" in refused.content
    assert b"Record carrier dispatch</button>" not in refused.content
    assert field_dispatch.dispatch_events(shipment).count() == 1
    empty = client.get(entry)
    assert b"No bottles available for dispatch" in empty.content
    client_detail = client.get(detail).content
    assert f'href="{entry}"'.encode() not in client_detail
    assert b"000TEST-7" in client_detail and b"007\n008" in client_detail
    client.force_login(lab["custodian"])
    assert b"000TEST-7" in client.get(staff).content
    client.force_login(lab["analyst"])
    assert client.get(staff).status_code == 403


def test_large_accepted_version_lists_available_bottles_and_posts_one_field(client, lab):
    shipment = draft(lab)
    samples = SubmissionSample.objects.bulk_create(
        [
            SubmissionSample(
                submission=shipment, position=n, **sample_data(lab, client_sample_id=f"SYN-{n}")
            )
            for n in range(1, 52)
        ]
    )
    SubmissionContainer.objects.bulk_create(
        [
            SubmissionContainer(sample=sample, quantity=20, description="HDPE", preservation="Cold")
            for sample in samples
        ]
    )
    through = SubmissionSample.tests.through
    through.objects.bulk_create(
        [
            through(submissionsample_id=sample.pk, testdefinition_id=lab["tests"]["lead"].pk)
            for sample in samples
        ]
    )
    accept(lab, shipment)
    entry, detail, staff = dispatch_urls(shipment)
    _register_browser(client, lab["a"]["user"])
    page = client.get(entry)
    codes = [f"PLN-{shipment.pk}-{sample.pk}-{n:02d}" for sample in samples for n in range(1, 21)]
    assert len(codes) == 1020
    assert b"<summary>Available bottles</summary>" in page.content
    assert b"SYN-51" in page.content and codes[-1].encode() in page.content
    assert page.context["form"]["bottle_codes"].widget_type == "textarea"
    limit = page.context["form"].fields["bottle_codes"].max_length
    oversized = client.post(entry, observed("X" * (limit + 1)))
    assert oversized.context["form"].errors["bottle_codes"]
    too_many = client.post(entry, observed("X\n" * (len(codes) + 1)))
    assert "only once" in too_many.context["form"].errors["bottle_codes"][0]
    assert not field_dispatch.dispatch_events(shipment).exists()
    assert client.post(entry, observed("\r\n".join(codes) + "\r\n"))["Location"] == detail
    assert field_dispatch.dispatch_events(shipment).get().after["bottle_codes"] == codes
    client_history = client.get(detail)
    client.force_login(lab["custodian"])
    for view in (client_history, client.get(staff)):
        assert b"<summary>Show 1020 bottle codes</summary>" in view.content
        assert all(f">{code}</span>".encode() in view.content for code in codes)
