"""A client records an actual collection on the original portal draft from a field browser."""

import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from helpers import (
    field,
    local_input,
    make_user,
    pdf_text,
    pick,
    save_download,
    sign_in,
    sign_out,
)
from playwright.sync_api import Page, Playwright, Route, expect
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from accounts.models import User
from commercial import field_devices, submissions
from commercial.field_readings import TIME_FIELDS
from commercial.models import FieldCollectionDelivery, FieldDevice, Submission
from core.models import AuditEvent

pytestmark = pytest.mark.django_db(transaction=True)


def open_planned_samples(page: Page, demo: Lab):
    sign_in(page, "demo_client", demo.password)
    page.get_by_role("navigation", name="Portal").get_by_role("link", name="Submissions").click()
    page.get_by_role("link", name="Field device", exact=True).click()
    field(page, "Device name").fill("Creek crew tablet")
    page.get_by_role("button", name="Register this browser").click()
    expect(page.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    page.get_by_role("link", name="Planned samples", exact=True).click()
    expect(page.get_by_role("heading", name="Planned samples", level=1)).to_be_visible()


def save_collection_on_device(dialog):
    dialog.get_by_role("button", name="Save on this device", exact=True).click()
    expect(dialog.get_by_text("Collection saved on this device.", exact=True)).to_be_visible()


def wait_for_browser_value(page: Page, read: str, expected: int, description: str):
    # Playwright treats an unresolved Promise as truthy. Poll the last completed read.
    probe = page.evaluate_handle(f"() => ({{ read: {read}, reading: false }})")
    try:
        page.wait_for_function(
            """({probe, expected}) => {
                if (probe.error) throw probe.error;
                if (probe.value === expected) return true;
                if (!probe.reading) {
                    probe.reading = true;
                    probe.read().then(
                        value => { probe.value = value; },
                        error => { probe.error = error; },
                    ).finally(() => { probe.reading = false; });
                }
                return false;
            }""",
            arg={"probe": probe, "expected": expected},
            timeout=5_000,
        )
    except PlaywrightTimeoutError:
        observed = probe.evaluate("probe => probe.value")
        pytest.fail(f"Expected {description}: {expected}. Last observed: {observed}.")
    finally:
        probe.dispose()


def wait_for_local_collection_count(page: Page, count: int):
    # Check physical deletion as well as the visible list, which could just hide saved data.
    wait_for_browser_value(
        page,
        """() => new Promise((resolve, reject) => {
            const opening = indexedDB.open('vr-field-collections');
            opening.onerror = () => reject(opening.error);
            opening.onsuccess = () => {
                const db = opening.result;
                const request = db.transaction('drafts').objectStore('drafts').count();
                request.onsuccess = () => resolve(request.result);
                request.onerror = () => reject(request.error);
                db.close();
            };
        })""",
        count,
        "locally stored collections",
    )


def assert_request_clock(payload, dispatch):
    assert payload.pop("device_sent_at") == [
        dispatch.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    ]
    device_offset = dispatch.astimezone(ZoneInfo("America/New_York")).utcoffset()
    assert payload.pop("device_utc_offset_minutes") == [str(device_offset // timedelta(minutes=1))]


def test_record_collection_on_the_existing_portal_draft(page: Page, demo: Lab, tmp_path):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    sample = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    tests = list(sample.tests.select_related("analyte", "method"))
    containers = [
        {"description": "250 mL HDPE", "preservation": "HNO3 to pH < 2", "quantity": 2},
        {"description": "500 mL glass", "preservation": "", "quantity": 1},
    ]
    field_notes = "Use the marked access point.\nMeet the site contact at the gate."
    submissions.save_sample(
        actor=submission.created_by,
        submission_id=submission.pk,
        expected_revision=submission.revision,
        sample_id=sample.pk,
        tests=tests,
        containers=containers,
        client_sample_id=sample.client_sample_id,
        matrix=sample.matrix,
        collection_type="composite",
        planned_collection_on=sample.planned_collection_on,
        collector_name=sample.collector_name,
        collection_location=sample.collection_location,
        field_notes=field_notes,
    )
    submission.refresh_from_db()
    planned_url = reverse("field:planned-samples")
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    sample_url = reverse("client_commercial:sample-edit", args=[submission.pk, sample.pk])

    open_planned_samples(page, demo)
    row = page.get_by_role("row").filter(has_text=sample.client_sample_id)
    expect(row).to_contain_text(submission.coc_reference)
    submission_link = row.get_by_role("link", name=submission.number, exact=True)
    submission_url = submission_link.get_attribute("href")
    draft_page = page.context.new_page()
    draft_page.goto(submission_url)
    draft_labels = draft_page.get_by_role("region", name="Samples", exact=True).get_by_role(
        "link", name="Download planned bottle labels", exact=True
    )
    labels_path = tmp_path / "draft-planned-labels.pdf"
    assert save_download(draft_page, draft_labels.click, labels_path).startswith(b"%PDF-")
    label_pages = [part for part in pdf_text(labels_path).split("\f") if part.strip()]
    sample_labels = [
        part for part in label_pages if f"Client sample: {sample.client_sample_id}" in part
    ]
    bottle_codes = [f"PLN-{submission.pk}-{sample.pk}-{number:02d}" for number in range(1, 4)]
    printed_codes = re.findall(r"PLN-\d+-\d+-\d+", "".join(sample_labels))
    assert printed_codes == bottle_codes
    assert all(
        f"Draft revision {submission.revision}" in " ".join(part.split()) for part in label_pages
    )
    draft_page.close()

    bottle_filter = page.get_by_label("Planned bottle code", exact=True)
    bottle_filter.fill(f"PLN-{submission.pk}-{sample.pk}-04")  # Only three bottles were declared.
    bottle_filter.press("Enter")
    expect(page.get_by_text("No planned samples match these filters", exact=True)).to_be_visible()
    bottle_filter.fill(printed_codes[-1])
    bottle_filter.press("Enter")
    expect(page.locator("[data-field-plan]")).to_have_count(1)
    expect(row).to_contain_text(f"Match the label to draft revision {submission.revision}.")
    sample_link = row.get_by_role("link", name=sample.client_sample_id, exact=True)
    expect(sample_link).to_have_attribute("href", collect_url)
    sample_link.click()

    dialog = page.get_by_role("dialog", name="Record collection")
    expect(dialog).to_be_visible()
    plan = dialog.get_by_role("region", name="Collection plan")
    expect(plan).to_be_visible()
    expect(plan.get_by_text("Field notes", exact=True)).to_be_visible()
    for line in field_notes.splitlines():
        expect(plan).to_contain_text(line)
    for test in tests:
        expect(plan).to_contain_text(test.analyte.name)
        expect(plan).to_contain_text(test.method.code)
    recorded_preservation = plan.get_by_role("row").filter(has_text="250 mL HDPE")
    expect(plan.get_by_role("columnheader", name="Planned bottle label codes")).to_be_visible()
    expect(recorded_preservation.get_by_role("cell", name="2", exact=True)).to_be_visible()
    expect(recorded_preservation).to_contain_text("HNO3 to pH < 2")
    expect(
        recorded_preservation.get_by_role("cell", name=", ".join(bottle_codes[:2]), exact=True)
    ).to_be_visible()
    unspecified_preservation = plan.get_by_role("row").filter(has_text="500 mL glass")
    expect(unspecified_preservation).to_contain_text("Preservative not stated")
    expect(unspecified_preservation.get_by_role("cell", name=bottle_codes[2])).to_be_visible()
    expect(plan.get_by_text(f"Draft revision {submission.revision}.", exact=False)).to_be_visible()
    expect(plan.get_by_text("1 L amber glass", exact=True)).to_have_count(0)

    collection_zone = "America/Los_Angeles"
    started_at = datetime(2024, 11, 3, 8, 15, tzinfo=UTC)
    collected_at = datetime(2024, 11, 3, 9, 45, tzinfo=UTC)
    collector = "Example Field Sampler"
    location = "Synthetic Test Creek outfall 002"
    page.clock.set_fixed_time(datetime(2025, 1, 15, 7, 10, tzinfo=UTC))
    pick(field(dialog, "Collection time zone"), collection_zone)
    # The two collection times and every optional reading and preservation time.
    expect(dialog.get_by_text("Collection site time, currently PST", exact=False)).to_have_count(
        2 + len(TIME_FIELDS)
    )
    collected_field = field(dialog, "Collected at")
    collected_field.press("Alt+ArrowDown")
    calendar = dialog.get_by_role("dialog", name="Choose a date and time")
    calendar.get_by_role("button", name="Now", exact=True).click()
    expect(collected_field).to_have_value("2025-01-14 23:10")
    field(dialog, "Collection started at").fill("2024-11-03T01:15")
    collected_field.fill("2024-11-03T01:45")
    field(dialog, "Collector").fill(collector)
    field(dialog, "Collection location").fill(location)
    record = dialog.get_by_role("button", name="Record collection", exact=True)
    dialog.get_by_role("group", name="Collection start occurrence").get_by_role(
        "radio", name=re.compile(r"First occurrence .*UTC-07:00")
    ).check()
    dialog.get_by_role("group", name="Collected time occurrence").get_by_role(
        "radio", name=re.compile(r"Second occurrence .*UTC-08:00")
    ).check()
    record.click()
    expect(dialog).to_be_hidden()
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    expect(page).to_have_url(re.compile(f"{re.escape(planned_url)}$"))
    expect(row).to_have_count(0)

    page.goto(submission_url)
    expect(page.get_by_role("heading", name=submission.number, level=1)).to_be_visible()
    expect(page.locator(".vr-page-meta .vr-status")).to_have_text("Draft")
    expect(row.get_by_role("link", name=sample.client_sample_id, exact=True)).to_have_attribute(
        "href", sample_url
    )
    expect(row).to_contain_text(timezone.localtime(collected_at).strftime("%Y-%m-%d %H:%M"))
    expect(row).to_contain_text(collector)
    expect(row).to_contain_text(location)
    assert set(sample.tests.all()) == set(tests)
    assert list(sample.containers.order_by("pk").values(*containers[0])) == containers
    sample.refresh_from_db(fields=["field_notes", "collection_started_at", "collected_at"])
    assert sample.field_notes == field_notes
    assert sample.collection_started_at == started_at
    assert sample.collected_at == collected_at
    event = AuditEvent.objects.get(
        action="submission.sample_collected", object_id=str(submission.pk)
    )
    assert event.after["time_zone"] == collection_zone
    assert event.after["collection_started_at"] == started_at.isoformat()
    assert event.after["collected_at"] == collected_at.isoformat()

    page.get_by_role("button", name="Submit to laboratory").click()
    expect(page.get_by_text("Submitted. The laboratory will review it")).to_be_visible()
    paper_path = tmp_path / "portal-paper-custody.pdf"
    portal_link = page.get_by_role("link", name="Download paper custody sheet for version 1")
    assert save_download(page, portal_link.click, paper_path).startswith(b"%PDF-")
    text = " ".join(pdf_text(paper_path).split())
    assert collection_zone in text
    assert "2024-11-03 01:15:00-07:00" in text
    assert "2024-11-03 01:45:00-08:00" in text
    sign_out(page, "^demo_client")

    sign_in(page, "demo_custodian", demo.password)
    page.goto(reverse("commercial:submission-detail", args=[submission.pk]))
    expect(page.get_by_role("heading", name="Submitted version 1")).to_be_visible()
    history = page.get_by_role("region", name="History")
    expect(history.get_by_text("Collection device clock check", exact=True)).to_have_count(0)
    comparison = history.get_by_text("Field delivery clock comparison", exact=True)
    expect(comparison).to_be_visible()
    expect(history.get_by_text("Device dispatch", exact=True)).to_be_hidden()
    comparison.press("Enter")
    expect(history.get_by_text("Device dispatch", exact=True)).to_be_visible()
    expect(history.get_by_text("Server receipt (UTC)", exact=True)).to_be_visible()
    expect(history.get_by_text("Timestamp difference", exact=True)).to_be_visible()
    declared = (
        page.get_by_role("region", name="Declared samples")
        .get_by_role("row")
        .filter(has_text=sample.client_sample_id)
    )
    expect(declared).to_contain_text(collection_zone)
    expect(declared).to_contain_text(re.compile(r"2024-11-03 01:15[^→]*-07:00"))
    expect(declared).to_contain_text(re.compile(r"2024-11-03 01:45.*-08:00"))
    staff_link = page.get_by_role("link", name="Download paper custody sheet", exact=True)
    staff_paper_path = tmp_path / "staff-paper-custody.pdf"
    assert save_download(page, staff_link.click, staff_paper_path).startswith(b"%PDF-")
    assert " ".join(pdf_text(staff_paper_path).split()) == text

    page.get_by_role("button", name="Accept into intake").click()
    page.get_by_role("link", name=f"Receive {sample.client_sample_id}", exact=True).click()
    for label, instant in (
        ("Composite started at", started_at),
        ("Collected / composite ended at", collected_at),
    ):
        control = field(page, label)
        lab_time = timezone.localtime(instant)
        expect(control).to_have_value(lab_time.strftime("%Y-%m-%d %H:%M"))
        expect(
            page.get_by_text(f"Declared {lab_time.isoformat(sep=' ')}.", exact=False)
        ).to_be_visible()
    assert not page.console_errors


def test_record_collection_requires_requested_tests(page: Page, demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    sample = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    sample.tests.clear()  # Legacy plan created without requested tests.
    sample_url = reverse("client_commercial:sample-edit", args=[submission.pk, sample.pk])

    open_planned_samples(page, demo)
    page.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role("button", name="Record collection", exact=True)).to_have_count(0)
    edit_sample = dialog.get_by_role("link", name="Edit sample", exact=True)
    expect(edit_sample).to_have_attribute("href", re.compile(f"{re.escape(sample_url)}$"))
    edit_sample.click()
    expect(page.get_by_role("dialog", name=f"Edit {sample.client_sample_id}")).to_be_visible()
    sample.refresh_from_db()
    assert sample.collected_at is None
    assert not page.console_errors


def test_finish_a_collection_saved_offline_after_closing_the_tab(page: Page, demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    sample = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    original_revision = submission.revision
    collector = "Example offline sampler"
    location = "Synthetic Test Creek outfall 002"

    open_planned_samples(page, demo)
    page.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    expect(dialog.get_by_role("button", name="Save on this device", exact=True)).to_be_enabled()
    delivery_id = dialog.locator('input[name="delivery_id"]').input_value()
    assert UUID(delivery_id).version == 4
    expect(dialog.locator('input[name="expected_revision"]')).to_have_value(str(original_revision))

    context = page.context
    context.set_offline(True)
    saved_at = timezone.now() - timedelta(minutes=1)
    page.clock.set_fixed_time(saved_at)
    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    field(dialog, "Collector").fill(collector)
    field(dialog, "Collection location").fill(location)
    expect(field(dialog, "Collected at")).to_have_value("")
    save_collection_on_device(dialog)
    page.close()

    sample.refresh_from_db()
    submission.refresh_from_db()
    assert sample.collected_at is None
    assert submission.revision == original_revision
    assert not FieldCollectionDelivery.objects.exists()

    context.set_offline(False)
    reopened = context.new_page()
    reopened.goto(reverse("field:device"))
    saved = reopened.get_by_role("region", name="Saved collections")
    saved.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    restored = reopened.get_by_role("dialog", name="Record collection")
    expect(restored).to_be_visible()
    expect(field(restored, "Collector")).to_have_value(collector)
    expect(field(restored, "Collection location")).to_have_value(location)
    expect(field(restored, "Collected at")).to_have_value("")
    field(restored, "Collected at").fill("2025-01-15T08:45")

    dispatch = timezone.now().replace(microsecond=321000) + timedelta(minutes=1)
    reopened.clock.set_fixed_time(dispatch)
    before_request = timezone.now()
    with reopened.expect_request(
        lambda request: request.method == "POST" and request.url.endswith(collect_url)
    ) as send:
        restored.get_by_role("button", name="Send saved collection", exact=True).click()
    payload = parse_qs(send.value.post_data)
    assert payload["expected_revision"] == [str(original_revision)]
    assert payload["delivery_id"] == [delivery_id]
    assert payload["time_zone"] == ["America/Phoenix"]
    assert_request_clock(payload, dispatch)
    expect(reopened.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    after_response = timezone.now()
    reopened.goto(reverse("field:device"))
    wait_for_local_collection_count(reopened, 0)
    expect(saved.get_by_role("link", name=sample.client_sample_id, exact=True)).to_have_count(0)

    sample.refresh_from_db()
    submission.refresh_from_db()
    assert sample.collected_at == datetime(2025, 1, 15, 15, 45, tzinfo=UTC)
    assert sample.collector_name == collector
    assert sample.collection_location == location
    assert submission.revision == original_revision + 1
    delivery = FieldCollectionDelivery.objects.get(delivery_id=delivery_id)
    assert delivery.event.action == "submission.sample_collected"
    assert delivery.event.after["sample_id"] == sample.pk
    clock = delivery.event.after["delivery_clock"]
    received = datetime.fromisoformat(clock["server_received_at"])
    assert before_request - timedelta(milliseconds=1) <= received <= after_response
    assert datetime.fromisoformat(clock["device_sent_at"]) == dispatch
    assert clock["difference_ms"] == (dispatch - received) // timedelta(milliseconds=1)


def test_saved_collection_stays_local_when_the_plan_changes(page: Page, demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    sample = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    original_revision = submission.revision
    location = "Synthetic saved location"
    instructions = "Use the newly marked access point."

    open_planned_samples(page, demo)
    page.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    field(dialog, "Collection location").fill(location)
    save_collection_on_device(dialog)
    submissions.update_submission(
        actor=submission.created_by,
        submission_id=submission.pk,
        expected_revision=original_revision,
        project=submission.project,
        quote=submission.quote,
        special_instructions=instructions,
    )

    page.goto(reverse("field:device"))
    saved = page.get_by_role("region", name="Saved collections")
    expect(saved).to_contain_text("The draft changed after this collection was saved.")
    saved.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    expect(field(dialog, "Collection location")).to_have_value(location)
    expect(dialog.locator('input[name="expected_revision"]')).to_have_value(str(original_revision))
    expect(dialog.get_by_role("button", name="Send saved collection")).to_be_disabled()

    sample.refresh_from_db()
    submission.refresh_from_db()
    assert sample.collected_at is None
    assert sample.collection_location != location
    assert submission.revision == original_revision + 1
    assert submission.special_instructions == instructions
    assert not FieldCollectionDelivery.objects.exists()


def test_only_the_original_account_recovers_local_work_until_revocation(page: Page, demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    sample = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    location = "Synthetic location for the original account"
    other = make_user("e2e_field_coworker", demo.password, client=submission.client)
    device_url = reverse("field:device")
    planned_url = reverse("field:planned-samples")

    open_planned_samples(page, demo)
    page.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    field(dialog, "Collection location").fill(location)
    save_collection_on_device(dialog)

    other_tab = page.context.new_page()
    other_tab.goto(device_url)
    status = other_tab.locator(".vr-page-meta .vr-status")
    saved_sample = other_tab.get_by_role("region", name="Saved collections").get_by_role(
        "link", name=sample.client_sample_id, exact=True
    )
    expect(saved_sample).to_be_visible()
    sign_out(other_tab, "^demo_client")
    sign_in(other_tab, other.username, demo.password)
    other_tab.goto(device_url)
    field(other_tab, "Device name").fill("Coworker tablet registration")
    other_tab.get_by_role("button", name="Register this browser").click()
    expect(status).to_have_text("Active")
    expect(saved_sample).to_have_count(0)

    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(dialog).to_contain_text("Sign in again with the account that opened this collection")
    expect(field(dialog, "Collection location")).to_be_hidden()

    other_tab.goto(planned_url)
    other_tab.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    new_dialog = other_tab.get_by_role("dialog", name="Record collection")
    expect(field(new_dialog, "Collection location")).to_have_value(sample.collection_location)
    expect(new_dialog.get_by_role("button", name="Discard saved collection")).to_have_count(0)
    other_tab.goto(device_url)

    sign_out(other_tab)
    sign_in(other_tab, "demo_client", demo.password)
    other_tab.goto(device_url)
    expect(saved_sample).to_be_visible()
    wait_for_local_collection_count(other_tab, 1)

    page.context.set_offline(True)
    device = FieldDevice.objects.get(owner=submission.created_by)
    field_devices.revoke_device(
        actor=User.objects.get(username="demo_custodian"), pk=device.pk, reason="Retired tablet."
    )
    page.context.set_offline(False)
    other_tab.reload()
    expect(status).to_have_text("Revoked")
    wait_for_local_collection_count(other_tab, 0)
    expect(saved_sample).to_have_count(0)
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.parametrize(
    ("gateway_timeout", "change_location"),
    [(False, False), (False, True), (True, False)],
    ids=["replay-after-disconnect", "conflict-after-disconnect", "replay-after-gateway-timeout"],
)
def test_record_collection_after_lost_confirmation(
    page: Page, playwright: Playwright, demo: Lab, gateway_timeout, change_location
):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    sample = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    original_revision = submission.revision
    planned_url = reverse("field:planned-samples")
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    post_url = re.compile(f"{re.escape(collect_url)}$")
    browser_delivery_id = "5deb470c-7bdd-4da1-979d-705956de3d64"
    page.add_init_script(f"crypto.randomUUID = () => '{browser_delivery_id}'")

    open_planned_samples(page, demo)
    page.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    expect(dialog).to_be_visible()
    collected_at = f"{local_input(timedelta(days=-1))[:10]}T08:45"
    location = "Synthetic Test Creek outfall 002"
    collected_field = field(dialog, "Collected at")
    location_field = field(dialog, "Collection location")
    collection_zone = "America/Los_Angeles"
    pick(field(dialog, "Collection time zone"), collection_zone)
    collected_field.fill(collected_at)
    location_field.fill(location)

    sent = []
    # Use a separate request context so the lost response cannot set the browser's
    # success-message cookie.
    server = playwright.request.new_context(storage_state=page.context.storage_state())

    def lose_confirmation(route: Route):
        try:
            response = server.fetch(route.request, max_redirects=0)
            sent.append((route.request.post_data, response.status, response.headers))
        finally:
            server.dispose()
            if gateway_timeout:
                route.fulfill(status=504)
            else:
                route.abort()

    page.route(post_url, lose_confirmation, times=1)
    submit = dialog.get_by_role("button", name="Record collection", exact=True)
    dispatch = timezone.now().replace(microsecond=321000)
    page.clock.set_fixed_time(dispatch)
    submit.click()
    expect(dialog).to_contain_text(
        "Your confirmation did not arrive. "
        "Check the connection and select Record collection again with the same details."
    )
    expect(dialog.get_by_role("button", name="Try again", exact=True)).to_have_count(0)
    [(first_payload, first_status, first_headers)] = sent
    assert first_status == 204
    assert first_headers["hx-redirect"] == planned_url
    first_fields = parse_qs(first_payload)
    assert first_fields["delivery_id"] == [browser_delivery_id]
    assert first_fields["time_zone"] == [collection_zone]
    assert_request_clock(first_fields, dispatch)
    clock = FieldCollectionDelivery.objects.get(delivery_id=browser_delivery_id).event.after[
        "delivery_clock"
    ]
    assert datetime.fromisoformat(clock["device_sent_at"]) == dispatch
    sample.refresh_from_db()
    recorded_at = sample.collected_at
    assert recorded_at is not None
    assert sample.collection_location == location
    expect(collected_field).to_have_value(collected_at.replace("T", " "))
    expect(location_field).to_have_value(location)

    amended_location = "Synthetic Test Creek outfall 003"
    if change_location:
        location_field.fill(amended_location)
    retry_dispatch = dispatch + timedelta(minutes=2)
    page.clock.set_fixed_time(retry_dispatch)
    with page.expect_request(
        lambda request: request.method == "POST" and post_url.search(request.url)
    ) as retry:
        submit.click()

    retry_fields = parse_qs(retry.value.post_data)
    assert_request_clock(retry_fields, retry_dispatch)
    conflicts = AuditEvent.objects.filter(
        action="submission.collection_delivery_conflict",
        object_id=str(submission.pk),
    )
    expect(dialog).to_be_hidden()
    expect(page).to_have_url(re.compile(f"{re.escape(planned_url)}$"))
    expect(page.get_by_text("Collection recorded.", exact=True)).to_have_count(0)
    if change_location:
        first_fields["collection_location"] = [amended_location]
        assert retry_fields == first_fields
        expect(
            page.get_by_text(
                "This delivery was already used with different collection details. "
                "The laboratory has kept both entries for review.",
                exact=True,
            )
        ).to_be_visible()
        conflict = conflicts.get()
        assert conflict.before["collection_location"] == location
        assert conflict.after["collection_location"] == amended_location
    else:
        assert retry_fields == first_fields
        expect(page.get_by_text("Collection already recorded.", exact=True)).to_be_visible()
        assert not conflicts.exists()

    sample.refresh_from_db()
    submission.refresh_from_db()
    assert sample.collected_at == recorded_at
    assert sample.collection_location == location
    assert submission.revision == original_revision + 1
    event = AuditEvent.objects.get(
        action="submission.sample_collected", object_id=str(submission.pk)
    )
    assert FieldCollectionDelivery.objects.get(event=event).delivery_id == UUID(browser_delivery_id)
    assert event.after["delivery_clock"] == clock


@pytest.mark.browser_context_args(java_script_enabled=False)
def test_record_collection_with_server_delivery_id(page: Page, demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    sample = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    planned_url = reverse("field:planned-samples")

    open_planned_samples(page, demo)
    page.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    expect(page).to_have_url(re.compile(f"{re.escape(collect_url)}$"))
    expect(page.get_by_role("heading", name="Record collection", level=1)).to_be_visible()
    delivery_id = page.locator('input[type="hidden"][name="delivery_id"]').input_value()
    assert UUID(delivery_id).version == 4
    collection_zone = "America/Los_Angeles"
    field(page, "Collection time zone").select_option(collection_zone)
    field(page, "Collected at").fill("2024-11-03T01:45")
    occurrence = page.get_by_role("group", name="Collected time occurrence")
    expect(occurrence).to_be_hidden()
    page.get_by_role("button", name="Record collection", exact=True).click()
    expect(page).to_have_url(re.compile(f"{re.escape(collect_url)}$"))
    occurrence.get_by_role("radio", name="Second occurrence (PST, UTC-08:00)").check()
    expect(page.locator('input[name="delivery_id"]')).to_have_value(delivery_id)
    assert not FieldCollectionDelivery.objects.exists()

    with page.expect_request(
        lambda request: request.method == "POST" and request.url.endswith(collect_url)
    ) as request:
        page.get_by_role("button", name="Record collection", exact=True).click()

    payload = parse_qs(request.value.post_data)
    assert payload["delivery_id"] == [delivery_id]
    assert payload["time_zone"] == [collection_zone]
    assert "device_sent_at" not in payload
    assert "device_utc_offset_minutes" not in payload
    expect(page).to_have_url(re.compile(f"{re.escape(planned_url)}$"))
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    sample.refresh_from_db()
    assert sample.collected_at == datetime(2024, 11, 3, 9, 45, tzinfo=UTC)
    delivery = FieldCollectionDelivery.objects.get(delivery_id=delivery_id)
    assert delivery.event.after["time_zone"] == collection_zone
    assert "delivery_clock" not in delivery.event.after
