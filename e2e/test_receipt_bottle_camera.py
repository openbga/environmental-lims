"""An intake custodian scans a declared bottle into the physical container they select."""

import re
from urllib.parse import urlsplit

import pytest
from django.core.management import call_command
from django.urls import reverse
from helpers import choose, field
from playwright.sync_api import Page, expect
from test_commercial_intake import inspect_shipment
from test_field_bottle_camera import CAMERA_BROWSER, camera_button, expect_live_preview, show_codes
from test_receipt import container

from accounts.models import User
from commercial import submissions
from commercial.models import Submission
from core.models import AuditEvent

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def accepted_shipment(demo):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0301")
    receiver = User.objects.get(username="demo_custodian")
    return submissions.accept_submission(
        actor=receiver, submission_id=shipment.pk, snapshot_number=1
    )


def test_camera_fills_only_the_selected_container_and_receipt_still_requires_submit(
    page: Page, sign_in_as, accepted_shipment
):
    shipment = accepted_shipment
    expected = shipment.samples.get(client_sample_id="TC-OF001-A")
    frozen = shipment.snapshots.get().data["samples"]
    first_type, second_type = next(
        sample["containers"] for sample in frozen if sample["id"] == expected.pk
    )
    (first_code,) = first_type["bottle_codes"]
    (second_code,) = second_type["bottle_codes"]
    other = next(sample for sample in frozen if sample["id"] != expected.pk)
    unrelated_code = other["containers"][0]["bottle_codes"][0]
    events = AuditEvent.objects.filter(
        object_id=str(shipment.pk), action="submission.sample_received"
    )

    page.add_init_script(CAMERA_BROWSER)
    sign_in_as("custodian")
    page.goto(reverse("commercial:submission-detail", args=[shipment.pk]))
    receipt_url = reverse("commercial:submission-receive", args=[shipment.pk, expected.pk])
    receive_link = page.get_by_role("link", name=f"Receive {expected.client_sample_id}", exact=True)
    with page.expect_response(
        lambda response: (
            response.request.is_navigation_request() and urlsplit(response.url).path == receipt_url
        )
    ) as loaded:
        receive_link.click()
    assert "camera=(self)" in loaded.value.headers["permissions-policy"]
    receipt = page.get_by_role("dialog", name="Receive sample")
    first, second = container(receipt, 1), container(receipt, 2)
    first_value = field(first, "Planned bottle code")
    second_value = field(second, "Planned bottle code")
    for value in (first_value, second_value):
        expect(value).to_have_value("")
    scan = camera_button(second)
    expect(scan).to_be_enabled()
    assert page.evaluate("window.bottleCamera.requests") == []

    posts = []

    def track_post(request):
        if request.method == "POST":
            posts.append(urlsplit(request.url).path)

    page.on("request", track_post)
    first_value.fill(first_code.lower())
    first_value.press("Enter")
    expect(first_value).to_be_focused()
    expect(camera_button(first)).to_be_disabled()

    status = receipt.locator("[data-field-camera-status]")
    cancel = receipt.get_by_role("button", name="Cancel scan", exact=True)
    page.evaluate("window.bottleCamera.permission = 'denied'")
    scan.click()
    expect(status).to_contain_text("Camera access was denied.")
    expect(second_value).to_be_focused()

    page.evaluate("window.bottleCamera.permission = 'granted'")
    scan.click()
    preview = expect_live_preview(page)
    show_codes(page, first_code, second_code)
    expect(status).to_contain_text("Show one bottle barcode at a time.")
    show_codes(page, "C-00000001")
    expect(status).to_contain_text("does not contain a full planned bottle code")
    show_codes(page, unrelated_code)
    expect(status).to_contain_text("accepted bottle plan")
    show_codes(page, first_code)
    expect(status).to_contain_text("already entered")
    expect(second_value).to_have_value("")
    expect(first_value).to_have_value(first_code.lower())
    cancel.click()
    expect(scan).to_be_focused()
    expect(preview).to_be_hidden()
    assert page.evaluate("window.bottleCamera.tracks[0].readyState") == "ended"

    show_codes(page, second_code)
    scan.click()
    expect(second_value).to_have_value(second_code)
    expect(second_value).to_be_focused()
    expect(preview).to_be_hidden()
    assert page.evaluate("window.bottleCamera.tracks.map(track => track.readyState)") == [
        "ended",
        "ended",
    ]
    assert not posts
    assert not shipment.order.samples.exists() and not events.exists()

    # A normal validation error keeps both entries and leaves the scanner usable.
    receive = receipt.get_by_role("button", name="Receive sample", exact=True)
    receive.click()
    expect(receipt.get_by_text("Your entries were kept", exact=False)).to_be_visible()
    expect(first_value).to_have_value(first_code.lower())
    expect(second_value).to_have_value(second_code)
    assert posts == [receipt_url]
    assert not shipment.order.samples.exists() and not events.exists()

    inspect_shipment(receipt)
    second.get_by_label("Remove this container").check()
    row_count = receipt.get_by_role("group", name=re.compile(r"^Container \d+$")).count()
    receipt.get_by_role("button", name="Add container", exact=True).click()
    added = container(receipt, row_count + 1)
    added_value = field(added, "Planned bottle code")
    choose(field(added, "Container type"), second_type["description"])
    choose(field(added, "Preservative"), second_type["preservation"])
    choose(field(added, "Condition at receipt"), "Intact")
    expect(added_value).to_have_value("")
    show_codes(page, second_code)
    camera_button(added).click()
    expect(added_value).to_have_value(second_code)
    expect(first_value).to_have_value(first_code.lower())
    assert posts == [receipt_url]
    assert not shipment.order.samples.exists() and not events.exists()

    receive.click()
    expect(receipt).to_be_hidden()
    assert posts == [receipt_url, receipt_url]
    sample = shipment.order.samples.get()
    assert sample.custody_events.count() == 1
    first_label, second_label = sample.containers.order_by("pk").values_list("label", flat=True)
    assert events.get().after["planned_bottle_links"] == [
        {"planned_code": first_code, "lab_label": first_label},
        {"planned_code": second_code, "lab_label": second_label},
    ]
    history = page.locator(".vr-history-item").filter(has_text="Submission sample received")
    for code, label in ((first_code, first_label), (second_code, second_label)):
        expect(history.get_by_role("listitem").filter(has_text=code)).to_contain_text(label)


