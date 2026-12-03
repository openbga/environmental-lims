"""Browser recovery when confirmation, concurrent edits, or site storage intervene."""

from datetime import UTC, datetime
from urllib.parse import parse_qs, urlencode

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from helpers import field, pick
from playwright.sync_api import Locator, Page, Playwright, Route, expect
from test_field_collection import (
    open_planned_samples,
    save_collection_on_device,
    wait_for_local_collection_count,
)

from commercial.models import FieldCollectionDelivery, Submission, SubmissionSample
from core.models import AuditEvent

pytestmark = pytest.mark.django_db(transaction=True)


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
    save_collection_on_device(dialog)
    wait_for_local_collection_count(page, 1)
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
    wait_for_local_collection_count(reopened, 0)

    submission.refresh_from_db()
    assert submission.revision == revision + 1
    delivery = FieldCollectionDelivery.objects.get()
    assert str(delivery.delivery_id) == delivery_id
    assert delivery.event == AuditEvent.objects.get(
        action="submission.sample_collected", object_id=str(submission.pk)
    )


def test_stale_tab_cannot_overwrite_a_newer_saved_collection(
    page: Page, demo: Lab, planned_sample: SubmissionSample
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
    save_collection_on_device(first)
    expect(first.get_by_role("button", name="Save on this device")).to_be_enabled()

    competing_location = "Synthetic location entered in the stale tab"
    field(second, "Collection location").fill(competing_location)
    second.get_by_role("button", name="Save on this device").click()
    expect(
        second.get_by_text(
            "The saved collection changed in another tab. Reopen this form to review it.",
            exact=True,
        )
    ).to_be_visible()
    expect(field(second, "Collection location")).to_have_value(competing_location)
    expect(second.get_by_role("button", name="Save on this device")).to_be_disabled()
    expect(second.get_by_role("button", name="Send saved collection")).to_be_disabled()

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


def test_online_collection_remains_available_when_site_storage_is_blocked(
    page: Page, demo: Lab, planned_sample: SubmissionSample
):
    page.add_init_script(
        """indexedDB.open = () => {
            throw new DOMException('Site storage is blocked.', 'SecurityError');
        };"""
    )
    open_planned_samples(page, demo)
    dialog = open_collection(page, planned_sample)
    expect(
        dialog.get_by_text(
            "Browser storage is unavailable. Check that this browser allows site storage.",
            exact=True,
        )
    ).to_be_visible()
    expect(dialog.get_by_role("button", name="Save on this device")).to_be_disabled()

    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    dialog.get_by_role("button", name="Record collection", exact=True).click()
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    planned_sample.refresh_from_db()
    assert planned_sample.collected_at == datetime(2025, 1, 15, 15, 45, tzinfo=UTC)
    assert FieldCollectionDelivery.objects.get().event.after["sample_id"] == planned_sample.pk


def test_legacy_collection_can_be_corrected_in_the_browser_after_validation(
    page: Page, demo: Lab, planned_sample: SubmissionSample
):
    sample = planned_sample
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
