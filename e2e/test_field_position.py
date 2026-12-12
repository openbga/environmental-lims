"""Capture browser geolocation only on request and carry the reading with field work."""

import json
from datetime import timedelta
from urllib.parse import parse_qs

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from helpers import field, pdf_text, pick
from playwright.sync_api import Page, expect
from test_field_collection import (
    open_planned_samples,
    save_collection_on_device,
    wait_for_local_collection_count,
)

from commercial.models import FieldCollectionDelivery, Submission, SubmissionSample

pytestmark = pytest.mark.django_db(transaction=True)

GEOLOCATION = {"latitude": 38.89812345, "longitude": -77.0460457, "accuracy": 12.375}
POSITION_OBSERVER = """() => {
    const locate = navigator.geolocation.getCurrentPosition.bind(navigator.geolocation);
    window.positionRequests = 0;
    navigator.geolocation.getCurrentPosition = (success, error, options) => {
        window.positionRequests++;
        locate(position => {
            window.lastPositionTime = new Date(position.timestamp).toISOString();
            if (window.deferPosition) {
                window.releasePosition = () => success(position);
            } else {
                success(position);
            }
        }, error, options);
    };
}"""


@pytest.fixture
def planned_sample(demo: Lab) -> SubmissionSample:
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    return submission.samples.get(client_sample_id="TC-OF001-PLAN")


