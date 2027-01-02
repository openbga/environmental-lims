"""Browser recovery when confirmation, concurrent edits, or site storage intervene."""

import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlencode
from uuid import uuid4

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from helpers import field, pdf_text, pick, sign_in, sign_out
from playwright.sync_api import Locator, Page, Playwright, Route, expect
from test_dispatch_photos import photo_file
from test_field_collection import (
    assert_request_clock,
    open_planned_samples,
    save_collection_on_device,
    wait_for_local_collection_count,
)

from accounts.models import User
from commercial import field_devices, submissions
from commercial.field_collection_access import LOGIN_COOKIE
from commercial.models import FieldCollectionDelivery, FieldDevice, Submission, SubmissionSample
from commercial.pricing import test_label as requested_test_label
from core.models import AuditEvent
from receipt.models import Sample

pytestmark = pytest.mark.django_db(transaction=True)

MISSING_CLASSIFICATION = "The original sample classification is unavailable in this copy."
MISSING_PLAN = (
    "The original requested tests, containers and field notes are unavailable in this copy. "
    "Planned bottle label codes are unavailable."
)
MISSING_SHIPMENT = "The original shipment declarations are unavailable in this copy."
LOCAL_COPY = "Local copy. Delivery to the laboratory is unconfirmed."
HANDOVER_TITLE = "Paper custody handover"


def _printed_handover_pages(path: Path, *, sample: str, submission: str, coc: str) -> list[str]:
    # Keep Poppler's page breaks while removing spaces and line breaks inside each page.
    pages = [re.sub(r"\s+", "", page) for page in pdf_text(path).removesuffix("\f").split("\f")]
    assert len(pages) >= 2
    assert all(pages)
    summary, handover = pages[0], pages[-1]
    title = "".join(HANDOVER_TITLE.split())
    assert handover.startswith(title)
    assert all(title not in page for page in pages[:-1])
    for value in (
        LOCAL_COPY,
        f"Sample {sample}",
        f"Submission {submission}",
        f"Chain of custody reference {coc}",
    ):
        label = re.sub(r"\s+", "", value)
        assert label in summary
        assert label in handover
    for value in (
        "Relinquished by",
        "Received by",
        "Containers transferred (IDs and quantities)",
        "Condition and seal numbers",
        "Carrier",
        "Tracking number",
        "For a common carrier, enter the carrier and tracking number and leave the recipient "
        "signature blank.",
        "Handwritten entries stay on paper. Laboratory receipt is recorded separately.",
    ):
        assert re.sub(r"\s+", "", value) in handover
    for value in (
        "Name",
        "Organization",
        "Signature",
        "Date and local time",
        "Time zone / UTC offset",
    ):
        assert handover.count(re.sub(r"\s+", "", value)) == 2
    return pages


@pytest.fixture
def planned_sample(demo: Lab) -> SubmissionSample:
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    return submission.samples.get(client_sample_id="TC-OF001-PLAN")


def open_collection(page: Page, sample: SubmissionSample) -> Locator:
    planned = page.get_by_role("table", name="Planned samples")
    planned.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    expect(dialog).to_be_visible()
    return dialog


@pytest.mark.only_browser("chromium")
def test_visible_start_is_checked_after_the_plan_changes_to_grab(page, demo, planned_sample):
    planned_sample.collection_type = "composite"
    planned_sample.save(update_fields=["collection_type"])
    open_planned_samples(page, demo)
    dialog = open_collection(page, planned_sample)
    start = field(dialog, "Collection started at")
    start.fill("2024-11-02T01:15")

    # A colleague revises the plan while the sampler has the original form open.
    planned_sample.collection_type = "grab"
    planned_sample.save(update_fields=["collection_type"])
    shipment = planned_sample.submission
    shipment.revision += 1
    shipment.save(update_fields=["revision"])
    dialog.get_by_role("button", name="Record collection", exact=True).click()
    expect(dialog.get_by_text("This field is required.", exact=True).first).to_be_visible()
    start.fill("2099-01-15T08:45")
    dialog.get_by_role("button", name="Save on this device", exact=True).click()
    expect(
        dialog.get_by_text("This time cannot be in the future according to this device’s clock.")
    ).to_be_visible()
    wait_for_local_collection_count(page, 0)