def test_camera_can_restart_after_receipt_request_fails(page: Page, sign_in_as, accepted_shipment):
    expected = accepted_shipment.samples.get(client_sample_id="TC-OF001-A")
    receipt_url = reverse("commercial:submission-receive", args=[accepted_shipment.pk, expected.pk])
    page.add_init_script(CAMERA_BROWSER)
    sign_in_as("custodian")
    page.goto(receipt_url)
    receipt = page.get_by_role("dialog", name="Receive sample")
    inspect_shipment(receipt)

    first = container(receipt, 1)
    bottle = field(first, "Planned bottle code")
    scan = camera_button(first)
    scan.click()
    preview = expect_live_preview(page)

    page.route(f"**{receipt_url}", lambda route: route.abort(), times=1)
    receipt.get_by_role("button", name="Receive sample", exact=True).click()
    expect(receipt.get_by_role("alert").filter(has_text="Your input was kept")).to_be_visible()
    expect(preview).to_be_hidden()
    expect(field(receipt, "Cooler temperature")).to_have_value("3.900")
    expect(bottle).to_have_value("")
    assert page.evaluate("window.bottleCamera.tracks[0].readyState") == "ended"
    assert not accepted_shipment.order.samples.exists()

    scan.click()
    expect_live_preview(page)
    plan = receipt.get_by_role("region", name="Accepted bottle plan")
    code = plan.get_by_role("listitem").first.inner_text()
    show_codes(page, code)
    expect(bottle).to_have_value(code)