def test_offline_device_position_reaches_recovery_print_and_delivery(
    page: Page, demo: Lab, planned_sample: SubmissionSample, live_server, tmp_path, settings
):
    sample = planned_sample
    submission = sample.submission
    collect = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    prepare = reverse("field:prepare-shipment", args=[submission.pk])
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    page.clock.install()
    context = page.context
    context.grant_permissions(["geolocation"], origin=live_server.url)
    context.set_geolocation(GEOLOCATION)
    context.add_init_script("window.print = () => { document.body.dataset.printInvoked = 'yes'; }")
    context.add_init_script(f"({POSITION_OBSERVER})();")

    open_planned_samples(page, demo)
    page.goto(prepare)
    page.get_by_role("button", name="Prepare shipment for offline use", exact=True).click()
    expect(page.get_by_text("Ready offline", exact=True)).to_be_visible()
    context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    page.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    capture = dialog.get_by_role("button", name="Capture device position", exact=True)
    replace = dialog.get_by_role("button", name="Replace device position", exact=True)
    remove = dialog.get_by_role("button", name="Remove device position", exact=True)
    reading = dialog.locator("[data-field-position-reading]")
    device_data = dialog.locator('input[name="device_position"]')
    assert page.evaluate("window.positionRequests") == 0
    expect(reading).to_be_hidden()
    capture.press("Enter")
    expect(reading).to_be_visible()
    original = device_data.input_value()

    context.set_geolocation(None)
    replace.press("Enter")
    expect(dialog.get_by_role("status").filter(has_text="previous reading")).to_contain_text(
        "The previous reading is still attached."
    )
    expect(device_data).to_have_value(original)
    remove.press("Enter")
    expect(capture).to_be_focused()
    expect(reading).to_be_hidden()
    expect(device_data).to_have_value("")
    context.set_geolocation({**GEOLOCATION, "accuracy": 6.25})
    capture.press("Enter")
    expect(reading).to_contain_text("6.25")
    position = json.loads(device_data.input_value())
    assert position == {
        "latitude": "38.89812345",
        "longitude": "-77.0460457",
        "accuracy_m": "6.25",
        "captured_at": page.evaluate("window.lastPositionTime"),
    }
    expect(reading.locator("time")).to_have_attribute("datetime", position["captured_at"])

    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    location = field(dialog, "Collection location")
    location.fill("Synthetic culvert by the north gate")
    save_collection_on_device(dialog)
    wait_for_local_collection_count(page, 1)
    dialog.get_by_role("button", name="Print saved collection", exact=True).press("Enter")
    expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
    local_print = page.locator("[data-field-print-sheet] [data-field-position-reading]")
    expect(local_print).to_contain_text(position["latitude"])
    expect(local_print.locator("time")).to_have_attribute("datetime", position["captured_at"])
    assert not FieldCollectionDelivery.objects.exists()

    page.evaluate("window.dispatchEvent(new Event('afterprint'))")
    location.fill("Unsaved note for transcription")
    context.set_geolocation({**GEOLOCATION, "accuracy": 5})
    page.evaluate("window.deferPosition = true")
    replace.press("Enter")
    page.wait_for_function("() => typeof window.releasePosition === 'function'")
    page.clock.fast_forward(timedelta(days=1, minutes=1) // timedelta(milliseconds=1))
    expect(dialog).to_contain_text("Copy any unsaved details before closing this form.")
    expect(location).not_to_be_editable()
    expect(reading).to_be_visible()
    expect(replace).to_be_hidden()
    expect(remove).to_be_hidden()
    page.evaluate("window.releasePosition()")
    expect(reading).to_contain_text("6.25")
    page.close()

    context.set_offline(False)
    reopened = context.new_page()
    reopened.goto(reverse("field:device"))
    saved = reopened.get_by_role("region", name="Saved collections")
    saved.get_by_text("View saved details", exact=True).click()
    facts = saved.locator("[data-field-position-reading]")
    expect(facts).to_be_visible()
    for value in ("Browser geolocation", position["latitude"], position["longitude"], "6.25"):
        expect(facts).to_contain_text(value)
    expect(facts.locator("time")).to_have_attribute("datetime", position["captured_at"])
    saved.get_by_role(
        "button", name=f"Print saved collection for {sample.client_sample_id}"
    ).click()
    expect(reopened.locator("body")).to_have_attribute("data-print-invoked", "yes")
    sheet = tmp_path / "saved-field-position.pdf"
    reopened.pdf(path=sheet)
    # PDF readers can infer different word spacing from the same positioned glyphs.
    pages = ["".join(part.split()) for part in pdf_text(sheet).split("\f")]
    first_bottle = f"PLN-{submission.pk}-{sample.pk}-01"
    assert any("Declaredcontainers" in part and first_bottle in part for part in pages)
    printed = "".join(pages)
    for value in ("Browsergeolocation", position["latitude"], position["longitude"], "6.25"):
        assert value in printed
    timestamp = position["captured_at"].replace("T", "").removesuffix("Z")
    assert timestamp in printed
    reopened.evaluate("window.dispatchEvent(new Event('afterprint'))")

    saved.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    restored = reopened.get_by_role("dialog", name="Record collection")
    expect(restored.locator("[data-field-position-reading] time")).to_have_attribute(
        "datetime", position["captured_at"]
    )
    assert reopened.evaluate("window.positionRequests") == 0
    with reopened.expect_request(
        lambda request: request.method == "POST" and request.url.endswith(collect)
    ) as send:
        restored.get_by_role("button", name="Send saved collection", exact=True).click()
    payload = parse_qs(send.value.post_data)
    assert json.loads(payload["device_position"][0]) == position
    assert payload["collection_location"] == ["Synthetic culvert by the north gate"]
    expect(reopened.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    wait_for_local_collection_count(reopened, 0)
    delivery = FieldCollectionDelivery.objects.get()
    assert delivery.event.after["device_position"] == position


def test_cancel_pending_position_and_collect_without_location_permission(
    page: Page, demo: Lab, planned_sample: SubmissionSample, live_server
):
    sample = planned_sample
    collect = reverse("field:collect-sample", args=[sample.submission_id, sample.pk])
    context = page.context
    context.grant_permissions(["geolocation"], origin=live_server.url)
    context.set_geolocation(GEOLOCATION)
    page.add_init_script(f"({POSITION_OBSERVER})();")
    open_planned_samples(page, demo)
    page.goto(collect)
    form = page.locator("[data-field-collection] form")
    capture = form.get_by_role("button", name="Capture device position", exact=True)
    cancel = form.get_by_role("button", name="Cancel position request", exact=True)
    send = form.get_by_role("button", name="Record collection", exact=True)
    save = form.get_by_role("button", name="Save on this device", exact=True)
    pick(field(form, "Collection time zone"), "America/Phoenix")
    field(form, "Collected at").fill("2025-01-15T08:45")

    page.evaluate("window.deferPosition = true")
    capture.press("Enter")
    page.wait_for_function("() => typeof window.releasePosition === 'function'")
    expect(cancel).to_be_visible()
    expect(send).to_be_disabled()
    expect(save).to_be_disabled()
    assert form.evaluate("""form => {
        let submission;
        document.addEventListener("submit", event => { submission = event; },
            { capture: true, once: true });
        form.requestSubmit();
        return submission.defaultPrevented;
    }""")
    cancel.press("Enter")
    expect(capture).to_be_focused()
    expect(send).to_be_enabled()
    expect(save).to_be_enabled()
    page.evaluate("window.releasePosition()")
    expect(form.locator('input[name="device_position"]')).to_have_value("")
    expect(form.locator("[data-field-position-reading]")).to_be_hidden()

    context.clear_permissions()
    capture.press("Enter")
    expect(form.get_by_role("status").filter(has_text="permission")).to_contain_text(
        "Location permission was denied. You can continue without a position."
    )
    with page.expect_request(
        lambda request: request.method == "POST" and request.url.endswith(collect)
    ) as sent:
        send.press("Enter")
    assert parse_qs(sent.value.post_data, keep_blank_values=True)["device_position"] == [""]
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    assert "device_position" not in FieldCollectionDelivery.objects.get().event.after
