"""Camera selection on an accepted shipment before the sampler saves or records a handover."""

import re
from uuid import uuid4

import pytest
from conftest import Lab
from django.urls import reverse
from django.utils import timezone
from helpers import field, lead_water, native_select, pick
from playwright.sync_api import Page, expect
from test_field_bottle_camera import (
    CAMERA_BROWSER,
    camera_button,
    expect_live_preview,
    show_barcode_frame,
    show_codes,
)
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment

from accounts.models import User
from commercial import field_dispatch, submissions
from receipt.models import Project

pytestmark = pytest.mark.django_db(transaction=True)
ACTION = "Record carrier dispatch"
DEVICE = "Synthetic camera dispatch tablet"
DETAILS = {
    "Carrier": "Synthetic parcel carrier",
    "Tracking number": "000-CAMERA-32",
    "Bottle condition": "Caps intact in the sealed cooler",
    "Observed seal numbers": "00032-A\n00032-B",
}


@pytest.fixture
def large_shipment(demo):
    sampler = User.objects.get(username="demo_client")
    shipment = submissions.create_submission(
        actor=sampler,
        token=uuid4(),
        project=Project.objects.get(name="Test Creek Outfall 001"),
        coc_reference="SYNTHETIC-DISPATCH-CAMERA-LARGE",
    )
    lead = lead_water()
    for n, quantity in enumerate([20] * 10 + [1], start=1):
        shipment.refresh_from_db()
        submissions.save_sample(
            actor=sampler,
            submission_id=shipment.pk,
            expected_revision=shipment.revision,
            client_sample_id=f"SYN-CAMERA-{n:02d}",
            matrix="water",
            collection_type="grab",
            collected_at=timezone.now(),
            collector_name="Synthetic sampler",
            collection_location="Test Creek Outfall 001",
            tests=[lead],
            containers=[{"description": "HDPE", "preservation": "Cold", "quantity": quantity}],
        )
    shipment.refresh_from_db()
    shipment = submissions.submit_submission(
        actor=sampler, submission_id=shipment.pk, expected_revision=shipment.revision
    )
    return submissions.accept_submission(
        actor=User.objects.get(username="demo_custodian"),
        submission_id=shipment.pk,
        snapshot_number=shipment.snapshots.get().number,
    )


def _bottles(snapshot):
    return [
        code
        for sample in snapshot.data["samples"]
        for container in sample["containers"]
        for code in container["bottle_codes"]
    ]


def _fill_details(form):
    for label, value in DETAILS.items():
        field(form, label).fill(value)


def _expect_details(form):
    for label, value in DETAILS.items():
        expect(field(form, label)).to_have_value(value)