@pytest.mark.only_browser("chromium")
def test_native_collection_warns_before_leaving_unsaved_edits(page, demo, planned_sample):
    open_planned_samples(page, demo)
    page.route("**/htmx.min.js", lambda route: route.abort())
    url = reverse("field:collect-sample", args=[planned_sample.submission_id, planned_sample.pk])
    page.goto(url)
    cancel = page.get_by_role("link", name="Cancel", exact=True)
    location = field(page, "Collection location")
    prompts = []

    def stay(dialog):
        prompts.append(dialog.type)
        dialog.dismiss()

    page.on("dialog", stay)
    expect(page.get_by_role("button", name="Save on this device")).to_be_enabled()
    # The original plan and default time zone alone are safe to leave.
    page.get_by_role("button", name="Record collection", exact=True).click()
    expect(page.get_by_text("This field is required.", exact=True).first).to_be_visible()
    cancel.click()
    expect(page).to_have_url(reverse("field:planned-samples"))
    assert not prompts

    page.goto(url)
    expect(page.get_by_role("button", name="Save on this device")).to_be_enabled()
    location.fill("Synthetic creek west bank")
    cancel.click()
    assert prompts == ["beforeunload"]
    expect(location).to_have_value("Synthetic creek west bank")

    # The server returns the unsaved location when the collection time is missing.
    prompts.clear()
    page.get_by_role("button", name="Record collection", exact=True).click()
    expect(page.get_by_text("This field is required.", exact=True)).to_be_visible()
    assert not prompts
    cancel.click()
    assert prompts == ["beforeunload"]
    expect(location).to_have_value("Synthetic creek west bank")

    save_collection_on_device(page)
    cancel.click()
    expect(page).to_have_url(reverse("field:planned-samples"))
    assert prompts == ["beforeunload"]
    page.goto(url)
    expect(location).to_have_value("Synthetic creek west bank")
    # The same validation error leaves a matching device copy safe to close.
    with page.expect_event("domcontentloaded"):
        page.get_by_role("button", name="Send saved collection", exact=True).click()
    expect(page.get_by_text("This field is required.", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Send saved collection", exact=True)).to_be_enabled()
    cancel.click()
    expect(page).to_have_url(reverse("field:planned-samples"))
    assert prompts == ["beforeunload"]

    page.goto(url)
    expect(location).to_have_value("Synthetic creek west bank")
    location.fill("Synthetic creek east bank")
    cancel.click()
    assert prompts == ["beforeunload", "beforeunload"]
    field(page, "Collected at").fill("2025-01-15T08:45")
    page.get_by_role("button", name="Send saved collection", exact=True).click()
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    assert prompts == ["beforeunload", "beforeunload"]
    planned_sample.refresh_from_db()
    assert planned_sample.collection_location == "Synthetic creek east bank"


def test_saving_planned_collection_closes_earlier_discard_prompt(page, demo, planned_sample):
    open_planned_samples(page, demo)
    form = open_collection(page, planned_sample)
    save_collection_on_device(form)
    discard = form.get_by_role("button", name="Discard saved collection")
    confirm = form.get_by_role("button", name="Discard", exact=True)
    discard.click()
    expect(confirm).to_be_visible()

    field(form, "Collection location").fill("Corrected creek location")
    expect(confirm).to_be_hidden()
    discard.click()
    expect(confirm).to_be_visible()
    save_collection_on_device(form)
    expect(discard).to_be_enabled()
    [saved] = _saved_rows(page)
    assert saved["fields"]["collection_location"] == "Corrected creek location"
    expect(confirm).to_be_hidden()
    # The discarded editor must stay closed while its replacement loads.
    field(form, "Collection location").evaluate(
        """input => window.addEventListener("pagehide", () => {
            sessionStorage.setItem("discard-closed", String(input.form.hidden));
        }, { once: true })"""
    )
    discard.click()
    confirm.click()
    expect(page).to_have_url(
        reverse("field:collect-sample", args=[planned_sample.submission_id, planned_sample.pk])
    )
    assert page.evaluate("sessionStorage.getItem('discard-closed')") == "true"
    assert not _saved_rows(page)


def test_discard_keeps_planned_collection_if_edited_during_registration_check(
    page, demo, planned_sample
):
    open_planned_samples(page, demo)
    form = open_collection(page, planned_sample)
    location = field(form, "Collection location")
    location.fill("Synthetic creek west bank")
    save_collection_on_device(form)
    [saved] = _saved_rows(page)

    def edit_before_reply(route):
        response = route.fetch()
        assert response.ok
        location.fill("Synthetic creek east bank")
        route.fulfill(response=response)

    # A previous print error must not mask the result of the discard.
    page.evaluate("window.print = undefined")
    form.get_by_role("button", name="Print saved collection").click()
    expect(form.get_by_text("Printing is unavailable here")).to_be_visible()
    form.get_by_role("button", name="Discard saved collection").click()
    page.route(f"**{reverse('field:collection-status')}", edit_before_reply, times=1)
    form.get_by_role("button", name="Discard", exact=True).click()
    expect(form.get_by_text("Discard canceled")).to_be_visible()
    expect(location).to_have_value("Synthetic creek east bank")
    assert _saved_rows(page) == [saved]

    save_collection_on_device(form)
    [updated] = _saved_rows(page)
    assert updated["fields"]["collection_location"] == "Synthetic creek east bank"


def test_device_clock_processes_revocation_after_cookie_change(page, demo, planned_sample):
    open_planned_samples(page, demo)
    save_collection_on_device(open_collection(page, planned_sample))
    page.goto(reverse("field:device"))
    expect(page.get_by_role("region", name="Saved collections")).to_contain_text(
        planned_sample.client_sample_id
    )
    field_devices.revoke_device(
        actor=User.objects.get(username="demo_custodian"),
        pk=FieldDevice.objects.get(owner=planned_sample.submission.created_by).pk,
        reason="Retired tablet.",
    )

    def revoke_before_body(route):
        response = route.fetch()
        assert response.status == 403 and response.json()["state"] == "registration-revoked"
        # A browser can process the Set-Cookie header before it reads the denial.
        page.context.clear_cookies(name=LOGIN_COOKIE)
        page.evaluate("document.dispatchEvent(new Event('vr:field-identity-changed'))")
        route.fulfill(response=response)

    page.route(f"**{reverse('field:collection-status')}", revoke_before_body, times=1)
    clock = page.get_by_role("region", name="Device clock")
    clock.get_by_role("button", name="Check device clock").click()
    expect(clock.get_by_role("status")).to_contain_text("registration was revoked")
    wait_for_local_collection_count(page, 0)


def test_collection_clock_check_survives_an_offline_save_and_reaches_intake(
    page: Page, demo: Lab, planned_sample: SubmissionSample
):
    sample = planned_sample
    submission = sample.submission
    status_url = reverse("field:collection-status")
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    button = dialog.get_by_role("button", name="Check device clock", exact=True)
    status = dialog.locator("[data-field-collection-clock-status]")
    reading = dialog.locator("[data-field-collection-clock-reading]")
    save = dialog.get_by_role("button", name="Save on this device", exact=True)
    collected = field(dialog, "Collected at")
    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    original_collected = "2025-01-15 08:45"
    collected.fill(original_collected)
    delivery_id = dialog.locator('input[name="delivery_id"]').input_value()
    expect(reading).to_be_hidden()

    # Advance only the wall clock. The monotonic timer still measures actual HTTP transit.
    page.evaluate("""() => {
        const deviceNow = Date.now.bind(Date);
        Date.now = () => deviceNow() + 90_000;
    }""")
    with page.expect_response(
        lambda response: (
            response.url.endswith(status_url)
            and response.request.post_data_json.get("clock_check") is True
        )
    ) as check:
        button.press("Enter")
    assert check.value.ok
    request = check.value.request.post_data_json
    assert request.keys() == {"clock_check", "entries"}
    [target] = request["entries"]
    assert target.keys() == {
        "submission_id",
        "sample_id",
        "expected_revision",
        "delivery_id",
    }
    assert int(target["submission_id"]) == submission.pk
    assert int(target["sample_id"]) == sample.pk
    assert int(target["expected_revision"]) == submission.revision
    assert target["delivery_id"] == delivery_id
    server = check.value.json()
    assert server["clock_token"]
    assert [entry["state"] for entry in server["entries"]] == ["open"]
    expect(reading).to_contain_text("ahead of the laboratory server")
    expect(reading).to_contain_text(re.compile(r"Round trip", re.I))
    expect(collected).to_have_value(original_collected)
    result = reading.inner_text()
    assert not FieldCollectionDelivery.objects.exists()

    def hold_second_check(route: Route):
        if route.request.post_data_json.get("clock_check") is not True:
            route.continue_()

    # Leave the replacement request in flight until connectivity is lost.
    page.route(f"**{status_url}", hold_second_check)
    button.press("Enter")
    expect(status).to_contain_text("Checking the device clock")
    expect(save).to_be_disabled()
    context = page.context
    context.set_offline(True)
    expect(button).to_have_attribute("aria-disabled", "true")
    expect(status).to_contain_text("Reconnect to check the device clock.")
    expect(reading).to_have_text(result)
    expect(save).to_be_enabled()
    save_collection_on_device(dialog)
    wait_for_local_collection_count(page, 1)
    page.close()

    context.set_offline(False)
    reopened = context.new_page()
    reopened.goto(reverse("field:device"))
    saved = reopened.get_by_role("region", name="Saved collections")
    saved.get_by_role("link", name=sample.client_sample_id, exact=True).press("Enter")
    restored = reopened.get_by_role("dialog", name="Record collection")
    expect(restored.locator("[data-field-collection-clock-reading]")).to_have_text(result)
    expect(field(restored, "Collected at")).to_have_value(original_collected)
    with reopened.expect_request(
        lambda request: request.method == "POST" and request.url.endswith(collect_url)
    ) as send:
        restored.get_by_role("button", name="Send saved collection", exact=True).press("Enter")
    payload = parse_qs(send.value.post_data)
    assert payload["delivery_id"] == [delivery_id]
    evidence = json.loads(payload["collection_clock_check"][0])
    assert evidence["token"] == server["clock_token"]
    expect(reopened.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    wait_for_local_collection_count(reopened, 0)

    sample.refresh_from_db()
    assert sample.collected_at == datetime(2025, 1, 15, 15, 45, tzinfo=UTC)
    event = FieldCollectionDelivery.objects.get(delivery_id=delivery_id).event
    assert event.after["sample_id"] == sample.pk
    clock = event.after["collection_clock_check"]
    assert clock["server_now"] == server["server_now"]
    for key in ("sent_ms", "received_ms", "elapsed_ms"):
        assert clock[key] == evidence[key]
    assert 0 < clock["low_ms"] <= clock["high_ms"]
    assert "token" not in clock

    reopened.goto(reverse("client_commercial:submission-detail", args=[submission.pk]))
    reopened.get_by_role("button", name="Submit to laboratory").press("Enter")
    expect(reopened.get_by_text("Submitted. The laboratory will review it")).to_be_visible()
    sign_out(reopened, "^demo_client")
    sign_in(reopened, "demo_custodian", demo.password)
    reopened.goto(reverse("commercial:submission-detail", args=[submission.pk]))
    history = reopened.get_by_role("region", name="History")
    check_details = history.locator("details").filter(has_text="Collection device clock check")
    history_item = check_details.locator("xpath=ancestor::li[1]")
    expect(history_item).to_contain_text(sample.client_sample_id)
    expect(history_item.get_by_text("Field delivery clock comparison", exact=True)).to_be_visible()
    check_details.locator("summary").press("Enter")
    expect(check_details.get_by_text("Checked at (UTC)", exact=True)).to_be_visible()
    checked_at = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=server["server_now"])
    expect(check_details.locator("time")).to_have_attribute(
        "datetime", checked_at.isoformat(timespec="milliseconds")
    )
    expect(check_details.get_by_text("Estimated clock difference", exact=True)).to_be_visible()
    expect(check_details).to_contain_text(
        f"{clock['low_ms']:,} to {clock['high_ms']:,} ms ahead of the laboratory server"
    )
    expect(check_details.get_by_text("Round trip", exact=True)).to_be_visible()


def test_collection_plan_shows_sample_classification_and_blank_shipment_in_page_and_dialog(
    page: Page, demo: Lab, planned_sample: SubmissionSample
):
    sample = planned_sample
    sample.sample_type = Sample.SampleType.FIELD_DUPLICATE
    sample.planned_collection_on = None
    sample.save(update_fields=["sample_type", "planned_collection_on"])
    submission = sample.submission
    submission.carrier = ""
    submission.cooler_count = None
    submission.declared_seal_numbers = ""
    submission.special_instructions = ""
    submission.save(
        update_fields=["carrier", "cooler_count", "declared_seal_numbers", "special_instructions"]
    )
    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    fragment_plan = dialog.get_by_role("region", name="Collection plan")
    direct = page.context.new_page()
    direct.goto(reverse("field:collect-sample", args=[sample.submission_id, sample.pk]))
    expect(direct.get_by_role("heading", name="Record collection", level=1)).to_be_visible()
    for browser, plan in (
        (page, fragment_plan),
        (direct, direct.get_by_role("region", name="Collection plan")),
    ):
        for label, value in (
            ("Matrix", "Water"),
            ("Sample source", "Not stated"),
            ("Sample type", "Field duplicate"),
            ("Collection type", "Grab"),
            ("Planned collection date", "Not stated"),
            ("Shipment instructions", "Not stated"),
            ("Planned carrier / tracking", "Not stated"),
            ("Declared coolers / packages", "Not stated"),
            ("Declared custody seal numbers", "Not stated"),
        ):
            fact = plan.locator("dl > div").filter(has=browser.get_by_text(label, exact=True))
            expect(fact.locator("dd")).to_have_text(value)


def test_retry_saved_collection_from_the_same_form(page, demo, planned_sample):
    open_planned_samples(page, demo)
    dialog = open_collection(page, planned_sample)
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    field(dialog, "Collection location").fill("Synthetic station")
    save_collection_on_device(dialog)
    delivery_id = dialog.locator('input[name="delivery_id"]').input_value()
    send = dialog.get_by_role("button", name="Send saved collection", exact=True)
    page.route("**/collect/", lambda route: route.abort(), times=1)
    send.click()
    expect(dialog).to_contain_text("Your confirmation did not arrive.")
    send.click()
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    assert str(FieldCollectionDelivery.objects.get().delivery_id) == delivery_id
    wait_for_local_collection_count(page, 0)


def test_recovery_confirms_a_saved_copy_of_an_accepted_send(
    page: Page, playwright: Playwright, demo: Lab, planned_sample: SubmissionSample
):
    sample = planned_sample
    submission = sample.submission
    revision = submission.revision
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    status_url = reverse("field:collection-status")
    location = "Synthetic site with intermittent service"

    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    field(dialog, "Collection location").fill(location)
    delivery_id = dialog.locator('input[name="delivery_id"]').input_value()

    sent = []
    context = page.context
    # Use a separate request context so the real server sends its confirmation
    # and message cookie without either reaching the browser.
    server = playwright.request.new_context(storage_state=context.storage_state())

    def lose_confirmation(route: Route):
        response = server.fetch(route.request, max_redirects=0)
        sent.append((route.request.post_data, response.status))
        route.abort()

    try:
        page.route(f"**{collect_url}", lose_confirmation, times=1)
        dialog.get_by_role("button", name="Record collection", exact=True).click()
        expect(dialog.get_by_text("Your confirmation did not arrive.", exact=False)).to_be_visible()
    finally:
        server.dispose()

    [(first_payload, first_status)] = sent
    assert first_status == 204
    sample.refresh_from_db()
    assert sample.collected_at == datetime(2025, 1, 15, 15, 45, tzinfo=UTC)
    assert sample.collection_location == location

    context.set_offline(True)
    # Saving the retry copy leaves the lost delivery confirmation outstanding.
    dialog.get_by_role("button", name="Save on this device", exact=True).click()
    wait_for_local_collection_count(page, 1)
    expect(dialog.get_by_text("Delivery is unconfirmed.", exact=False)).to_be_visible()
    page.close()

    context.set_offline(False)
    reopened = context.new_page()
    with reopened.expect_response(lambda response: response.url.endswith(status_url)) as check:
        reopened.goto(reverse("field:device"))

    response = check.value
    assert response.ok
    [entry] = response.request.post_data_json["entries"]
    assert entry["delivery_id"] == delivery_id
    assert entry["expected_revision"] == str(revision)
    first_fields = parse_qs(first_payload, keep_blank_values=True)
    assert entry["fields"] == {
        name: first_fields[name][0]
        for name in (
            "delivery_id",
            "expected_revision",
            "time_zone",
            "collected_at",
            "collector_name",
            "collection_location",
        )
    }
    assert [result["state"] for result in response.json()["entries"]] == ["recorded"]
    saved = reopened.get_by_role("region", name="Saved collections")
    expect(saved).to_contain_text(
        "The laboratory confirmed a collection. The confirmed copy was removed from this device."
    )
    expect(saved.get_by_role("link", name=sample.client_sample_id)).to_have_count(0)
    expect(saved.get_by_role("button", name="Print saved collection")).to_have_count(0)
    wait_for_local_collection_count(reopened, 0)

    submission.refresh_from_db()
    assert submission.revision == revision + 1
    delivery = FieldCollectionDelivery.objects.get()
    assert str(delivery.delivery_id) == delivery_id
    assert delivery.event == AuditEvent.objects.get(
        action="submission.sample_collected", object_id=str(submission.pk)
    )


@pytest.mark.parametrize(
    "action", ["Save on this device", "Print saved collection"], ids=["save", "print"]
)
def test_stale_tab_cannot_use_an_outdated_saved_collection(
    page: Page, demo: Lab, planned_sample: SubmissionSample, action: str
):
    sample = planned_sample
    open_planned_samples(page, demo)
    first = open_collection(page, sample)
    field(first, "Collection location").fill("Synthetic original location")
    save_collection_on_device(first)

    second_tab = page.context.new_page()
    second_tab.goto(reverse("field:planned-samples"))
    second = open_collection(second_tab, sample)
    expect(field(second, "Collection location")).to_have_value("Synthetic original location")
    expect(second.get_by_role("button", name="Save on this device")).to_be_enabled()

    latest_location = "Synthetic location saved in the first tab"
    field(first, "Collection location").fill(latest_location)
    expect(first.get_by_text("Changes have not been saved to this device.")).to_be_visible()
    save_collection_on_device(first)
    expect(first.get_by_role("button", name="Save on this device")).to_be_enabled()

    competing_location = "Synthetic location entered in the stale tab"
    field(second, "Collection location").fill(competing_location)
    expect(second.get_by_text("Changes have not been saved to this device.")).to_be_visible()
    second_tab.evaluate("() => { window.print = () => { window.printInvoked = true; }; }")
    second.get_by_role("button", name=action, exact=True).click()
    expect(
        second.get_by_text(
            "The saved collection changed in another tab. Reopen this form to review it.",
            exact=True,
        )
    ).to_be_visible()
    expect(field(second, "Collection location")).to_have_value(competing_location)
    expect(second.get_by_role("button", name="Save on this device")).to_be_disabled()
    expect(second.get_by_role("button", name="Send saved collection")).to_be_disabled()
    assert not second_tab.evaluate("Boolean(window.printInvoked)")

    status_url = reverse("field:collection-status")
    with page.expect_response(lambda response: response.url.endswith(status_url)) as check:
        page.goto(reverse("field:device"))
    # A readiness check for an unsent collection carries its identifiers only.
    [entry] = check.value.request.post_data_json["entries"]
    assert set(entry) == {"submission_id", "sample_id", "expected_revision", "delivery_id"}
    saved = page.get_by_role("region", name="Saved collections")
    saved.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    expect(field(first, "Collection location")).to_have_value(latest_location)
    wait_for_local_collection_count(page, 1)
    sample.refresh_from_db()
    assert sample.collected_at is None
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.parametrize("surface", ["page", "dialog", "native"])
def test_online_collection_remains_available_when_site_storage_is_blocked(
    page: Page, demo: Lab, planned_sample: SubmissionSample, surface: str
):
    page.add_init_script(
        """indexedDB.open = () => {
            throw new DOMException('Site storage is blocked.', 'SecurityError');
        };"""
    )
    open_planned_samples(page, demo)
    collect_url = reverse(
        "field:collect-sample", args=[planned_sample.submission_id, planned_sample.pk]
    )
    if surface == "dialog":
        form = open_collection(page, planned_sample)
    else:
        if surface == "native":
            page.route("**/htmx.min.js", lambda route: route.abort())
        page.goto(collect_url)
        form = page
    expect(
        form.get_by_text(
            "Browser storage is unavailable. Check that this browser allows site storage.",
            exact=True,
        )
    ).to_be_visible()
    expect(form.get_by_role("button", name="Save on this device")).to_be_disabled()

    pick(field(form, "Collection time zone"), "America/Phoenix")
    field(form, "Collected at").fill("2025-01-15T08:45")
    dispatch = datetime(2026, 1, 15, 16, 45, 37, 123000, tzinfo=UTC)
    page.clock.set_fixed_time(dispatch)
    with page.expect_request(
        lambda request: request.method == "POST" and request.url.endswith(collect_url)
    ) as attempted:
        form.get_by_role("button", name="Record collection", exact=True).click()
    assert_request_clock(parse_qs(attempted.value.post_data), dispatch)
    assert (attempted.value.headers.get("x-vr-form") == "1") == (surface != "native")
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    planned_sample.refresh_from_db()
    assert planned_sample.collected_at == datetime(2025, 1, 15, 15, 45, tzinfo=UTC)
    event = FieldCollectionDelivery.objects.get().event
    assert event.after["sample_id"] == planned_sample.pk
    assert datetime.fromisoformat(event.after["delivery_clock"]["device_sent_at"]) == dispatch


def open_legacy_validation(page: Page, demo: Lab, sample: SubmissionSample):
    collect_url = reverse("field:collect-sample", args=[sample.submission_id, sample.pk])
    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    field(dialog, "Collected at").fill("2025-01-15T08:45")

    def submit_from_a_legacy_form(route: Route):
        # An already open form can send an invalid entry without a scope or identifier.
        data = parse_qs(route.request.post_data, keep_blank_values=True)
        del data["delivery_id"], data["field_scope"]
        data["collection_location"] = [""]
        headers = route.request.headers
        headers.pop("x-field-collection-scope", None)
        route.continue_(post_data=urlencode(data, doseq=True), headers=headers)

    page.route(f"**{collect_url}", submit_from_a_legacy_form, times=1)
    submit = dialog.get_by_role("button", name="Record collection", exact=True)
    submit.click()
    expect(dialog.get_by_text("This field is required.", exact=True)).to_be_visible()
    expect(dialog.locator('input[name="delivery_id"]')).to_have_count(0)
    expect(dialog.get_by_role("button", name="Save on this device")).to_be_hidden()
    return dialog


def test_legacy_collection_can_be_corrected_in_the_browser_after_validation(
    page: Page, demo: Lab, planned_sample: SubmissionSample
):
    sample = planned_sample
    dialog = open_legacy_validation(page, demo, sample)
    collect_url = reverse("field:collect-sample", args=[sample.submission_id, sample.pk])
    submit = dialog.get_by_role("button", name="Record collection", exact=True)
    location = "Synthetic location supplied after validation"
    field(dialog, "Collection location").fill(location)
    with page.expect_request(
        lambda request: request.method == "POST" and request.url.endswith(collect_url)
    ) as corrected:
        submit.click()
    assert corrected.value.headers["hx-request"] == "true"
    assert "x-field-collection-scope" not in corrected.value.headers
    assert "delivery_id" not in parse_qs(corrected.value.post_data)
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    sample.refresh_from_db()
    assert sample.collection_location == location
    assert sample.collected_at == datetime(2025, 1, 15, 15, 45, tzinfo=UTC)


def _saved_rows(page: Page):
    return page.evaluate(
        """() => new Promise((resolve, reject) => {
            const opening = indexedDB.open('vr-field-collections');
            opening.onerror = () => reject(opening.error);
            opening.onsuccess = () => {
                const db = opening.result;
                const read = db.transaction('drafts').objectStore('drafts').getAll();
                read.onerror = () => reject(read.error);
                read.onsuccess = () => resolve(read.result);
                db.close();
            };
        })"""
    )


def _store_saved_row(page: Page, row):
    page.evaluate(
        """row => new Promise((resolve, reject) => {
            const opening = indexedDB.open('vr-field-collections');
            opening.onerror = () => reject(opening.error);
            opening.onsuccess = () => {
                const db = opening.result;
                const write = db.transaction('drafts', 'readwrite');
                write.onerror = () => reject(write.error);
                write.oncomplete = () => resolve();
                write.objectStore('drafts').put(row);
                db.close();
            };
        })""",
        arg=row,
    )


def _open_saved_ready_collection(page: Page, demo: Lab, sample: SubmissionSample):
    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    field(dialog, "Collection location").fill("Synthetic saved collection location")
    dialog.get_by_role("button", name="Mark ready to send", exact=True).click()
    expect(dialog.get_by_text("Ready to send. Saved on this device.", exact=False)).to_be_visible()
    page.goto(reverse("field:device"))
    saved = page.get_by_role("region", name="Saved collections")
    send = saved.get_by_role("button", name=f"Send collection for {sample.client_sample_id}")
    expect(send).to_be_enabled()
    return saved, send


@pytest.mark.parametrize("acknowledgment", ["lost", "wrong identifier"])
def test_direct_send_recovers_only_from_matching_laboratory_confirmation(
    page: Page,
    playwright: Playwright,
    demo: Lab,
    planned_sample: SubmissionSample,
    acknowledgment: str,
):
    sample = planned_sample
    submission = sample.submission
    revision = submission.revision
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    status_url = reverse("field:collection-status")
    saved, send = _open_saved_ready_collection(page, demo, sample)
    [before] = _saved_rows(page)
    delivery_id = before["delivery_id"]

    posts = []
    page.context.on(
        "request",
        lambda request: (
            posts.append(request)
            if request.method == "POST" and request.url.endswith(collect_url)
            else None
        ),
    )

    # Keep reconciliation unavailable until the user opens Field device again.
    def hold_confirmation(route: Route):
        if any("fields" in entry for entry in route.request.post_data_json["entries"]):
            route.fulfill(status=503)
        else:
            route.continue_()

    page.route(f"**{status_url}", hold_confirmation)
    context = page.context
    server = playwright.request.new_context(storage_state=context.storage_state())

    def interrupt_acknowledgment(route: Route):
        response = server.fetch(route.request, max_redirects=0)
        assert response.status == 204
        assert response.headers["x-field-collection-recorded"] == delivery_id
        if acknowledgment == "lost":
            route.abort()
        else:
            route.fulfill(status=204, headers={"x-field-collection-recorded": str(uuid4())})

    try:
        page.route(f"**{collect_url}", interrupt_acknowledgment, times=1)
        send.click()
        expect(saved).to_contain_text("Delivery is unconfirmed.")
    finally:
        server.dispose()
    [pending] = _saved_rows(page)
    assert pending["fields"] == before["fields"]
    assert len(posts) == 1
    page.close()

    reopened = context.new_page()
    with reopened.expect_response(
        lambda response: (
            response.url.endswith(status_url)
            and any("fields" in entry for entry in response.request.post_data_json["entries"])
        )
    ) as checked:
        reopened.goto(reverse("field:device"))
    [entry] = checked.value.request.post_data_json["entries"]
    assert entry["fields"] == before["fields"]
    [confirmed] = checked.value.json()["entries"]
    assert confirmed["delivery_id"] == delivery_id
    assert confirmed["state"] == "recorded"
    expect(reopened.get_by_role("region", name="Saved collections")).to_contain_text(
        "The laboratory confirmed a collection. The confirmed copy was removed from this device."
    )
    wait_for_local_collection_count(reopened, 0)
    assert len(posts) == 1
    submission.refresh_from_db()
    assert submission.revision == revision + 1
    delivery = FieldCollectionDelivery.objects.get()
    assert str(delivery.delivery_id) == delivery_id
    assert delivery.event == AuditEvent.objects.get(
        action="submission.sample_collected", object_id=str(submission.pk)
    )


def test_direct_send_retries_an_unreceived_collection_only_when_requested(
    page: Page, demo: Lab, planned_sample: SubmissionSample
):
    sample = planned_sample
    collect_url = reverse("field:collect-sample", args=[sample.submission_id, sample.pk])
    status_url = reverse("field:collection-status")
    saved, send = _open_saved_ready_collection(page, demo, sample)
    [before] = _saved_rows(page)

    page.route(f"**{collect_url}", lambda route: route.abort(), times=1)
    with page.expect_request(
        lambda request: request.method == "POST" and request.url.endswith(collect_url)
    ) as interrupted:
        send.click()
    expect(saved).to_contain_text("Delivery is unconfirmed.")
    wait_for_local_collection_count(page, 1)
    assert not FieldCollectionDelivery.objects.exists()

    with page.expect_response(lambda response: response.url.endswith(status_url)) as reopened:
        page.reload()
    [entry] = reopened.value.request.post_data_json["entries"]
    assert set(entry) == {"submission_id", "sample_id", "expected_revision", "delivery_id"}
    assert entry["delivery_id"] == before["delivery_id"]
    retry = saved.get_by_role("button", name=f"Retry send collection for {sample.client_sample_id}")
    expect(retry).to_be_enabled()
    assert not FieldCollectionDelivery.objects.exists()

    with page.expect_response(lambda response: response.url.endswith(collect_url)) as sent:
        retry.click()
    assert sent.value.status == 204
    assert sent.value.headers["x-field-collection-recorded"] == before["delivery_id"]
    payload = parse_qs(sent.value.request.post_data, keep_blank_values=True)
    original_payload = parse_qs(interrupted.value.post_data, keep_blank_values=True)
    for name in before["fields"]:
        assert payload[name] == original_payload[name]
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    wait_for_local_collection_count(page, 0)
    assert str(FieldCollectionDelivery.objects.get().delivery_id) == before["delivery_id"]


@pytest.mark.parametrize("change", ["local draft", "shipment revision", "removed sample"])
def test_direct_send_refuses_a_copy_that_changes_after_the_list_check(
    page: Page, demo: Lab, planned_sample: SubmissionSample, change: str
):
    sample = planned_sample
    submission = sample.submission
    status_url = reverse("field:collection-status")
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    saved, send = _open_saved_ready_collection(page, demo, sample)
    [expected] = _saved_rows(page)
    posts = []
    page.on(
        "request",
        lambda request: (
            posts.append(request)
            if request.method == "POST" and request.url.endswith(collect_url)
            else None
        ),
    )

    def change_before_preflight_reply(route: Route):
        if change == "local draft":
            expected["fields"]["collection_location"] = "Synthetic correction in another tab"
            expected["version"] = str(uuid4())
            expected["readyToSend"] = False
            _store_saved_row(page, expected)
        elif change == "shipment revision":
            submissions.update_submission(
                actor=submission.created_by,
                submission_id=submission.pk,
                expected_revision=submission.revision,
                project=submission.project,
                quote=submission.quote,
                special_instructions="Use the newly marked access point.",
            )
        else:
            submissions.delete_sample(
                actor=submission.created_by,
                submission_id=submission.pk,
                expected_revision=submission.revision,
                sample_id=sample.pk,
            )
        route.continue_()

    page.route(f"**{status_url}", change_before_preflight_reply, times=1)
    with page.expect_response(lambda response: response.url.endswith(status_url)) as checked:
        send.click()
    [result] = checked.value.json()["entries"]
    assert (
        result["state"]
        == {"local draft": "open", "shipment revision": "stale", "removed sample": "blocked"}[
            change
        ]
    )
    if change == "shipment revision":
        expect(saved).to_contain_text("The draft changed after this collection was saved.")
    elif change == "removed sample":
        expect(saved).to_contain_text("This saved collection cannot be sent.")
    expect(send).to_have_count(0)
    assert _saved_rows(page) == [expected]
    assert posts == []
    assert not FieldCollectionDelivery.objects.exists()


def test_direct_send_preserves_observations_when_the_server_refuses_the_post(
    page: Page, demo: Lab, planned_sample: SubmissionSample
):
    sample = planned_sample
    submission = sample.submission
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    saved, send = _open_saved_ready_collection(page, demo, sample)
    [before] = _saved_rows(page)

    def revise_after_preflight(route: Route):
        submissions.update_submission(
            actor=submission.created_by,
            submission_id=submission.pk,
            expected_revision=submission.revision,
            project=submission.project,
            quote=submission.quote,
            special_instructions="Use the newly marked access point.",
        )
        route.continue_()

    page.route(f"**{collect_url}", revise_after_preflight, times=1)
    with page.expect_response(lambda response: response.url.endswith(collect_url)) as rejected:
        send.click()
    assert rejected.value.status == 422
    expect(saved).to_contain_text("The draft changed after this collection was saved.")
    expect(send).to_have_count(0)
    [after] = _saved_rows(page)
    assert after["fields"] == before["fields"]
    assert after["delivery_id"] == before["delivery_id"]
    saved.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    expect(field(dialog, "Collection location")).to_have_value(
        before["fields"]["collection_location"]
    )
    expect(dialog.get_by_role("button", name="Send saved collection")).to_be_disabled()
    assert not FieldCollectionDelivery.objects.exists()


def test_recover_when_the_server_disagrees_with_a_saved_occurrence(
    page: Page, demo: Lab, planned_sample: SubmissionSample
):
    sample = planned_sample
    collect_url = reverse("field:collect-sample", args=[sample.submission_id, sample.pk])
    location = "Synthetic location at the marked gate"
    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    pick(field(dialog, "Collection time zone"), "America/Los_Angeles")
    field(dialog, "Collected at").fill("2025-01-15T08:45:37.123456")
    field(dialog, "Collection location").fill(location)
    save_collection_on_device(dialog)
    dialog.get_by_role("button", name="Close form", exact=True).click()

    # An earlier form could retain its selected instant after the wall time changed.
    [saved] = _saved_rows(page)
    stale_choice = "America/Los_Angeles 2025-01-15T16:45:37.123457+00:00"
    saved["fields"]["collected_at_occurrence"] = stale_choice
    _store_saved_row(page, saved)
    page.goto(reverse("field:device"))
    recovery = page.get_by_role("region", name="Saved collections")
    recovery.get_by_text("View saved details", exact=True).click()
    expect(
        recovery.get_by_text(f"Review saved choice ({stale_choice})", exact=True)
    ).to_be_visible()
    recovery.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    send = dialog.get_by_role("button", name="Send saved collection", exact=True)
    with page.expect_request(
        lambda request: request.method == "POST" and request.url.endswith(collect_url)
    ) as first:
        send.click()
    assert parse_qs(first.value.post_data)["collected_at_occurrence"] == [stale_choice]
    expect(
        dialog.get_by_text(
            "The selected occurrence no longer matches this local time.", exact=False
        )
    ).to_be_visible()
    collected = field(dialog, "Collected at")
    expect(collected).to_have_value("2025-01-15 08:45:37.123456")
    expect(field(dialog, "Collection location")).to_have_value(location)
    assert not FieldCollectionDelivery.objects.exists()

    # The corrected form omits the stale choice. Its site time is 456 microseconds ahead.
    page.clock.set_fixed_time(datetime(2025, 1, 15, 16, 45, 37, 123000, tzinfo=UTC))
    save = dialog.get_by_role("button", name="Save on this device", exact=True)
    expect(save).to_be_enabled()
    before = _saved_rows(page)
    assert [row["fields"] for row in before] == [saved["fields"]]
    save.click()
    expect(
        dialog.get_by_text("This time cannot be in the future according to this device’s clock.")
    ).to_be_visible()
    expect(collected).to_be_focused()
    assert _saved_rows(page) == before

    with page.expect_request(
        lambda request: request.method == "POST" and request.url.endswith(collect_url)
    ) as corrected:
        send.click()
    payload = parse_qs(corrected.value.post_data)
    assert "collected_at_occurrence" not in payload
    assert payload["delivery_id"] == [saved["delivery_id"]]
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    wait_for_local_collection_count(page, 0)
    sample.refresh_from_db()
    assert sample.collected_at == datetime(2025, 1, 15, 16, 45, 37, 123456, tzinfo=UTC)


@pytest.mark.parametrize(
    ("route_name", "seal_count"),
    [("field:planned-samples", 2), ("field:device", 9), ("field:device", 34)],
    ids=["changed-plan", "closed-draft-dense", "closed-draft-oversized"],
)
def test_print_recovered_collection_from_saved_list(
    page: Page,
    demo: Lab,
    planned_sample: SubmissionSample,
    tmp_path,
    route_name: str,
    seal_count: int,
):
    sample = planned_sample
    submission = sample.submission
    close_draft = route_name == "field:device"
    if close_draft:
        sample.client_sample_id = "S" * 120
        submission.coc_reference = "C" * 120
        submission.number = "N" * 20
    sample_id = sample.client_sample_id
    seals = ["0007-A", "<B&08>", *(f"{index:02d}-SYNTHETIC" for index in range(2, seal_count))]
    original_shipment = {
        "carrier": "W" * 160 if close_draft else "Synthetic Parcel / REF-0004",
        "cooler_count": 4,
        "declared_seal_numbers": "\n".join(seals),
        "special_instructions": "Call the North gate.\nUse the <east> locker.",
    }
    for field_name, value in original_shipment.items():
        setattr(submission, field_name, value)
    submission.save(update_fields=["number", "coc_reference", *original_shipment])
    original_notes = "Record the original access point at the <North> gate."
    sample.planned_collection_on = date(2025, 1, 14)
    sample.field_notes = original_notes
    sample.source_type = Sample.Source.SURFACE_WATER
    sample.sample_type = Sample.SampleType.FIELD_DUPLICATE
    sample.save(
        update_fields=[
            "client_sample_id",
            "field_notes",
            "source_type",
            "sample_type",
            "planned_collection_on",
        ]
    )
    sample.containers.filter(description="250 mL HDPE").update(quantity=2)
    original_revision = submission.revision
    code_prefix = f"PLN-{submission.pk}-{sample.pk}"
    original_codes = [f"{code_prefix}-{number:02d}" for number in range(1, 4)]
    tests = list(sample.tests.select_related("analyte", "method"))
    test_labels = [requested_test_label(test) for test in tests]
    saved_location = "Synthetic sample location by the North gate"
    saved_collector = "Example field collector"
    page.add_init_script("window.print = () => { document.body.dataset.printInvoked = 'yes'; }")
    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    field(dialog, "Collection location").fill(saved_location)
    field(dialog, "Collector").fill(saved_collector)
    save_collection_on_device(dialog)
    [before] = _saved_rows(page)
    assert before["identity"]["plan"]["shipment"] == original_shipment
    assert [row["bottle_codes"] for row in before["identity"]["plan"]["containers"]] == [
        original_codes[:2],
        original_codes[2:],
    ]
    metadata = {
        name: before[name]
        for name in ("submission_id", "sample_id", "expected_revision", "delivery_id")
    }

    revised_date = date(2025, 1, 18)
    revised_instructions = "Use the South gate instead."
    revised_id = "TC-OF001-REVISED"
    revised_notes = "Use the new access point at the South gate."
    revised_container = "500 mL glass"
    revised_carrier = "Synthetic Freight / REF-0009"
    revised_seals = "0099-Z"
    submission = submissions.update_submission(
        actor=submission.created_by,
        submission_id=submission.pk,
        expected_revision=submission.revision,
        project=submission.project,
        quote=submission.quote,
        special_instructions=revised_instructions,
        carrier=revised_carrier,
        cooler_count=9,
        declared_seal_numbers=revised_seals,
    )
    submissions.save_sample(
        actor=submission.created_by,
        submission_id=submission.pk,
        expected_revision=submission.revision,
        sample_id=sample.pk,
        tests=tests[:1],
        containers=[{"description": revised_container, "preservation": "", "quantity": 4}],
        client_sample_id=revised_id,
        matrix=sample.matrix,
        source_type=Sample.Source.GROUNDWATER,
        sample_type=Sample.SampleType.SAMPLE,
        collection_type="grab",
        field_notes=revised_notes,
        planned_collection_on=revised_date,
    )
    submission.refresh_from_db()
    revised_revision = submission.revision
    if close_draft:
        submission = submissions.submit_submission(
            actor=submission.created_by,
            submission_id=submission.pk,
            expected_revision=submission.revision,
        )
    expected_status, expected_revision = submission.status, submission.revision
    events = AuditEvent.objects.filter(
        object_id=str(submission.pk), action__startswith="submission."
    )
    original_events = set(events.values_list("pk", flat=True))

    status_url = reverse("field:collection-status")
    with page.expect_response(lambda response: response.url.endswith(status_url)) as initial:
        page.goto(reverse(route_name))
    assert initial.value.request.post_data_json == {"entries": [metadata]}
    saved = page.get_by_role("region", name="Saved collections")
    print_button = saved.get_by_role("button", name=f"Print saved collection for {revised_id}")
    expect(print_button).to_be_enabled()
    saved_link = saved.get_by_role("link", name=revised_id, exact=True)
    if close_draft:
        expect(saved_link).to_have_count(0)
        restriction = "This saved collection cannot be sent."
    else:
        expect(saved_link).to_be_visible()
        restriction = "The draft changed after this collection was saved."
    expect(saved).to_contain_text(restriction)

    requests = []
    page.on("request", lambda request: requests.append(request))
    with page.expect_response(lambda response: response.url.endswith(status_url)) as check:
        print_button.press("Enter")
    assert check.value.ok
    expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
    expect(page.get_by_role("dialog", name="Record collection")).to_have_count(0)

    sheet = page.locator("[data-field-print-sheet]")
    expect(sheet).to_have_count(1)
    pdf = tmp_path / "recovered-collection.pdf"
    # Let Chromium switch to print media and return to screen media before afterprint.
    page.pdf(
        path=pdf,
        format="A4" if close_draft else "Letter",
        margin=dict.fromkeys(("top", "bottom", "left", "right"), "0.5in"),
    )
    expect(sheet).to_have_count(0)
    expect(print_button).to_be_focused()
    if not close_draft:
        with page.expect_response(lambda response: response.url.endswith(status_url)):
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(print_button).to_be_focused()

    pages = _printed_handover_pages(
        pdf, sample=sample_id, submission=submission.number, coc=submission.coc_reference
    )
    printed = "".join(pages[:-1])
    assert "plannedbottlelabelcodes" in printed.lower()
    assert f"DRAFTREVISION{original_revision}" in printed.upper()
    assert f"DRAFTREVISION{revised_revision}" not in printed.upper()
    assert re.sub(r"\s+", "", restriction) in pages[-1]
    assert "Declaredcoolers/packages4" in printed
    assert "Declaredcoolers/packages4" in pages[-1]
    reference = "See Shipment declarations on the matching saved field collection."
    for label, value in (
        ("Planned carrier / tracking", original_shipment["carrier"]),
        ("Declared custody seal numbers", original_shipment["declared_seal_numbers"]),
    ):
        full = re.sub(r"\s+", "", f"{label} {value}")
        reference_text = re.sub(r"\s+", "", f"{label} {reference}")
        assert full in printed
        if seal_count == 34 and label == "Declared custody seal numbers":
            assert reference_text in pages[-1]
        else:
            assert full in pages[-1] or (close_draft and reference_text in pages[-1])
    for value in (
        "Saved field collection",
        restriction,
        "Sample source Surface water",
        "Sample type Field duplicate",
        *test_labels,
        "250 mL HDPE",
        "HNO3 to pH < 2",
        *original_codes,
        original_notes,
        f"Planned collection date {sample.planned_collection_on.isoformat()}",
        original_shipment["special_instructions"],
        saved_collector,
        saved_location,
        "America/Phoenix",
        "Collected at 2025-01-15 08:45",
    ):
        assert re.sub(r"\s+", "", value) in printed
    for value in (
        revised_id,
        revised_notes,
        revised_date.isoformat(),
        revised_instructions,
        revised_container,
        f"{code_prefix}-04",
        revised_carrier,
        "Declared coolers / packages 9",
        revised_seals,
        "Sample source Groundwater",
        "Print saved collection",
        "Discard saved collection",
    ):
        assert re.sub(r"\s+", "", value) not in "".join(pages)

    expect(saved.get_by_role("button", name="Discard saved collection")).to_be_visible()
    assert _saved_rows(page) == [before]
    for request in requests:
        if request.resource_type in {"fetch", "xhr", "document"}:
            assert (request.method, request.url) == ("POST", check.value.url)
            assert request.post_data_json == {"entries": [metadata]}

    sample.refresh_from_db()
    submission.refresh_from_db()
    assert sample.collected_at is None
    assert sample.collection_location != saved_location
    assert submission.status == expected_status
    assert submission.revision == expected_revision
    assert set(events.values_list("pk", flat=True)) == original_events
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.parametrize("change", ["revoked", "received"])
def test_recovered_print_checks_current_access(
    page: Page, demo: Lab, planned_sample: SubmissionSample, change: str
):
    sample = planned_sample
    submission = sample.submission
    page.add_init_script("window.print = () => { window.printInvoked = true; }")
    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    location = "Synthetic location from an open field browser"
    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    field(dialog, "Collection location").fill(location)
    save_collection_on_device(dialog)
    page.goto(reverse("field:device"))
    saved = page.get_by_role("region", name="Saved collections")
    print_button = saved.get_by_role(
        "button", name=f"Print saved collection for {sample.client_sample_id}"
    )
    expect(print_button).to_be_enabled()

    [before] = _saved_rows(page)
    registration = FieldDevice.objects.get(owner=submission.created_by)
    if change == "revoked":
        field_devices.revoke_device(
            actor=User.objects.get(username="demo_custodian"),
            pk=registration.pk,
            reason="Retired tablet.",
        )
    else:
        # Record a delivery after the list verified this copy, before the click verifies again.
        assert (
            field_devices.record_collection(
                actor=submission.created_by,
                browser_id=registration.browser_id,
                submission_id=submission.pk,
                sample_id=sample.pk,
                expected_revision=submission.revision,
                delivery_id=before["delivery_id"],
                collected_at=datetime(2025, 1, 15, 15, 45, tzinfo=UTC),
                time_zone="America/Phoenix",
                collector_name=sample.collector_name,
                collection_location=location,
            )
            == "recorded"
        )

    status_url = reverse("field:collection-status")
    with page.expect_response(lambda response: response.url.endswith(status_url)) as check:
        print_button.click()
    [entry] = check.value.request.post_data_json["entries"]
    assert set(entry) == {"submission_id", "sample_id", "expected_revision", "delivery_id"}
    expect(print_button).to_be_hidden()

    if change == "revoked":
        assert check.value.status == 403
        assert check.value.json()["state"] == "registration-revoked"
        expect(saved).to_contain_text("This browser registration was revoked.")
        expect(saved.get_by_text("View saved details", exact=True)).to_be_hidden()
        wait_for_local_collection_count(page, 0)
        assert not FieldCollectionDelivery.objects.exists()
    else:
        assert check.value.ok
        [result] = check.value.json()["entries"]
        assert not result["can_print_saved"]
        expect(saved).to_contain_text("This saved collection is unavailable for printing.")
        assert _saved_rows(page) == [before]
        assert FieldCollectionDelivery.objects.count() == 1
    assert not page.evaluate("Boolean(window.printInvoked)")


def test_recovered_print_refuses_a_copy_changed_during_the_check(
    page: Page, demo: Lab, planned_sample: SubmissionSample
):
    sample = planned_sample
    page.add_init_script("window.print = () => { window.printInvoked = true; }")
    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    original_location = "Synthetic original location"
    field(dialog, "Collection location").fill(original_location)
    save_collection_on_device(dialog)
    page.goto(reverse("field:device"))
    saved = page.get_by_role("region", name="Saved collections")
    print_button = saved.get_by_role(
        "button", name=f"Print saved collection for {sample.client_sample_id}"
    )
    expect(print_button).to_be_enabled()
    [edited] = _saved_rows(page)
    revised_location = "Synthetic location corrected in another tab"
    edited["fields"]["collection_location"] = revised_location
    edited["version"] = "1-2-3-4"

    def edit_while_checking(route: Route):
        _store_saved_row(page, edited)
        route.continue_()

    status_url = reverse("field:collection-status")
    page.route(f"**{status_url}", edit_while_checking, times=1)
    with page.expect_response(lambda response: response.url.endswith(status_url)) as check:
        print_button.click()
    assert check.value.ok
    expect(saved).to_contain_text("The saved collection changed on this device.")
    assert not page.evaluate("Boolean(window.printInvoked)")

    page.reload()
    expect(print_button).to_be_enabled()
    saved.get_by_text("View saved details", exact=True).click()
    expect(saved.get_by_text(revised_location, exact=True)).to_be_visible()
    expect(saved.get_by_text(original_location, exact=True)).to_have_count(0)
    assert _saved_rows(page) == [edited]
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.parametrize("with_photo", [False, True])
def test_letter_collection_keeps_field_notes_before_handover(
    page: Page, demo: Lab, planned_sample: SubmissionSample, tmp_path: Path, with_photo: bool
):
    sample = planned_sample
    sample.containers.filter(description="250 mL HDPE").update(quantity=2)
    page.add_init_script("window.print = () => { document.body.dataset.printInvoked = 'yes'; }")
    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    page.context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    if with_photo:
        pick(field(dialog, "Photo shows"), "sampling_point")
        field(dialog, "Photo file").set_input_files(photo_file("site.png", "PNG", "green"))
        dialog.get_by_role("button", name="Save on this device", exact=True).click()
        expect(dialog.get_by_text("Collection and photo saved on this device.")).to_be_visible()
    else:
        save_collection_on_device(dialog)
    dialog.get_by_role("button", name="Print saved collection", exact=True).click()
    expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")

    pdf = tmp_path / "saved-field-collection.pdf"
    page.pdf(
        path=pdf, format="Letter", margin=dict.fromkeys(("top", "bottom", "left", "right"), "0.5in")
    )
    pages = _printed_handover_pages(
        pdf,
        sample=sample.client_sample_id,
        submission=sample.submission.number,
        coc=sample.submission.coc_reference,
    )
    assert len(pages) == 2
    assert f"DRAFTREVISION{sample.submission.revision}" in pages[0].upper()
    assert "FieldnotesNofieldnotes." in pages[0]
    subject = "Samplingpoint·Savedonthisdevice" if with_photo else "Nonesaved"
    assert "Collectionphoto" in pages[0] and subject in pages[0]


def test_print_saved_collection_offline(
    page: Page, demo: Lab, planned_sample: SubmissionSample, tmp_path
):
    sample = planned_sample
    sample.source_type = Sample.Source.SURFACE_WATER
    sample.sample_type = Sample.SampleType.FIELD_DUPLICATE
    sample.collection_type = "composite"
    sample.planned_collection_on = None
    sample.client_sample_id = "S-" + "S" * 118
    sample.field_notes = "\n".join(
        ["Meet at the <North> gate.", "Bring the field log & site map."]
        + [f"Field log checkpoint {index:02d}." for index in range(1, 71)]
    )
    sample.save(
        update_fields=[
            "source_type",
            "sample_type",
            "collection_type",
            "client_sample_id",
            "field_notes",
            "planned_collection_on",
        ]
    )
    sample.containers.filter(description="250 mL HDPE").update(quantity=3)
    sample.containers.filter(description="1 L amber glass").update(preservation="")
    test_labels = [requested_test_label(test) for test in sample.tests.all()]
    submission = sample.submission
    submission.coc_reference = "COC-" + "C" * 116
    submission.carrier = ""
    submission.cooler_count = None
    submission.declared_seal_numbers = ""
    submission.special_instructions = ""
    submission.save(
        update_fields=[
            "coc_reference",
            "carrier",
            "cooler_count",
            "declared_seal_numbers",
            "special_instructions",
        ]
    )
    original_revision = submission.revision
    original_location = sample.collection_location
    events = AuditEvent.objects.filter(
        object_id=str(submission.pk), action__startswith="submission."
    )
    original_events = set(events.values_list("pk", flat=True))
    saved_location = "Synthetic <North> gate & culvert"
    collector = "Example composite sampler"

    # Let the production action prepare its sheet. Chromium's PDF renderer can then
    # capture the print media without needing to drive the native print dialog.
    page.add_init_script("window.print = () => { document.body.dataset.printInvoked = 'yes'; }")
    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    print_button = dialog.get_by_role("button", name="Print saved collection", exact=True)
    expect(print_button).to_be_hidden()

    page.context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    pick(field(dialog, "Collection time zone"), "America/Los_Angeles")
    field(dialog, "Collection started at").fill("2024-11-03T01:15")
    field(dialog, "Collector").fill(collector)
    location = field(dialog, "Collection location")
    location.fill(saved_location)
    expect(field(dialog, "Collected at")).to_have_value("")
    first_occurrence = dialog.get_by_role("group", name="Collection start occurrence").get_by_role(
        "radio", name=re.compile(r"First occurrence .*UTC-07:00")
    )
    expect(first_occurrence).to_be_visible()
    save_collection_on_device(dialog)
    [unfinished] = _saved_rows(page)
    assert "collection_started_at_occurrence" not in unfinished["fields"]

    first_occurrence.check()
    save_collection_on_device(dialog)
    expect(dialog.get_by_role("button", name="Save on this device", exact=True)).to_be_enabled()
    [before] = _saved_rows(page)
    assert before["identity"]["classification"] == {
        "matrix": "Water",
        "source": "Surface water",
        "sample_type": "Field duplicate",
        "collection_type": "Composite",
    }

    unsaved_location = "Unsaved correction to another gate"
    location.fill(unsaved_location)
    requests = []
    page.on("request", lambda request: requests.append(request))
    print_button.press("Enter")
    expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
    page.emulate_media(media="print")
    expect(page.get_by_role("heading", name="Saved field collection", exact=True)).to_be_visible()
    sheet = page.locator("[data-field-print-sheet]")
    handover = sheet.get_by_role("region", name=HANDOVER_TITLE)
    expect(handover.locator("input, textarea, [contenteditable]")).to_have_count(0)
    lines = handover.locator(".vr-field-print-line")
    expect(lines).to_have_count(14)
    assert lines.evaluate_all("""lines => lines.every(line => {
        const style = getComputedStyle(line);
        const writingSpace = line.classList.contains('vr-field-print-notes')
            ? getComputedStyle(line, '::after').height : style.paddingBottom;
        return parseFloat(style.borderBottomWidth) > 0 && parseFloat(writingSpace) >= 16;
    })""")
    notes = sheet.get_by_text(sample.field_notes, exact=True)
    assert notes.inner_text() == sample.field_notes
    containers = sheet.get_by_role("table", name="Declared containers")
    for description, quantity, preservation in (
        ("250 mL HDPE", "3", "HNO3 to pH < 2"),
        ("1 L amber glass", "1", "Preservative not stated"),
    ):
        row = containers.get_by_role("row").filter(has=page.get_by_text(description, exact=True))
        expect(row.get_by_role("cell", name=quantity, exact=True)).to_be_visible()
        expect(row.get_by_role("cell", name=preservation, exact=True)).to_be_visible()
    pdf = tmp_path / "saved-field-collection.pdf"
    page.pdf(
        path=pdf, format="Letter", margin=dict.fromkeys(("top", "bottom", "left", "right"), "0.5in")
    )
    pages = _printed_handover_pages(
        pdf,
        sample=sample.client_sample_id,
        submission=submission.number,
        coc=submission.coc_reference,
    )
    assert len(pages) > 2  # The long plan continues before the separately printable handover.
    printed = "".join(pages[:-1])
    for label in (
        "Planned carrier / tracking",
        "Declared coolers / packages",
        "Declared custody seal numbers",
    ):
        text = re.sub(r"\s+", "", f"{label} Not stated")
        assert text in printed
        assert text in pages[-1]
    for value in (
        "Saved field collection",
        "Matrix Water",
        "Sample source Surface water",
        "Sample type Field duplicate",
        "Collection type Composite",
        "Planned collection date Not stated",
        "Shipment instructions Not stated",
        *test_labels,
        "250 mL HDPE",
        "HNO3 to pH < 2",
        "1 L amber glass",
        "Preservative not stated",
        *sample.field_notes.splitlines(),
        collector,
        saved_location,
        "America/Los_Angeles",
        "Collection started at 2024-11-03 01:15",
        "Collection start occurrence UTC-07:00",
        "Collected at Not saved",
    ):
        assert re.sub(r"\s+", "", value) in printed
    for value in (
        unsaved_location,
        MISSING_CLASSIFICATION,
        MISSING_PLAN,
        MISSING_SHIPMENT,
        "Collected time occurrence",
        "Send saved collection",
        "Planned samples",
    ):
        assert re.sub(r"\s+", "", value) not in "".join(pages)

    page.emulate_media(media="screen")
    page.evaluate("window.dispatchEvent(new Event('afterprint'))")
    expect(page.get_by_role("heading", name="Saved field collection", exact=True)).to_be_hidden()
    expect(location).to_have_value(unsaved_location)
    expect(print_button).to_be_focused()
    assert _saved_rows(page) == [before]
    assert not [
        request for request in requests if request.resource_type in {"fetch", "xhr", "document"}
    ]

    page.context.set_offline(False)
    dialog.get_by_role("button", name="Discard saved collection", exact=True).click()
    with page.expect_event("framenavigated", predicate=lambda frame: frame == page.main_frame):
        dialog.get_by_role("button", name="Discard", exact=True).click()
    expect(page.get_by_role("heading", name="Record collection", level=1)).to_be_visible()
    expect(page.get_by_role("button", name="Print saved collection", exact=True)).to_be_hidden()
    wait_for_local_collection_count(page, 0)

    sample.refresh_from_db()
    submission.refresh_from_db()
    assert sample.collection_started_at is None
    assert sample.collected_at is None
    assert sample.collection_location == original_location
    assert submission.revision == original_revision
    assert set(events.values_list("pk", flat=True)) == original_events
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.parametrize(
    "format_saved",
    [
        "visit-plan",
        "shipment",
        "plan-without-shipment",
        "classification",
        "labels-only",
        "record-ids-only",
    ],
)
def test_legacy_print_retains_only_the_plan_details_originally_saved_after_a_local_edit(
    page: Page, demo: Lab, planned_sample: SubmissionSample, format_saved: str, tmp_path: Path
):
    sample = planned_sample
    submission = sample.submission
    submission.carrier = "Synthetic Parcel / LEGACY-0020"
    submission.cooler_count = 2
    submission.declared_seal_numbers = "0005-OLD"
    submission.save(update_fields=["carrier", "cooler_count", "declared_seal_numbers"])
    page.context.add_init_script(
        "window.print = () => { document.body.dataset.printInvoked = 'yes'; }"
    )
    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    collected_at = "2025-01-15 08:45"
    original_location = "Synthetic access point on the original plan"
    field(dialog, "Collected at").fill(collected_at)
    field(dialog, "Collection location").fill(original_location)
    save_collection_on_device(dialog)
    dialog.get_by_role("button", name="Close form", exact=True).click()

    [row] = _saved_rows(page)
    if format_saved == "record-ids-only":
        del row["identity"]
    elif format_saved in {"visit-plan", "shipment", "plan-without-shipment"}:
        for container in row["identity"]["plan"]["containers"]:
            del container["bottle_codes"]
        if format_saved != "visit-plan":
            del row["identity"]["plan"]["planned_collection_on"]
        if format_saved == "shipment":
            del row["identity"]["plan"]["shipment"]["special_instructions"]
        elif format_saved == "plan-without-shipment":
            del row["identity"]["plan"]["shipment"]
    else:
        del row["identity"]["plan"]
        if format_saved == "labels-only":
            del row["identity"]["classification"]
    _store_saved_row(page, row)

    if format_saved == "record-ids-only":
        # A list print has no open, same-revision plan to recover missing labels from.
        recovered = page.context.new_page()
        recovered.goto(reverse("field:device"))
        saved = recovered.get_by_role("region", name="Saved collections")
        print_button = saved.get_by_role(
            "button", name=f"Print saved collection for {sample.client_sample_id}"
        )
        print_button.click()
        expect(recovered.locator("body")).to_have_attribute("data-print-invoked", "yes")
        pdf = tmp_path / "legacy-field-collection.pdf"
        recovered.pdf(path=pdf, format="Letter")
        pages = _printed_handover_pages(
            pdf,
            sample=f"Record {sample.pk}",
            submission=f"Record {sample.submission_id}",
            coc="Not saved",
        )
        warning = "The original plan labels are unavailable."
        assert "".join(warning.split()) in pages[0]
        assert "".join(warning.split()) in pages[-1]
        for page_text in (pages[0], pages[-1]):
            assert "".join(MISSING_SHIPMENT.split()) in page_text
        assert sample.client_sample_id not in "".join(pages)
        assert _saved_rows(recovered) == [row]
        recovered.close()

    dialog = open_collection(page, sample)
    expect(field(dialog, "Collected at")).to_have_value(collected_at)
    expect(field(dialog, "Collection location")).to_have_value(original_location)
    location = "Synthetic location corrected on the device"
    field(dialog, "Collection location").fill(location)
    save_collection_on_device(dialog)
    [edited] = _saved_rows(page)

    dialog.get_by_role("button", name="Print saved collection", exact=True).click()
    expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
    page.emulate_media(media="print")
    sheet = page.locator("[data-field-print-sheet]")
    expect(sheet.get_by_text(LOCAL_COPY, exact=True)).to_have_count(2)
    has_shipment = format_saved in {"visit-plan", "shipment"}
    expect(sheet.get_by_text(MISSING_SHIPMENT, exact=True)).to_have_count(0 if has_shipment else 2)
    for value in (submission.carrier, submission.declared_seal_numbers):
        expect(sheet.get_by_text(value, exact=True)).to_have_count(2 if has_shipment else 0)
    for label, value in (
        ("Planned collection date", sample.planned_collection_on.isoformat()),
        ("Shipment instructions", submission.special_instructions),
    ):
        fact = sheet.locator("dl > div").filter(has=page.get_by_text(label, exact=True))
        expected = value if format_saved == "visit-plan" else "Unavailable in this copy"
        expect(fact.locator("dd")).to_have_text(expected)
    if format_saved in {"visit-plan", "shipment", "plan-without-shipment"}:
        expect(sheet.get_by_text(MISSING_PLAN, exact=True)).to_be_hidden()
        containers = sheet.get_by_role("table", name="Declared containers")
        for container in sample.containers.all():
            printed_row = containers.get_by_role("row").filter(has_text=container.description)
            expect(
                printed_row.get_by_role("cell", name="Unavailable in this copy", exact=True)
            ).to_be_visible()
        expect(containers.get_by_text(re.compile(r"PLN-\d"))).to_have_count(0)
        assert edited["identity"] == row["identity"]
    else:
        expect(sheet.get_by_text(MISSING_PLAN, exact=True)).to_be_visible()
        for test in sample.tests.all():
            expect(sheet.get_by_text(requested_test_label(test), exact=True)).to_have_count(0)
        for container in sample.containers.all():
            expect(sheet.get_by_text(container.description, exact=True)).to_have_count(0)
    if format_saved in {"visit-plan", "shipment", "plan-without-shipment", "classification"}:
        expect(sheet.get_by_text(MISSING_CLASSIFICATION, exact=True)).to_be_hidden()
        expect(sheet.get_by_text("Water", exact=True)).to_be_visible()
    else:
        expect(sheet.get_by_text(MISSING_CLASSIFICATION, exact=True)).to_be_visible()
        for label in ("Matrix", "Sample source", "Sample type", "Collection type"):
            expect(sheet.get_by_text(label, exact=True)).to_have_count(0)
    expect(sheet.get_by_text(sample.client_sample_id, exact=True)).to_have_count(2)
    expect(sheet.get_by_text(location, exact=True)).to_be_visible()
    expect(sheet.get_by_text(collected_at, exact=True)).to_be_visible()
    assert _saved_rows(page) == [edited]


def test_connected_print_checks_revocation(page: Page, demo: Lab, planned_sample: SubmissionSample):
    sample = planned_sample
    page.add_init_script("window.printCount = 0; window.print = () => { window.printCount++; }")
    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    field(dialog, "Collection location").fill("Synthetic site on a retired field browser")
    save_collection_on_device(dialog)
    print_button = dialog.get_by_role("button", name="Print saved collection", exact=True)
    expect(print_button).to_be_enabled()

    status_url = reverse("field:collection-status")
    with page.expect_response(lambda response: response.url.endswith(status_url)) as allowed:
        print_button.click()
    [entry] = allowed.value.request.post_data_json["entries"]
    assert set(entry) == {"submission_id", "sample_id", "expected_revision", "delivery_id"}
    assert allowed.value.ok
    page.wait_for_function("() => window.printCount === 1")
    page.evaluate("window.dispatchEvent(new Event('afterprint'))")

    registration = FieldDevice.objects.get(owner=sample.submission.created_by)
    field_devices.revoke_device(
        actor=User.objects.get(username="demo_custodian"),
        pk=registration.pk,
        reason="Retired tablet.",
    )

    # The original tab remains open and focused. The click itself must check the
    # registration before it can deliver any saved observations to the printer.
    with page.expect_response(lambda response: response.url.endswith(status_url)) as check:
        print_button.click()
    assert check.value.status == 403
    assert check.value.json()["state"] == "registration-revoked"
    assert check.value.request.post_data_json == {"entries": [entry]}
    expect(dialog).to_contain_text("This browser registration was revoked.")
    expect(print_button).to_be_hidden()
    assert page.evaluate("window.printCount") == 1
    wait_for_local_collection_count(page, 0)
    assert not FieldCollectionDelivery.objects.exists()