def test_dispatch_dialog_scans_offline_then_saves_and_sends_only_on_request(
    page: Page, demo: Lab, accepted_shipment
):
    """The normal submission action scans into the same selection with the connection down."""
    page.add_init_script(CAMERA_BROWSER + "\nwindow.BarcodeDetector = undefined;")
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    manual, scanned, *_ = _bottles(snapshot)
    selected = [manual, scanned]
    detail_path = reverse("client_commercial:submission-detail", args=[shipment.pk])
    entry = reverse("field:carrier-dispatch", args=[shipment.pk, snapshot.number])
    delivery = reverse("field:deliver-carrier-dispatch", args=[shipment.pk, snapshot.number])
    _register_browser(page, demo.password, DEVICE)
    page.goto(detail_path)
    expect(
        page.get_by_text("No carrier dispatch has been recorded for this version.", exact=True)
    ).to_be_visible()
    page.get_by_role("link", name=ACTION, exact=True).click()
    dialog = page.get_by_role("dialog", name=ACTION, exact=True)
    save = dialog.get_by_role("button", name="Save handover on this device", exact=True)
    expect(save).to_be_enabled()
    bottles = field(dialog, "Bottles handed over")
    pick(bottles, manual)
    _fill_details(dialog)
    posts = []
    context = page.context

    def observe_dispatch(request):
        if request.method == "POST" and request.url.endswith((entry, delivery)):
            posts.append(request.url)

    context.on("request", observe_dispatch)
    context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    camera_button(dialog).click()
    preview = expect_live_preview(page, native=False)
    show_barcode_frame(page, scanned)
    status = dialog.get_by_role("status").filter(has_text=scanned)
    expect(status).to_contain_text(f"{scanned} added to Bottles handed over.")
    expect(preview).to_be_hidden()
    expect(native_select(bottles)).to_have_values(selected)
    _expect_details(dialog)
    assert not posts
    assert not field_dispatch.dispatch_events(shipment).exists()

    # Check the device from another tab before the sampler chooses Save.
    context.set_offline(False)
    device = context.new_page()
    device.goto(reverse("field:device"))
    saved = device.get_by_role("region", name="Saved carrier handovers", exact=True)
    expect(saved).to_contain_text("No carrier handovers are saved on this device.")
    page.bring_to_front()
    context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    save.click()
    expect(dialog.get_by_text("Handover saved on this device", exact=False)).to_be_visible()
    assert not posts
    assert not field_dispatch.dispatch_events(shipment).exists()

    context.set_offline(False)
    device.reload()
    saved.get_by_text("View saved handover", exact=True).click()
    for value in (*selected, *DETAILS["Observed seal numbers"].splitlines()):
        expect(saved).to_contain_text(value)
    send = saved.get_by_role("button", name="Send handover", exact=True)
    expect(send).to_be_enabled()
    assert not posts
    send.click()
    expect(saved).to_contain_text("Carrier dispatch recorded.")
    assert len(posts) == 1 and posts[0].endswith(delivery)
    assert field_dispatch.dispatch_events(shipment).get().after["bottle_codes"] == selected


def test_direct_dispatch_form_appends_available_codes_to_a_large_shipment(
    page: Page, demo: Lab, large_shipment, accepted_shipment
):
    """Manual text and other observations survive rejected and successful scans."""
    page.add_init_script(CAMERA_BROWSER)
    shipment = large_shipment
    snapshot = shipment.snapshots.get()
    valid = _bottles(snapshot)
    assert len(valid) == 201
    manual, scanned = valid[0], valid[-1]
    foreign = _bottles(accepted_shipment.snapshots.get())[0]
    _register_browser(page, demo.password, DEVICE)
    page.goto(reverse("field:carrier-dispatch", args=[shipment.pk, snapshot.number]))
    form = page.get_by_role("dialog", name=ACTION, exact=True)
    expect(form).to_be_visible()
    bottles = form.get_by_role("textbox", name=re.compile("^Bottles handed over"))
    typed = f"  {manual}  \n"
    bottles.fill(typed)
    _fill_details(form)
    camera_button(form).click()
    preview = expect_live_preview(page)
    duplicate = form.get_by_role("status").filter(has_text="already selected")
    unavailable = form.get_by_role("status").filter(has_text="unavailable for this dispatch")

    show_codes(page, valid[1], scanned)
    multiple = form.get_by_role("status").filter(has_text="Show one bottle barcode at a time.")
    expect(multiple).to_be_visible()
    expect(bottles).to_have_value(typed)
    show_codes(page, manual)
    expect(duplicate).to_contain_text(manual)
    expect(bottles).to_have_value(typed)
    show_codes(page, foreign)
    expect(unavailable).to_contain_text(foreign)
    expect(bottles).to_have_value(typed)
    expect(preview).to_be_visible()
    show_codes(page, scanned)
    added = form.get_by_role("status").filter(has_text="added to Bottles handed over")
    expect(added).to_contain_text(scanned)
    expect(bottles).to_have_value(re.compile(rf"^{re.escape(typed)}{scanned}\n?$"))
    expect(preview).to_be_hidden()
    _expect_details(form)
    assert not field_dispatch.dispatch_events(shipment).exists()

    form.get_by_role("button", name=ACTION, exact=True).click()
    expect(page.get_by_text("Carrier dispatch recorded.", exact=True)).to_be_visible()
    assert field_dispatch.dispatch_events(shipment).get().after["bottle_codes"] == [manual, scanned]
    assert not page.console_errors
