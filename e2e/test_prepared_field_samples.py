"""Prepare individual samples or a draft shipment and open their plans while disconnected."""

import json
import re
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs
from uuid import uuid4

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from helpers import field, make_user, pick, sign_in, sign_out
from playwright.sync_api import Error, Page, expect
from test_field_collection import (
    assert_request_clock,
    open_planned_samples,
    save_collection_on_device,
    wait_for_local_collection_count,
)

from accounts.models import User
from commercial import field_devices, submissions
from commercial.field_collection_access import GRANT_COOKIE, collection_scope
from commercial.labels import planned_labels
from commercial.models import FieldCollectionDelivery, FieldDevice, Submission
from commercial.pricing import test_label as requested_test_label
from core.models import AuditEvent
from receipt.models import Sample

pytestmark = pytest.mark.django_db(transaction=True)

FIELD_NOTES = "Enter through the marked gate and call the site contact."
PREPARE = "Prepare for offline use"
PREPARE_SHIPMENT = "Prepare shipment for offline use"
SAVED_COLLECTION_STATUS = "Saved on this device · Delivery unconfirmed"
MARK_READY = "Mark ready to send"
READY_TO_SEND = "Ready to send"
READY_COLLECTION_STATUS = "Ready to send. Saved on this device."
READY_VALIDATION = "Review the highlighted fields to mark this collection ready."
UNPREPARED = "This sample was not prepared for offline use. Reconnect to open it."
SKIPPED_TIME = "The clock change skipped this local time. Enter the actual collection time."


@pytest.fixture
def planned_samples(demo, request):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    original = submission.samples.get(client_sample_id="TC-OF001-PLAN")
    original.field_notes = FIELD_NOTES
    original.source_type = Sample.Source.SURFACE_WATER
    original.sample_type = Sample.SampleType.FIELD_DUPLICATE
    original.save(update_fields=["field_notes", "source_type", "sample_type"])
    tests = list(original.tests.all())
    containers = list(original.containers.values("description", "preservation", "quantity"))
    added = []
    for number in range(2, getattr(request, "param", 4) + 1):
        submission.refresh_from_db()
        added.append(
            submissions.save_sample(
                actor=submission.created_by,
                submission_id=submission.pk,
                expected_revision=submission.revision,
                tests=tests,
                containers=containers,
                client_sample_id=f"TC-OF{number:03d}-PLAN",
                matrix=original.matrix,
                collection_type="grab",
                planned_collection_on=original.planned_collection_on,
                collector_name=original.collector_name,
                collection_location=f"Synthetic Test Creek outfall {number:03d}",
            )
        )
    added[-1].tests.clear()  # Legacy planned work without requested tests is still listed.
    return (original, *added)


def sample_row(page, sample):
    table = page.get_by_role("table", name="Planned samples")
    return table.get_by_role("row").filter(
        has=page.get_by_role("link", name=sample.client_sample_id, exact=True)
    )


def select_sample(page, sample):
    return sample_row(page, sample).get_by_role(
        "checkbox", name=f"Select {sample.client_sample_id}", exact=True
    )


def prepare_samples(page, *samples):
    prepare = page.get_by_role("button", name=PREPARE, exact=True)
    for sample in samples:
        select_sample(page, sample).check()
    prepare.click()
    for sample in samples:
        expect(sample_row(page, sample).get_by_text("Ready offline", exact=True)).to_be_visible()


def disconnect(page):
    page.context.set_offline(True)
    page.wait_for_function("!navigator.onLine")


def wait_for_field_launch(page):
    page.wait_for_function("async () => await window.vrFieldLaunchReady")


def launch_field_offline(page):
    context = page.context
    page.close()
    context.set_offline(True)
    launch = context.new_page()
    response = launch.goto(reverse("field:device"))
    assert response.ok and response.from_service_worker
    assert not launch.evaluate("navigator.onLine")
    expect(launch.locator("[data-field-offline]")).to_be_visible()
    return launch


def offline_sample(page, sample):
    return page.locator("[data-field-offline-list]").get_by_role(
        "button", name=re.compile(re.escape(sample.client_sample_id))
    )


def reopened_bottle_lookup(page):
    return page.get_by_role("search", name="Find a prepared sample by bottle code")


def open_reopened_sample(page, sample):
    offline_sample(page, sample).click()
    form = page.locator("[data-field-offline-form]")
    expect(form.get_by_role("region", name="Collection plan")).to_be_visible()
    return form


def save_reopened_observation(page, sample, location):
    form = open_reopened_sample(page, sample)
    pick(field(form, "Collection time zone"), "America/Los_Angeles")
    field(form, "Collected at").fill("2025-01-15T08:45")
    field(form, "Collection location").fill(location)
    save_collection_on_device(form)


def open_field_connected(offline_page):
    context = offline_page.context
    offline_page.close()
    context.set_offline(False)
    page = context.new_page()
    page.goto(reverse("field:device"))
    return page


def open_sample(page, sample):
    sample_row(page, sample).get_by_role("link", name=sample.client_sample_id, exact=True).click()


def open_shipment(page, demo, submission):
    open_planned_samples(page, demo)
    page.goto(reverse("client_commercial:submission-detail", args=[submission.pk]))
    page.get_by_role("link", name=PREPARE_SHIPMENT, exact=True).click()
    expect(page.get_by_role("heading", name=PREPARE_SHIPMENT, level=1)).to_be_visible()
    return page.get_by_role("button", name=PREPARE_SHIPMENT, exact=True)


def shipment_bottle_lookup(page):
    return page.get_by_role("search", name="Find a prepared sample by bottle code")


@pytest.mark.only_browser("chromium")
@pytest.mark.parametrize("source", ["selected samples", "shipment"])
def test_reopen_prepared_field_work_offline_and_deliver(
    page: Page, demo: Lab, planned_samples, source
):
    sample, another, unselected, incomplete = planned_samples
    submission = sample.submission
    submission.refresh_from_db()
    revision = submission.revision
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    location = "Synthetic creek marker recorded from the reopened field app"
    clock_reading = None
    if source == "shipment":
        open_shipment(page, demo, submission).click()
        row = page.get_by_role("row").filter(has_text=sample.client_sample_id)
        expect(row.get_by_text("Ready offline", exact=True)).to_be_visible()
        connected = page.context.new_page()
        connected.goto(collect_url)
        with connected.expect_response(
            lambda response: (
                response.url.endswith(reverse("field:collection-status"))
                and response.request.post_data_json.get("clock_check") is True
            )
        ) as checked:
            connected.get_by_role("button", name="Check device clock", exact=True).click()
        clock_reading = checked.value.json()["server_now"]
        expect(connected.locator("[data-field-collection-clock-reading]")).to_be_visible()
        field(connected, "Collected at").fill("2025-01-15T08:45")
        field(connected, "Collection location").fill("Synthetic marker saved before offline launch")
        save_collection_on_device(connected)
        connected.close()
    else:
        open_planned_samples(page, demo)
        prepare_samples(page, sample, another)
    wait_for_field_launch(page)

    context = page.context
    posts = []

    def record_post(request):
        if request.method == "POST":
            posts.append(request.url)

    context.on("request", record_post)
    launch = launch_field_offline(page)
    prepared_sample = offline_sample(launch, sample)
    expect(prepared_sample).to_be_visible()
    expect(offline_sample(launch, incomplete)).to_have_count(0)
    expect(offline_sample(launch, another)).to_be_visible()
    expect(offline_sample(launch, another)).to_have_accessible_description("")
    if source == "shipment":
        expect(prepared_sample).to_have_accessible_description(SAVED_COLLECTION_STATUS)
        expect(offline_sample(launch, unselected)).to_be_visible()
    else:
        expect(prepared_sample).to_have_accessible_description("")
        expect(offline_sample(launch, unselected)).to_have_count(0)
    form = open_reopened_sample(launch, sample)
    plan = form.get_by_role("region", name="Collection plan")
    expect(plan).to_contain_text(FIELD_NOTES)
    expect(plan).to_contain_text(f"Draft revision {revision}.")
    expect(plan).to_contain_text(f"PLN-{submission.pk}-{sample.pk}-01")
    launch.locator("[data-field-offline-back]").click()
    save_reopened_observation(launch, sample, location)
    wait_for_local_collection_count(launch, 1)
    launch.get_by_role("button", name="Back to prepared samples", exact=True).click()
    expect(prepared_sample).to_have_accessible_description(SAVED_COLLECTION_STATUS)

    launch = launch_field_offline(launch)
    expect(offline_sample(launch, sample)).to_have_accessible_description(SAVED_COLLECTION_STATUS)
    expect(offline_sample(launch, another)).to_have_accessible_description("")
    saved_status = launch.get_by_text(SAVED_COLLECTION_STATUS, exact=True)
    expect(saved_status).to_have_count(1)
    expect(saved_status).to_be_visible()
    assert posts == []
    context.remove_listener("request", record_post)
    sample.refresh_from_db()
    assert sample.collected_at is None
    assert not FieldCollectionDelivery.objects.exists()

    bottle = field(reopened_bottle_lookup(launch), "Planned bottle code")
    bottle.fill(f"PLN-{submission.pk}-{sample.pk}-01")
    bottle.press("Enter")
    form = launch.locator("[data-field-offline-form]")
    location_field = field(form, "Collection location")
    expect(location_field).to_have_value(location)
    expect(field(form, "Collected at")).to_have_value("2025-01-15 08:45")
    amended_location = f"{location} after the crew moved"
    location_field.fill(amended_location)
    expect(form.get_by_text("Changes have not been saved to this device.")).to_be_visible()
    launch.context.set_offline(False)
    online_form = launch.get_by_role("link", name="Review current collection online", exact=True)
    expect(online_form).to_be_visible()
    expect(location_field).to_have_value(amended_location)
    save_collection_on_device(form)
    online_form.click()
    expect(launch).to_have_url(re.compile(f"{re.escape(collect_url)}$"))
    expect(field(launch, "Collection location")).to_have_value(amended_location)
    send = launch.get_by_role("button", name="Send saved collection", exact=True)
    expect(send).to_be_enabled()
    assert not FieldCollectionDelivery.objects.exists()
    send.click()
    expect(launch.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    wait_for_local_collection_count(launch, 0)

    sample.refresh_from_db()
    submission.refresh_from_db()
    assert sample.collection_location == amended_location
    assert sample.collected_at == datetime(2025, 1, 15, 16, 45, tzinfo=UTC)
    assert submission.revision == revision + 1
    delivery = FieldCollectionDelivery.objects.get(event__object_id=str(submission.pk))
    assert delivery.device.owner_id == submission.created_by_id
    assert delivery.event.actor_id == submission.created_by_id
    assert delivery.event.action == "submission.sample_collected"
    assert delivery.event.after["sample_id"] == sample.pk
    if clock_reading is not None:
        assert delivery.event.after["collection_clock_check"]["server_now"] == clock_reading

    launch = launch_field_offline(launch)
    expect(offline_sample(launch, another)).to_be_visible()
    expect(offline_sample(launch, sample)).to_have_count(0)
    expect(launch.get_by_text(SAVED_COLLECTION_STATUS, exact=True)).to_have_count(0)


@pytest.mark.parametrize("offline", [False, True], ids=["dialog", "reopened"])
def test_planned_collection_warns_for_a_changed_time_zone_but_not_a_search(
    page, demo, planned_samples, offline
):
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    if offline:
        prepare_samples(page, sample)
        wait_for_field_launch(page)
        page = launch_field_offline(page)
        form = open_reopened_sample(page, sample)
    else:
        open_sample(page, sample)
        form = page.get_by_role("dialog", name="Record collection")

    zone = field(form, "Collection time zone")
    pick(zone, "America/Los_Angeles")
    save_collection_on_device(form)
    zone.click()
    search = form.get_by_label("Filter options", exact=True)
    search.fill("Phoenix")
    search.press("Escape")
    expect(form.locator("select[name=time_zone]")).to_have_value("America/Los_Angeles")
    warning = form.get_by_text("Changes have not been saved to this device.")
    expect(warning).to_be_hidden()
    leave = "window.dispatchEvent(new Event('beforeunload', {cancelable: true}))"
    assert page.evaluate(leave)

    pick(zone, "America/Phoenix")
    expect(warning).to_be_visible()
    assert not page.evaluate(leave)


@pytest.mark.only_browser("chromium")
def test_mark_prepared_collection_ready_then_send_explicitly(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    submission = sample.submission
    submission.refresh_from_db()
    revision = submission.revision
    collection_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    location = "Synthetic field station marking a completed grab collection"
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    wait_for_field_launch(page)

    collection_posts = []

    def record_collection_post(request):
        if request.method == "POST" and request.url.endswith(collection_url):
            collection_posts.append(request)

    page.context.on("request", record_collection_post)
    launch = launch_field_offline(page)
    form = open_reopened_sample(launch, sample)
    pick(field(form, "Collection time zone"), "America/Los_Angeles")
    field(form, "Collected at").fill("2025-01-15T08:45")
    field(form, "Collector").fill("Example field sampler")
    field(form, "Collection location").fill(location)
    form.get_by_role("button", name=MARK_READY, exact=True).click()
    expect(form.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_visible()
    wait_for_local_collection_count(launch, 1)
    launch.get_by_role("button", name="Back to prepared samples", exact=True).click()
    expect(offline_sample(launch, sample)).to_have_accessible_description(SAVED_COLLECTION_STATUS)
    offline_list = launch.locator("[data-field-offline-list]")
    expect(offline_list.get_by_text(READY_TO_SEND)).to_have_count(0)

    launch = launch_field_offline(launch)
    expect(offline_sample(launch, sample)).to_have_accessible_description(SAVED_COLLECTION_STATUS)
    form = open_reopened_sample(launch, sample)
    expect(form.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_visible()
    expect(field(form, "Collection location")).to_have_value(location)
    delivery_id = form.locator('input[name="delivery_id"]').input_value()

    with launch.context.expect_event(
        "request",
        predicate=lambda request: (
            request.method == "POST"
            and request.url.endswith(reverse("field:collection-status"))
            and bool(request.post_data_json.get("entries"))
        ),
    ) as status_check:
        connected = open_field_connected(launch)
    saved = connected.get_by_role("region", name="Saved collections")
    saved_sample = saved.get_by_role("link", name=sample.client_sample_id, exact=True)
    expect(saved_sample).to_be_visible()
    expect(saved.get_by_text(READY_TO_SEND)).to_be_visible()
    assert status_check.value.post_data_json == {
        "entries": [
            {
                "submission_id": str(submission.pk),
                "sample_id": str(sample.pk),
                "expected_revision": str(revision),
                "delivery_id": delivery_id,
            }
        ]
    }
    saved_sample.click()
    dialog = connected.get_by_role("dialog", name="Record collection")
    expect(dialog.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_visible()
    expect(dialog.locator('input[name="delivery_id"]')).to_have_value(delivery_id)
    amended_location = "Synthetic field station corrected after local review"
    field(dialog, "Collection location").fill(amended_location)
    expect(dialog.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_hidden()
    expect(dialog.get_by_text("Changes have not been saved to this device.")).to_be_visible()
    save_collection_on_device(dialog)

    connected.goto(reverse("field:device"))
    expect(saved_sample).to_be_visible()
    expect(saved.get_by_text(READY_TO_SEND)).to_have_count(0)
    saved_sample.click()
    expect(field(dialog, "Collection location")).to_have_value(amended_location)
    expect(dialog.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_hidden()
    dialog.get_by_role("button", name=MARK_READY, exact=True).click()
    expect(dialog.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_visible()
    expect(dialog.locator('input[name="delivery_id"]')).to_have_value(delivery_id)
    assert collection_posts == []
    sample.refresh_from_db()
    submission.refresh_from_db()
    assert sample.collected_at is None
    assert submission.revision == revision
    assert not FieldCollectionDelivery.objects.exists()

    dialog.get_by_role("button", name="Send saved collection", exact=True).click()
    expect(connected.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    assert len(collection_posts) == 1
    assert parse_qs(collection_posts[0].post_data)["delivery_id"] == [delivery_id]
    wait_for_local_collection_count(connected, 0)
    sample.refresh_from_db()
    submission.refresh_from_db()
    assert sample.collection_location == amended_location
    assert sample.collected_at == datetime(2025, 1, 15, 16, 45, tzinfo=UTC)
    assert submission.revision == revision + 1
    assert FieldCollectionDelivery.objects.filter(delivery_id=delivery_id).exists()


@pytest.mark.parametrize(
    "surface", ["field:device", "field:planned-samples", "field:prepare-shipment"]
)
def test_send_only_the_selected_ready_collection_from_saved_collections(
    page: Page, demo: Lab, planned_samples, surface: str
):
    sample, ready_sibling, unfinished, _ = planned_samples
    submission = sample.submission
    submission.refresh_from_db()
    revision = submission.revision
    sample.collection_type = "composite"
    sample.save(update_fields=["collection_type"])
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    status_url = reverse("field:collection-status")
    page.context.grant_permissions(["geolocation"])
    page.context.set_geolocation({"latitude": 35.125, "longitude": -91.25, "accuracy": 6.25})
    open_planned_samples(page, demo)

    dialog = page.get_by_role("dialog", name="Record collection")
    for sibling in (ready_sibling, unfinished):
        open_sample(page, sibling)
        if sibling == ready_sibling:
            field(dialog, "Collected at").fill("2025-01-15T08:45")
            dialog.get_by_role("button", name=MARK_READY, exact=True).click()
            expect(dialog.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_visible()
        else:
            field(dialog, "Collection location").fill("Synthetic unfinished observation")
            save_collection_on_device(dialog)
        dialog.get_by_role("button", name="Close form", exact=True).click()

    open_sample(page, sample)
    with page.expect_response(
        lambda response: (
            response.url.endswith(status_url)
            and response.request.post_data_json.get("clock_check") is True
        )
    ) as checked:
        dialog.get_by_role("button", name="Check device clock", exact=True).click()
    clock_check = checked.value.json()
    expect(dialog.locator("[data-field-collection-clock-reading]")).to_be_visible()
    dialog.get_by_role("button", name="Capture device position", exact=True).click()
    expect(dialog.locator("[data-field-position-reading]")).to_be_visible()
    position = json.loads(dialog.locator('input[name="device_position"]').input_value())
    pick(field(dialog, "Collection time zone"), "America/Los_Angeles")
    field(dialog, "Collection started at").fill("2024-11-03T01:15")
    field(dialog, "Collected at").fill("2024-11-03T01:45")
    field(dialog, "Collector").fill("Example field sampler")
    field(dialog, "Collection location").fill("Synthetic composite location")
    dialog.get_by_role("group", name="Collection start occurrence").get_by_role(
        "radio", name=re.compile(r"First occurrence .*UTC-07:00")
    ).check()
    dialog.get_by_role("group", name="Collected time occurrence").get_by_role(
        "radio", name=re.compile(r"Second occurrence .*UTC-08:00")
    ).check()
    dialog.get_by_role("button", name=MARK_READY, exact=True).click()
    expect(dialog.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_visible()
    delivery_id = dialog.locator('input[name="delivery_id"]').input_value()
    site_times = {
        name: dialog.locator(f'[name="{name}"]').input_value()
        for name in ("collection_started_at", "collected_at")
    }
    wait_for_local_collection_count(page, 3)

    surface_url = reverse(
        surface, args=[submission.pk] if surface == "field:prepare-shipment" else []
    )
    page.goto(surface_url)
    sample_table_name = {
        "field:planned-samples": "Planned samples",
        "field:prepare-shipment": "Uncollected samples",
    }.get(surface)
    if sample_table_name:
        table = page.get_by_role("table", name=sample_table_name)
        sample_link = table.get_by_role("link", name=sample.client_sample_id, exact=True)
        expect(sample_link).to_be_visible()
    saved = page.get_by_role("region", name="Saved collections")
    send = saved.get_by_role("button", name=f"Send collection for {sample.client_sample_id}")
    sibling_send = saved.get_by_role(
        "button", name=f"Send collection for {ready_sibling.client_sample_id}"
    )
    expect(send).to_be_enabled()
    expect(sibling_send).to_be_enabled()
    expect(saved.get_by_role("link", name=unfinished.client_sample_id, exact=True)).to_be_visible()
    expect(saved.get_by_role("button", name="Send collection", exact=False)).to_have_count(2)
    assert not FieldCollectionDelivery.objects.exists()

    dispatch = timezone.now().replace(microsecond=321000)
    page.clock.set_fixed_time(dispatch)
    posts = []
    page.on("request", lambda request: posts.append(request) if request.method == "POST" else None)
    with page.expect_response(lambda response: response.url.endswith(collect_url)) as sent:
        send.press("Enter")
    response = sent.value
    assert response.status == 204
    assert response.headers["x-field-collection-recorded"] == delivery_id
    preflight = next(request for request in posts if request.url.endswith(status_url))
    assert preflight.post_data_json == {
        "entries": [
            {
                "submission_id": str(submission.pk),
                "sample_id": str(sample.pk),
                "expected_revision": str(revision),
                "delivery_id": delivery_id,
            }
        ]
    }
    assert (
        response.request.headers["x-field-collection-scope"]
        == preflight.headers["x-field-collection-scope"]
    )
    payload = parse_qs(response.request.post_data)
    assert_request_clock(payload, dispatch)
    assert json.loads(payload["collection_clock_check"][0])["token"] == clock_check["clock_token"]
    assert json.loads(payload["device_position"][0]) == position
    for name, value in {
        **site_times,
        "delivery_id": delivery_id,
        "expected_revision": str(revision),
        "time_zone": "America/Los_Angeles",
        "collector_name": "Example field sampler",
        "collection_location": "Synthetic composite location",
    }.items():
        assert payload[name] == [value]

    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    expect(page).to_have_url(re.compile(f"{re.escape(surface_url)}$"))
    expect(dialog).to_be_hidden()
    if sample_table_name:
        expect(sample_link).to_have_count(0)
        expect(table.get_by_role("link", name=ready_sibling.client_sample_id)).to_be_visible()
    expect(send).to_have_count(0)
    expect(sibling_send).to_be_enabled()
    expect(saved.get_by_role("link", name=unfinished.client_sample_id, exact=True)).to_be_visible()
    wait_for_local_collection_count(page, 2)
    assert [request.url for request in posts if not request.url.endswith(status_url)] == [
        response.url
    ]
    submission.refresh_from_db()
    assert submission.status == Submission.Status.DRAFT
    assert submission.revision == revision + 1
    sample.refresh_from_db()
    assert sample.collection_started_at == datetime(2024, 11, 3, 8, 15, tzinfo=UTC)
    assert sample.collected_at == datetime(2024, 11, 3, 9, 45, tzinfo=UTC)
    for sibling in (ready_sibling, unfinished):
        sibling.refresh_from_db()
        assert sibling.collected_at is None
    delivery = FieldCollectionDelivery.objects.get()
    assert str(delivery.delivery_id) == delivery_id
    assert delivery.event.after["device_position"] == position
    assert delivery.event.after["collection_clock_check"]["server_now"] == clock_check["server_now"]


def test_mark_prepared_composite_ready_validates_incomplete_observations(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    sample.collection_type = "composite"
    sample.save(update_fields=["collection_type"])
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    disconnect(page)
    open_sample(page, sample)

    dialog = page.get_by_role("dialog", name="Record collection")
    mark_ready = dialog.get_by_role("button", name=MARK_READY, exact=True)
    start = field(dialog, "Collection started at")
    end = field(dialog, "Collected at")
    collector = field(dialog, "Collector")
    location = field(dialog, "Collection location")
    pick(field(dialog, "Collection time zone"), "America/Los_Angeles")
    collector.clear()
    location.clear()
    mark_ready.click()
    expect(dialog.get_by_text(READY_VALIDATION, exact=True)).to_be_visible()
    for control in (start, end, collector, location):
        expect(control).to_have_attribute("aria-invalid", "true")
    expect(start).to_be_focused()
    wait_for_local_collection_count(page, 0)
    save_collection_on_device(dialog)
    wait_for_local_collection_count(page, 1)

    collector.fill("Example field sampler")
    location.fill("Synthetic station where the composite ended")
    start.fill("2024-11-03T01:15")
    end.fill("2024-11-03T01:45")
    start_choices = dialog.get_by_role("group", name="Collection start occurrence")
    end_choices = dialog.get_by_role("group", name="Collected time occurrence")
    mark_ready.click()
    occurrence_error = "Choose an occurrence for the time shown."
    for choices in (start_choices, end_choices):
        first_occurrence = choices.get_by_role("radio", name=re.compile(r"^First occurrence"))
        expect(choices.get_by_text(occurrence_error, exact=True)).to_be_visible()
        expect(first_occurrence).to_have_accessible_description(
            re.compile(re.escape(occurrence_error))
        )
    first_start = start_choices.get_by_role("radio", name=re.compile(r"^First occurrence"))
    expect(first_start).to_be_focused()
    expect(collector).to_have_value("Example field sampler")
    expect(location).to_have_value("Synthetic station where the composite ended")

    start_choices.get_by_role("radio", name=re.compile(r"^Second occurrence")).check()
    end_choices.get_by_role("radio", name=re.compile(r"^First occurrence")).check()
    mark_ready.click()
    expect(dialog.get_by_text("Start must not be after the end time.", exact=True)).to_be_visible()
    end_choices.get_by_role("radio", name=re.compile(r"^Second occurrence")).check()
    mark_ready.click()
    expect(dialog.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_visible()
    dialog.get_by_role("button", name="Close form", exact=True).click()
    open_sample(page, sample)
    expect(dialog.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_visible()
    for choices in (start_choices, end_choices):
        expect(choices.get_by_role("radio", name=re.compile(r"^Second occurrence"))).to_be_checked()
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.only_browser("chromium")
def test_open_prepared_list_tracks_save_and_discard_in_another_tab(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    wait_for_field_launch(page)

    editor = page.context.new_page()
    editor.goto(reverse("field:collect-sample", args=[sample.submission_id, sample.pk]))
    launch = launch_field_offline(page)
    editor.bring_to_front()
    prepared_sample = offline_sample(launch, sample)
    expect(prepared_sample).to_be_visible()
    expect(prepared_sample).to_have_accessible_description("")
    field(editor, "Collected at").fill("2025-01-15T08:45")
    field(editor, "Collection location").fill("Synthetic marker saved from another tab")
    save_collection_on_device(editor)
    expect(prepared_sample).to_have_accessible_description(SAVED_COLLECTION_STATUS)

    editor.context.set_offline(False)
    editor.get_by_role("button", name="Discard saved collection", exact=True).click()
    editor.get_by_role("button", name="Discard", exact=True).click()
    expect(prepared_sample).to_have_accessible_description("")
    expect(prepared_sample).to_be_visible()
    # The editor reloads after discard. The launch tab stays open and shares its IndexedDB.
    wait_for_local_collection_count(launch, 0)
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.only_browser("chromium")
def test_prepared_samples_stay_available_if_saved_status_cannot_be_read(
    page: Page, demo: Lab, planned_samples
):
    sample, another = planned_samples[:2]
    location = "Synthetic marker saved before the status lookup failed"
    open_planned_samples(page, demo)
    prepare_samples(page, sample, another)
    wait_for_field_launch(page)
    launch = launch_field_offline(page)
    save_reopened_observation(launch, sample, location)

    launch.context.add_init_script("""const get = IDBObjectStore.prototype.get;
        IDBObjectStore.prototype.get = function (...args) {
            const request = get.apply(this, args);
            if (this.name === 'drafts' && this.transaction.objectStoreNames.contains('prepared')) {
                request.addEventListener('success', () => this.transaction.abort(), { once: true });
            }
            return request;
        };""")
    launch = launch_field_offline(launch)
    expect(launch.locator("[data-field-offline-status]")).to_contain_text(
        "Saved collection status is unavailable."
    )
    expect(offline_sample(launch, sample)).to_be_visible()
    expect(offline_sample(launch, another)).to_be_visible()
    expect(launch.get_by_text(SAVED_COLLECTION_STATUS, exact=True)).to_have_count(0)
    form = open_reopened_sample(launch, sample)
    expect(field(form, "Collection location")).to_have_value(location)
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.only_browser("chromium")
def test_reopened_bottle_lookup_opens_a_prepared_plan_and_recovers_from_misses(
    page: Page, demo: Lab, planned_samples
):
    first, target, unprepared, _ = planned_samples
    submission = target.submission
    submission.refresh_from_db()
    code = f"PLN-{submission.pk}-{target.pk}-02"
    open_planned_samples(page, demo)
    prepare_samples(page, first, target)
    wait_for_field_launch(page)

    launch = launch_field_offline(page)
    assert launch.context.pages == [launch]
    lookup = reopened_bottle_lookup(launch)
    bottle = field(lookup, "Planned bottle code")
    status = launch.locator("#prepared-bottle-status")
    open_prepared = lookup.get_by_role("button", name="Open prepared sample", exact=True)
    plan = launch.get_by_role("region", name="Collection plan")
    launch_url = launch.url
    requests = []

    def track_request(request):
        if request.is_navigation_request() or request.resource_type in {"fetch", "xhr"}:
            requests.append(request.url)

    launch.on("request", track_request)

    for unknown in (
        f"PLN-{submission.pk}-{unprepared.pk}-02",
        f"PLN-{submission.pk}-{target.pk}-99",
    ):
        bottle.clear()
        open_prepared.click()
        expect(status).to_contain_text("Enter the full code printed on the bottle label.")
        expect(bottle).to_be_focused()
        bottle.fill(unknown)
        bottle.press("Enter")
        expect(status).to_contain_text("No prepared sample matches this bottle code.")
        expect(bottle).to_have_value(unknown)
        expect(bottle).to_be_focused()
        expect(plan).to_be_hidden()
        expect(offline_sample(launch, first)).to_be_visible()
        expect(offline_sample(launch, target)).to_be_visible()

    # A keyboard scanner sends the characters followed by Enter.
    bottle.clear()
    bottle.press_sequentially(code)
    bottle.press("Enter")
    expect(plan.get_by_role("cell", name=code, exact=True)).to_be_visible()
    expect(plan).to_contain_text(f"Draft revision {submission.revision}.")
    expect(
        launch.get_by_role("status").filter(has_text="Compare the printed label")
    ).to_contain_text(f"draft revision {submission.revision}")
    form = launch.locator("[data-field-offline-form]")
    expect(field(form, "Collection location")).to_have_value(target.collection_location)
    expect(form.get_by_role("button", name="Save on this device", exact=True)).to_be_enabled()

    launch.get_by_role("button", name="Back to prepared samples", exact=True).click()
    expect(bottle).to_be_focused()
    expect(bottle).to_have_value("")
    expect(offline_sample(launch, first)).to_be_visible()
    expect(offline_sample(launch, target)).to_be_visible()
    open_reopened_sample(launch, first)
    expect(plan).to_contain_text(FIELD_NOTES)
    expect(launch).to_have_url(launch_url)
    assert requests == []


@pytest.mark.only_browser("chromium")
def test_reopened_bottle_lookup_keeps_an_older_plan_without_codes_openable(
    page: Page, demo: Lab, planned_samples
):
    older, current, *_ = planned_samples
    open_planned_samples(page, demo)
    prepare_samples(page, older, current)
    wait_for_field_launch(page)
    # Reproduce an older serialized plan by removing its bottle metadata while
    # retaining the sign-in, preparation window and observations form.
    device = FieldDevice.objects.get(owner=older.submission.created_by)
    page.evaluate(
        """key => new Promise((resolve, reject) => {
            const opening = indexedDB.open('vr-field-collections');
            opening.onerror = () => reject(opening.error);
            opening.onsuccess = () => {
                const db = opening.result;
                const tx = db.transaction('prepared', 'readwrite');
                tx.oncomplete = () => resolve();
                tx.onabort = () => reject(tx.error);
                const store = tx.objectStore('prepared');
                const read = store.get(key);
                read.onsuccess = () => {
                    const record = read.result;
                    if (!record) {
                        reject(new Error('The sample has no durable prepared plan'));
                        return;
                    }
                    const template = document.createElement('template');
                    template.innerHTML = record.html;
                    const form = template.content.querySelector('[data-field-collection]');
                    const plan = JSON.parse(form.dataset.savedPlan);
                    for (const container of plan.containers) delete container.bottle_codes;
                    form.dataset.savedPlan = JSON.stringify(plan);
                    store.put({...record, html: template.innerHTML});
                };
                db.close();
            };
        })""",
        [collection_scope(device), str(older.submission_id), str(older.pk)],
    )

    launch = launch_field_offline(page)
    lookup = reopened_bottle_lookup(launch)
    bottle = field(lookup, "Planned bottle code")
    bottle.fill(f"PLN-{older.submission_id}-{older.pk}-01")
    bottle.press("Enter")
    expect(launch.locator("#prepared-bottle-status")).to_contain_text(
        "No prepared sample matches this bottle code."
    )
    older_form = open_reopened_sample(launch, older)
    expect(older_form.get_by_role("region", name="Collection plan")).to_contain_text(FIELD_NOTES)
    expect(older_form.get_by_role("button", name="Save on this device", exact=True)).to_be_enabled()

    launch.get_by_role("button", name="Back to prepared samples", exact=True).click()
    code = f"PLN-{current.submission_id}-{current.pk}-01"
    bottle.fill(code)
    bottle.press("Enter")
    plan = launch.get_by_role("region", name="Collection plan")
    expect(plan.get_by_role("cell", name=code, exact=True)).to_be_visible()


@pytest.mark.only_browser("chromium")
def test_reopened_offline_observation_cannot_deliver_against_a_changed_plan(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    submission = sample.submission
    submission.refresh_from_db()
    location = "Synthetic creek marker from the previous draft revision"
    updated_notes = "Use the marked gate at the revised station."
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    wait_for_field_launch(page)
    launch = launch_field_offline(page)

    submissions.save_sample(
        actor=submission.created_by,
        submission_id=submission.pk,
        expected_revision=submission.revision,
        sample_id=sample.pk,
        tests=list(sample.tests.all()),
        containers=list(sample.containers.values("description", "preservation", "quantity")),
        client_sample_id=sample.client_sample_id,
        matrix=sample.matrix,
        collection_type=sample.collection_type,
        field_notes=updated_notes,
    )
    code = f"PLN-{submission.pk}-{sample.pk}-01"
    bottle = field(reopened_bottle_lookup(launch), "Planned bottle code")
    bottle.fill(f"  {code.lower()}  ")
    bottle.press("Enter")
    plan = launch.get_by_role("region", name="Collection plan")
    expect(plan).to_contain_text(f"Draft revision {submission.revision}.")
    expect(plan).to_contain_text(FIELD_NOTES)
    expect(plan.get_by_role("cell", name=code, exact=True)).to_be_visible()
    form = launch.locator("[data-field-offline-form]")
    pick(field(form, "Collection time zone"), "America/Los_Angeles")
    field(form, "Collected at").fill("2025-01-15T08:45")
    field(form, "Collection location").fill(location)
    save_collection_on_device(form)

    launch.context.set_offline(False)
    launch.get_by_role("link", name="Review current collection online", exact=True).click()
    expect(launch.get_by_role("region", name="Collection plan")).to_contain_text(updated_notes)
    expect(field(launch, "Collection location")).to_have_value(location)
    expect(launch.get_by_role("button", name="Send saved collection", exact=True)).to_be_disabled()
    wait_for_local_collection_count(launch, 1)
    sample.refresh_from_db()
    assert sample.collected_at is None
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.only_browser("chromium")
def test_offline_field_restart_keeps_plans_and_drafts_private_after_account_change(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    coworker = make_user(
        "e2e_offline_launch_coworker", demo.password, client=sample.submission.client
    )
    location = "Synthetic marker saved before changing browser accounts"
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    wait_for_field_launch(page)
    launch = launch_field_offline(page)
    form = open_reopened_sample(launch, sample)
    field(form, "Collected at").fill("2025-01-15T08:45")
    field(form, "Collector").fill("Example field sampler")
    field(form, "Collection location").fill(location)
    form.get_by_role("button", name=MARK_READY, exact=True).click()
    expect(form.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_visible()

    device = open_field_connected(launch)
    sign_out(device, "^demo_client")
    launch = launch_field_offline(device)
    status = launch.locator("[data-field-offline-status]")
    expect(status).to_contain_text("Sign in again")
    expect(offline_sample(launch, sample)).to_have_count(0)
    expect(launch.get_by_text(SAVED_COLLECTION_STATUS, exact=True)).to_have_count(0)
    expect(reopened_bottle_lookup(launch)).to_be_hidden()
    wait_for_local_collection_count(launch, 1)

    device = open_field_connected(launch)
    sign_in(device, coworker.username, demo.password, visit=False)
    expect(device.get_by_role("heading", name="Field device", level=1)).to_be_visible()
    field(device, "Device name").fill("Coworker offline launch tablet")
    device.get_by_role("button", name="Register this browser").click()
    expect(device.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    saved = device.get_by_role("region", name="Saved collections")
    expect(saved.get_by_text(READY_TO_SEND)).to_have_count(0)
    wait_for_field_launch(device)
    launch = launch_field_offline(device)
    expect(launch.locator("[data-field-offline-status]")).to_contain_text(
        "No field work is prepared on this device."
    )
    expect(offline_sample(launch, sample)).to_have_count(0)
    expect(launch.get_by_text(SAVED_COLLECTION_STATUS, exact=True)).to_have_count(0)
    expect(reopened_bottle_lookup(launch)).to_be_hidden()
    wait_for_local_collection_count(launch, 1)

    device = open_field_connected(launch)
    sign_out(device)
    device.goto(reverse("field:device"))
    sign_in(device, "demo_client", demo.password, visit=False)
    saved = device.get_by_role("region", name="Saved collections")
    expect(saved.get_by_text(READY_TO_SEND)).to_be_visible()
    saved.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    dialog = device.get_by_role("dialog", name="Record collection")
    expect(field(dialog, "Collection location")).to_have_value(location)
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.only_browser("chromium")
def test_expired_offline_grant_keeps_unsaved_observations_visible_for_copying(
    page: Page, demo: Lab, planned_samples, settings
):
    sample = planned_samples[0]
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    wait_for_field_launch(page)
    launch = launch_field_offline(page)
    form = open_reopened_sample(launch, sample)
    location = field(form, "Collection location")
    location.fill("Unsaved creek observation")

    # The browser expires the grant independently of the app's offline timer.
    launch.evaluate(
        """cookie => {
            const expired = Date.now() + 86_401_000;
            Date.now = () => expired;
            document.cookie = cookie + '=; Max-Age=0; Path=/field/';
            window.dispatchEvent(new Event('focus'));
        }""",
        GRANT_COOKIE,
    )
    assert launch.evaluate("vrFieldIdentity.current() === null && !!vrFieldIdentity.signIn()")
    expect(form).to_contain_text("Copy any unsaved details before closing this form.")
    expect(location).to_be_visible()
    expect(location).to_have_value("Unsaved creek observation")
    expect(location).not_to_be_editable()


@pytest.mark.only_browser("chromium")
def test_offline_field_restart_expires_plans_without_losing_saved_observations(
    page: Page, demo: Lab, planned_samples, settings
):
    sample = planned_samples[0]
    coworker = make_user("e2e_expiry_coworker", demo.password, client=sample.submission.client)
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    page.clock.install()
    location = "Synthetic creek marker saved before the offline period ended"
    unsaved = "Synthetic creek marker entered just before expiry"
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    wait_for_field_launch(page)
    launch = launch_field_offline(page)
    save_reopened_observation(launch, sample, location)
    form = launch.locator("[data-field-offline-form]")
    location_field = field(form, "Collection location")
    location_field.fill(unsaved)

    launch.clock.fast_forward(timedelta(days=1, minutes=1) // timedelta(milliseconds=1))
    expect(launch.locator("[data-field-offline-status]")).to_contain_text(
        "Offline access has expired."
    )
    expect(form).to_contain_text("Copy any unsaved details before closing this form.")
    expect(location_field).to_have_value(unsaved)
    expect(location_field).not_to_be_editable()
    expect(form.get_by_role("region", name="Collection plan")).to_be_hidden()
    expect(form.get_by_role("button", name="Save on this device", exact=True)).to_be_hidden()

    expired_launch = launch_field_offline(launch.context.new_page())
    expect(expired_launch.locator("[data-field-offline-status]")).to_contain_text(
        "Offline access has expired."
    )
    expect(offline_sample(expired_launch, sample)).to_have_count(0)
    expect(expired_launch.get_by_text(SAVED_COLLECTION_STATUS, exact=True)).to_have_count(0)
    expect(reopened_bottle_lookup(expired_launch)).to_be_hidden()
    expired_launch.close()
    wait_for_local_collection_count(launch, 1)
    assert not FieldCollectionDelivery.objects.exists()

    launch.context.set_offline(False)
    device = launch.context.new_page()
    device.goto(reverse("field:device"))
    sign_out(device, "^demo_client")
    device.goto(reverse("field:device"))
    sign_in(device, coworker.username, demo.password, visit=False)
    expect(device.get_by_role("heading", name="Field device", level=1)).to_be_visible()
    launch.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(location_field).to_have_count(0)
    wait_for_local_collection_count(launch, 1)

    sign_out(device)
    device.goto(reverse("field:device"))
    sign_in(device, "demo_client", demo.password, visit=False)
    device.get_by_role("region", name="Saved collections").get_by_role(
        "link", name=sample.client_sample_id, exact=True
    ).click()
    dialog = device.get_by_role("dialog", name="Record collection")
    expect(field(dialog, "Collection location")).to_have_value(location)


@pytest.mark.only_browser("chromium")
@pytest.mark.parametrize(
    "implicit_occurrence", [False, True], ids=["explicit-zone", "implicit-zone"]
)
def test_field_database_upgrade_preserves_version_one_observation(
    page: Page, demo: Lab, planned_samples, settings, implicit_occurrence
):
    sample = planned_samples[0]
    submission = sample.submission
    submission.refresh_from_db()
    settings.TIME_ZONE = "America/New_York"
    device_url = reverse("field:device")
    location = "Synthetic location saved by the previous field app"
    collected_at = "2024-11-03T01:45" if implicit_occurrence else "2025-01-15T08:45"
    legacy_occurrence = "2024-11-03T06:45:00+00:00"
    sign_in(page, "demo_client", demo.password)
    expect(page.get_by_role("navigation", name="Portal")).to_be_visible()

    # Register through the real endpoint without loading the new app's database code yet.
    assert page.request.get(device_url).ok
    csrf = next(
        cookie["value"] for cookie in page.context.cookies() if cookie["name"] == "csrftoken"
    )
    assert page.request.post(
        device_url, form={"name": "Legacy field tablet", "csrfmiddlewaretoken": csrf}
    ).ok
    device = FieldDevice.objects.get(owner=submission.created_by)
    delivery_id = str(uuid4())
    revision = str(submission.revision)
    revoked_scope = "f" * 64
    draft = {
        "scope": collection_scope(device),
        "submission_id": str(submission.pk),
        "sample_id": str(sample.pk),
        "delivery_id": delivery_id,
        "expected_revision": revision,
        "version": "1-2-3-4",
        "attempted": False,
        "fields": {
            "delivery_id": delivery_id,
            "expected_revision": revision,
            "time_zone": "America/Los_Angeles",
            "collected_at": collected_at,
            "collection_location": location,
            "collector_name": "Example legacy field sampler",
        },
    }
    if implicit_occurrence:
        del draft["fields"]["time_zone"]
        draft["fields"]["collected_at_occurrence"] = legacy_occurrence
    assert (
        page.evaluate(
            """({ draft, revokedScope }) => new Promise((resolve, reject) => {
            const opening = indexedDB.open('vr-field-collections', 1);
            opening.onerror = () => reject(opening.error);
            opening.onupgradeneeded = () => {
                const db = opening.result;
                const drafts = db.createObjectStore('drafts', {
                    keyPath: ['scope', 'submission_id', 'sample_id'],
                });
                drafts.createIndex('scope', 'scope');
                drafts.put(draft);
                db.createObjectStore('revoked', { keyPath: 'scope' }).put({ scope: revokedScope });
            };
            opening.onsuccess = () => {
                const db = opening.result;
                resolve(db.version);
                db.close();
            };
        })""",
            {"draft": draft, "revokedScope": revoked_scope},
        )
        == 1
    )

    page.goto(device_url)
    saved = page.get_by_role("region", name="Saved collections")
    saved_sample = saved.get_by_role("link", name=sample.client_sample_id, exact=True)
    expect(saved_sample).to_be_visible()
    expect(saved.get_by_text(READY_TO_SEND)).to_have_count(0)
    saved_sample.click()
    dialog = page.get_by_role("dialog", name="Record collection")
    expect(field(dialog, "Collection location")).to_have_value(location)
    expect(field(dialog, "Collected at")).to_have_value(collected_at.replace("T", " "))
    expect(dialog.locator('input[name="delivery_id"]')).to_have_value(delivery_id)
    expect(dialog.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_hidden()
    assert page.evaluate(
        """scope => new Promise((resolve, reject) => {
            const opening = indexedDB.open('vr-field-collections');
            opening.onerror = () => reject(opening.error);
            opening.onsuccess = () => {
                const db = opening.result;
                const record = db.transaction('revoked').objectStore('revoked').get(scope);
                record.onsuccess = () => resolve([db.version, record.result]);
                record.onerror = () => reject(record.error);
                db.close();
            };
        })""",
        revoked_scope,
    ) == [2, {"scope": revoked_scope}]

    if implicit_occurrence:
        zone = dialog.locator('select[name="time_zone"]')
        occurrences = dialog.get_by_role("group", name="Collected time occurrence")
        second_occurrence = occurrences.get_by_role("radio", name=re.compile(r"^Second occurrence"))
        expect(zone).to_have_count(0)
        expect(second_occurrence).to_be_checked()
        expect(second_occurrence).to_have_value(legacy_occurrence)

        mark_ready = dialog.get_by_role("button", name=MARK_READY, exact=True)
        collector = field(dialog, "Collector")
        collector.clear()
        mark_ready.click()
        expect(collector).to_have_attribute("aria-invalid", "true")
        expect(dialog.get_by_text(READY_VALIDATION, exact=True)).to_be_visible()
        expect(zone).to_have_count(0)
        expect(second_occurrence).to_have_value(legacy_occurrence)

        collector.fill(draft["fields"]["collector_name"])
        mark_ready.click()
        expect(dialog.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_visible()
        expect(zone).to_have_value(settings.TIME_ZONE)
        expected_occurrence = f"{settings.TIME_ZONE} {legacy_occurrence}"
        expect(second_occurrence).to_have_value(expected_occurrence)
        assert not FieldCollectionDelivery.objects.exists()

        page.goto(device_url)
        expect(saved.get_by_text(READY_TO_SEND, exact=True)).to_be_visible()
        saved_sample.click()
        expect(dialog.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_visible()
        expect(second_occurrence).to_be_checked()
        expect(second_occurrence).to_have_value(expected_occurrence)
        collection_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
        with page.expect_request(
            lambda request: request.method == "POST" and request.url.endswith(collection_url)
        ) as send:
            dialog.get_by_role("button", name="Send saved collection", exact=True).click()
        payload = parse_qs(send.value.post_data)
        assert payload["time_zone"] == [settings.TIME_ZONE]
        assert payload["collected_at_occurrence"] == [expected_occurrence]
        expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
        sample.refresh_from_db()
        assert sample.collected_at == datetime.fromisoformat(legacy_occurrence)
        assert FieldCollectionDelivery.objects.filter(delivery_id=delivery_id).exists()


@pytest.mark.only_browser("chromium")
def test_offline_field_restart_hides_plans_after_device_revocation(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    wait_for_field_launch(page)
    launch = launch_field_offline(page)
    save_reopened_observation(launch, sample, "Synthetic creek marker before revocation")

    registration = FieldDevice.objects.get(owner=sample.submission.created_by)
    field_devices.revoke_device(
        actor=User.objects.get(username="demo_custodian"),
        pk=registration.pk,
        reason="Retired tablet.",
    )
    device = open_field_connected(launch)
    expect(device.locator(".vr-page-meta .vr-status")).to_have_text("Revoked")
    wait_for_local_collection_count(device, 0)
    launch = launch_field_offline(device)
    expect(offline_sample(launch, sample)).to_have_count(0)
    expect(launch.locator("[data-field-offline-status]")).to_contain_text(
        re.compile("Sign in again|revoked|No field work is prepared", re.I)
    )
    expect(reopened_bottle_lookup(launch)).to_be_hidden()
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.only_browser("chromium")
def test_field_worker_falls_back_only_for_its_launch_path(page: Page, demo: Lab, planned_samples):
    sample = planned_samples[0]
    submission = sample.submission
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    wait_for_field_launch(page)

    launch = launch_field_offline(page)
    expect(offline_sample(launch, sample)).to_be_visible()
    assert launch.evaluate(
        "path => fetch(path).then(() => false, () => true)", reverse("field:device")
    )
    cached_paths = launch.evaluate("""async () => {
        const paths = [];
        for (const name of await caches.keys()) {
            const cache = await caches.open(name);
            paths.push(...(await cache.keys()).map(request => new URL(request.url).pathname));
        }
        return paths;
    }""")
    shell_path = reverse("field:offline-shell")
    assert shell_path in cached_paths
    assert all(path == shell_path or path.startswith("/static/") for path in cached_paths)
    for path in (
        reverse("field:device") + "?from=queue",
        reverse("field:planned-samples"),
        reverse("field:collect-sample", args=[submission.pk, sample.pk]),
        reverse("client_commercial:submission-detail", args=[submission.pk]),
        reverse("client_commercial:invoice-list"),
        reverse("client_commercial:invoice-pdf", args=[1]),
    ):
        with pytest.raises(Error, match="net::ERR_INTERNET_DISCONNECTED|net::ERR_FAILED"):
            launch.goto(path)


@pytest.mark.parametrize("planned_samples", [28], indirect=True)
def test_prepare_shipment_across_pages_and_retry_only_missing_plans(
    page: Page, demo: Lab, planned_samples
):
    first, *_, interrupted, no_tests = planned_samples
    submission = first.submission
    submission.refresh_from_db()
    original_revision = submission.revision
    prepare = open_shipment(page, demo, submission)
    table = page.get_by_role("table", name="Uncollected samples")
    incomplete_row = table.get_by_role("row").filter(has_text=no_tests.client_sample_id)
    expect(incomplete_row).to_contain_text("No tests requested")
    retried_url = reverse("field:collect-sample", args=[submission.pk, interrupted.pk])
    requests = []
    page.on("request", lambda r: requests.append(r.url) if r.url.endswith("/collect/") else None)
    page.route(f"**{retried_url}", lambda route: route.abort(), times=1)
    prepare.click()
    status = page.locator("[data-field-preparation-status]")
    expect(status).to_contain_text("26 of 27 eligible samples ready offline.", timeout=30_000)
    expect(status).to_contain_text("retry the remaining samples")
    assert len(requests) == 27
    expect(table.get_by_text("Ready offline", exact=True).filter(visible=True)).to_have_count(26)
    expect(incomplete_row.get_by_text("Ready offline", exact=True)).to_have_count(0)

    disconnect(page)
    table.get_by_role("link", name=first.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    field(dialog, "Collection location").fill("Synthetic south bank")
    save_collection_on_device(dialog)
    dialog.get_by_role("button", name="Close form", exact=True).click()
    table.get_by_role("link", name=interrupted.client_sample_id, exact=True).click()
    expect(page.get_by_text(UNPREPARED, exact=True)).to_be_visible()
    page.get_by_role("button", name="Close form", exact=True).click()
    assert len(requests) == 27

    page.context.set_offline(False)
    prepare.click()
    expect(status).to_have_text("27 of 27 eligible samples ready offline.")
    expect(prepare).to_be_disabled()
    assert len(requests) == 28 and requests[-1].endswith(retried_url)
    incomplete_row.get_by_role("link", name=no_tests.client_sample_id, exact=True).click()
    expect(dialog.get_by_role("link", name="Edit sample", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Close form", exact=True).click()
    expect(status).to_have_text("27 of 27 eligible samples ready offline.")
    disconnect(page)
    table.get_by_role("link", name=interrupted.client_sample_id, exact=True).click()
    expect(field(dialog, "Collection location")).to_have_value(interrupted.collection_location)
    expect(dialog.get_by_role("region", name="Collection plan")).to_contain_text(
        f"Draft revision {original_revision}."
    )
    wait_for_local_collection_count(page, 1)
    submission.refresh_from_db()
    assert submission.revision == original_revision
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.parametrize("change", ["revision", "removed", "no_tests"])
def test_changed_shipment_clears_partial_preparation(
    page: Page, demo: Lab, planned_samples, change
):
    first, _, interrupted, no_tests = planned_samples
    submission = first.submission
    prepare = open_shipment(page, demo, submission)
    retried_url = reverse("field:collect-sample", args=[submission.pk, interrupted.pk])
    page.route(f"**{retried_url}", lambda route: route.abort(), times=1)
    prepare.click()
    status = page.locator("[data-field-preparation-status]")
    expect(status).to_contain_text("2 of 3 eligible samples ready offline.")

    if change == "no_tests":
        interrupted.tests.clear()  # Its real collection page now lacks an entry form.
    else:
        submission.refresh_from_db()
        submissions.delete_sample(
            actor=submission.created_by,
            submission_id=submission.pk,
            sample_id=interrupted.pk if change == "removed" else no_tests.pk,
            expected_revision=submission.revision,
        )
    prepare.click()
    expect(status).to_contain_text("The shipment changed. Reload this page while connected")
    expect(prepare).to_be_disabled()
    table = page.get_by_role("table", name="Uncollected samples")
    ready = table.get_by_text("Ready offline", exact=True).first
    expect(ready).to_be_hidden()
    disconnect(page)
    table.get_by_role("link", name=first.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("The shipment changed.")
    expect(dialog.get_by_role("button", name="Save on this device", exact=True)).to_have_count(0)


def test_shipment_bottle_lookup_opens_only_prepared_forms_and_returns_to_scan(
    page: Page, demo: Lab, planned_samples
):
    first, target, interrupted, no_tests = planned_samples
    submission = target.submission
    submission.refresh_from_db()
    labels = {label.code for label in planned_labels(submission)}
    code = f"PLN-{submission.pk}-{target.pk}-02"
    assert code in labels
    other_shipment = Submission.objects.get(coc_reference="TC-COC-2026-0302")
    other_code = planned_labels(other_shipment)[0].code
    prepare = open_shipment(page, demo, submission)
    shipment_url = page.url
    lookup = shipment_bottle_lookup(page)
    bottle = lookup.get_by_label("Planned bottle code", exact=True)
    status = page.locator("[data-field-shipment-bottle-status]")
    open_prepared = lookup.get_by_role("button", name="Open prepared sample", exact=True)
    table = page.get_by_role("table", name="Uncollected samples")
    dialog = page.get_by_role("dialog", name="Record collection")
    plan = dialog.get_by_role("region", name="Collection plan")
    expect(bottle).to_be_disabled()
    expect(open_prepared).to_be_disabled()
    expect(status).to_contain_text("Prepare this shipment in this tab")
    wait_for_field_launch(page)
    disconnect(page)
    expect(status).to_contain_text("Reconnect and prepare this shipment")
    page.context.set_offline(False)
    expect(bottle).to_be_disabled()

    interrupted_url = reverse("field:collect-sample", args=[submission.pk, interrupted.pk])
    page.route(f"**{interrupted_url}", lambda route: route.abort(), times=1)
    prepare.click()
    expect(table.get_by_text("Ready offline", exact=True).filter(visible=True)).to_have_count(2)
    expect(bottle).to_be_enabled()
    expect(bottle).to_have_accessible_description(
        re.compile("Compare the printed label revision.*only forms prepared for this shipment")
    )
    rejected = (
        other_code,
        f"PLN-{submission.pk}-{interrupted.pk}-02",
        f"PLN-{submission.pk}-{no_tests.pk}-02",
        f"PLN-{submission.pk}-{target.pk}-99",
        code[:-1],
    )
    navigation = []
    requests = []

    def track_request(request):
        if request.is_navigation_request():
            navigation.append(request)
        if request.url.endswith("/collect/"):
            requests.append(request)

    page.on("request", track_request)
    bottle.fill(other_code)
    bottle.press("Enter")
    expect(status).to_contain_text("No form prepared for this shipment matches")
    expect(page).to_have_url(shipment_url)
    assert requests == []

    bottle.fill(f" {code.lower()} ")
    bottle.press("Enter")
    expect(plan.get_by_role("cell", name=code, exact=True)).to_be_visible()
    expect(dialog.locator("[data-field-prepared]")).to_have_count(0)
    expect(plan).to_contain_text(f"Draft revision {submission.revision}.")
    assert len(requests) == 1
    assert requests[0].headers["x-field-collection-scope"]
    dialog.press("Escape")
    expect(bottle).to_be_focused()

    disconnect(page)
    bottle.clear()
    open_prepared.click()
    expect(status).to_have_text("Enter the full code printed on the bottle label.")
    for value in rejected:
        bottle.fill(value)
        bottle.press("Enter")
        expect(status).to_contain_text("No form prepared for this shipment matches")
        expect(bottle).to_have_value(value)
        expect(bottle).to_be_focused()
        expect(bottle).to_have_attribute("aria-invalid", "true")
        expect(table.get_by_text("Ready offline", exact=True).filter(visible=True)).to_have_count(2)
        expect(table.get_by_role("link")).to_have_count(4)
        expect(page.get_by_role("dialog")).to_be_hidden()

    # Keyboard scanners send the complete code and press Enter.
    bottle.press_sequentially(code)
    bottle.press("Enter")
    expect(plan.get_by_role("cell", name=code, exact=True)).to_be_visible()
    expect(dialog.locator("[data-field-prepared]")).to_have_count(1)
    expect(field(dialog, "Collection location")).to_have_value(target.collection_location)
    expect(dialog.get_by_role("button", name="Save on this device", exact=True)).to_be_enabled()
    dialog.press("Escape")
    expect(bottle).to_be_focused()
    assert bottle.evaluate(
        "input => input.selectionStart === 0 && input.selectionEnd === input.value.length"
    )
    first_code = f"PLN-{submission.pk}-{first.pk}-01"
    bottle.press_sequentially(first_code)
    bottle.press("Enter")
    expect(plan.get_by_role("cell", name=first_code, exact=True)).to_be_visible()
    expect(plan).to_contain_text(FIELD_NOTES)
    dialog.press("Escape")
    expect(bottle).to_be_focused()
    assert len(requests) == 1 and not navigation

    page.context.set_offline(False)
    expect(open_prepared).to_be_enabled()
    prepare.click()
    expect(table.get_by_text("Ready offline", exact=True).filter(visible=True)).to_have_count(3)
    interrupted_code = f"PLN-{submission.pk}-{interrupted.pk}-02"
    bottle.fill(interrupted_code)
    bottle.press("Enter")
    expect(plan.get_by_role("cell", name=interrupted_code, exact=True)).to_be_visible()
    expect(dialog.locator("[data-field-prepared]")).to_have_count(0)
    expect(page).to_have_url(shipment_url)


@pytest.mark.parametrize("change", ["revision", "collected", "revoked"])
def test_connected_shipment_bottle_lookup_rechecks_the_plan(
    page: Page, demo: Lab, planned_samples, change
):
    target, _, _, other = planned_samples
    shipment = target.submission
    shipment.refresh_from_db()
    prepare = open_shipment(page, demo, shipment)
    shipment_url = page.url
    prepare.click()
    lookup = shipment_bottle_lookup(page)
    bottle = lookup.get_by_label("Planned bottle code", exact=True)
    expect(bottle).to_be_enabled()
    if change == "revoked":
        field_devices.revoke_device(
            actor=User.objects.get(username="demo_custodian"),
            pk=FieldDevice.objects.get(owner=shipment.created_by).pk,
            reason="Retired tablet.",
        )
        status = "This browser registration was revoked."
    else:
        if change == "revision":
            submissions.delete_sample(
                actor=shipment.created_by,
                submission_id=shipment.pk,
                sample_id=other.pk,
                expected_revision=shipment.revision,
            )
        else:
            target.collected_at = datetime.now(UTC)
            target.save(update_fields=["collected_at"])
        status = "The shipment changed."

    bottle.fill(f"PLN-{shipment.pk}-{target.pk}-01")
    bottle.press("Enter")
    dialog = page.get_by_role("dialog", name="Form unavailable")
    expect(dialog).to_contain_text(status)
    expect(dialog.get_by_role("region", name="Collection plan")).to_have_count(0)
    dialog.press("Escape")
    expect(page).to_have_url(shipment_url)
    if change == "revoked":
        expect(bottle).to_have_count(0)
        expect(page.locator("#field-samples-closed")).to_contain_text(status)
    else:
        expect(bottle).to_be_disabled()
    expect(page.get_by_text("Ready offline", exact=True).first).to_be_hidden()


def test_connected_scanned_form_preserves_unsaved_details_when_the_shipment_changes(
    page: Page, demo: Lab, planned_samples
):
    target, _, _, other = planned_samples
    shipment = target.submission
    shipment.refresh_from_db()
    prepare = open_shipment(page, demo, shipment)
    prepare.click()
    bottle = shipment_bottle_lookup(page).get_by_label("Planned bottle code", exact=True)
    bottle.fill(f"PLN-{shipment.pk}-{target.pk}-01")
    bottle.press("Enter")
    dialog = page.get_by_role("dialog", name="Record collection")
    location = field(dialog, "Collection location")
    observation = "Unsaved location from the scanned collection form"
    location.fill(observation)

    submissions.delete_sample(
        actor=shipment.created_by,
        submission_id=shipment.pk,
        sample_id=other.pk,
        expected_revision=shipment.revision,
    )
    disconnect(page)
    page.context.set_offline(False)
    expect(dialog).to_contain_text("The shipment changed.")
    expect(dialog).to_contain_text("Copy any unsaved details before closing this form.")
    expect(location).to_have_value(observation)
    expect(location).not_to_be_editable()
    expect(dialog.get_by_role("region", name="Collection plan")).to_be_hidden()
    expect(dialog.get_by_role("button", name="Record collection", exact=True)).to_be_hidden()
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.parametrize("failure", ["request", "body", "empty"])
def test_shipment_bottle_lookup_uses_prepared_copy_for_transport_failures(
    page: Page, demo: Lab, planned_samples, failure
):
    target = planned_samples[0]
    shipment = target.submission
    prepare = open_shipment(page, demo, shipment)
    prepare.click()
    bottle = shipment_bottle_lookup(page).get_by_label("Planned bottle code", exact=True)
    expect(bottle).to_be_enabled()
    collect_url = reverse("field:collect-sample", args=[shipment.pk, target.pk])
    if failure == "request":
        page.route(f"**{collect_url}", lambda route: route.abort(), times=1)
    elif failure == "body":
        page.evaluate(
            """url => {
                const original = window.fetch;
                window.fetch = async (...args) => {
                    const response = await original(...args);
                    if (args[0].endsWith(url)) {
                        response.text = () => Promise.reject(new TypeError("Body interrupted"));
                    }
                    return response;
                };
            }""",
            collect_url,
        )
    else:
        page.route(f"**{collect_url}", lambda route: route.fulfill(status=200, body=""), times=1)

    code = f"PLN-{shipment.pk}-{target.pk}-01"
    bottle.fill(code)
    bottle.press("Enter")
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    if failure == "empty":
        expect(dialog).to_contain_text("The collection plan could not be verified.")
        expect(dialog.get_by_role("region", name="Collection plan")).to_have_count(0)
    else:
        expect(dialog.locator("[data-field-prepared]")).to_have_count(1)
        expect(dialog.get_by_role("cell", name=code, exact=True)).to_be_visible()
        expect(dialog.get_by_role("button", name="Save on this device", exact=True)).to_be_enabled()
        expect(dialog.get_by_role("button", name="Record collection", exact=True)).to_be_disabled()


def test_shipment_bottle_lookup_with_ready_forms_without_codes(
    page: Page, demo: Lab, planned_samples
):
    shipment = planned_samples[0].submission
    for sample in planned_samples:
        sample.containers.all().delete()
    prepare = open_shipment(page, demo, shipment)
    prepare.click()
    expect(page.locator("[data-field-preparation-status]")).to_have_text(
        "3 of 3 eligible samples ready offline."
    )
    expect(page.locator("[data-field-shipment-bottle-status]")).to_have_text(
        "No forms prepared in this tab have bottle codes."
    )
    expect(shipment_bottle_lookup(page).get_by_label("Planned bottle code")).to_be_disabled()
    disconnect(page)
    page.get_by_role("link", name=planned_samples[0].client_sample_id, exact=True).click()
    expect(page.get_by_role("dialog", name="Record collection")).to_be_visible()


@pytest.mark.browser_context_args(java_script_enabled=False)
def test_shipment_rows_can_open_collection_without_javascript(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    open_shipment(page, demo, sample.submission)
    expect(shipment_bottle_lookup(page)).to_be_hidden()
    table = page.get_by_role("table", name="Uncollected samples")
    table.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    collect_url = reverse("field:collect-sample", args=[sample.submission_id, sample.pk])
    expect(page).to_have_url(re.compile(f"{re.escape(collect_url)}$"))
    expect(page.get_by_role("heading", name="Record collection", level=1)).to_be_visible()


def test_lookup_opens_only_a_prepared_sample_with_the_full_bottle_code(
    page: Page, demo: Lab, planned_samples
):
    first, target, unprepared, _ = planned_samples
    submission = target.submission
    submission.refresh_from_db()
    code = f"PLN-{submission.pk}-{target.pk}-02"
    open_planned_samples(page, demo)
    toolbar = page.get_by_role("search", name="Filter planned samples")
    bottle = toolbar.get_by_label("Planned bottle code", exact=True)
    expect(toolbar.get_by_role("button", name="Apply", exact=True)).to_be_visible()
    prepare_samples(page, first, target)
    planned_url = page.url
    disconnect(page)
    open_prepared = toolbar.get_by_role("button", name="Open prepared sample", exact=True)
    expect(open_prepared).to_be_enabled()
    expect(toolbar.get_by_role("searchbox", name="Search")).to_be_disabled()

    plan_requests = []

    def record_request(request):
        if request.is_navigation_request() or request.url.endswith("/collect/"):
            plan_requests.append(request.url)

    page.on("request", record_request)
    open_prepared.click()
    expect(page.get_by_text("Enter the full code printed on the bottle label.")).to_be_visible()
    no_match = page.get_by_text(
        "No prepared sample matches this bottle code. Check the label or reconnect "
        "to search all planned samples.",
        exact=False,
    )
    for rejected in (
        code[:-1],
        f"PLN-{submission.pk}-{unprepared.pk}-02",
        f"PLN-{submission.pk}-{target.pk}-99",
    ):
        bottle.fill(rejected)
        bottle.press("Enter")
        expect(no_match).to_be_visible()
        expect(bottle).to_have_value(rejected)
        expect(bottle).to_be_focused()
        expect(page).to_have_url(planned_url)
        expect(page.get_by_role("dialog")).to_be_hidden()

    # A keyboard scanner sends the characters followed by Enter.
    bottle.clear()
    bottle.press_sequentially(code)
    bottle.press("Enter")
    dialog = page.get_by_role("dialog", name="Record collection")
    plan = dialog.get_by_role("region", name="Collection plan")
    expect(plan.get_by_role("cell", name=code, exact=True)).to_be_visible()
    expect(plan).to_contain_text(f"Draft revision {submission.revision}.")
    expect(field(dialog, "Collection location")).to_have_value(target.collection_location)
    expect(dialog.get_by_role("button", name="Save on this device", exact=True)).to_be_enabled()
    expect(page).to_have_url(planned_url)

    dialog.get_by_role("button", name="Close form", exact=True).click()
    expect(bottle).to_be_focused()
    assert bottle.evaluate(
        "input => input.selectionStart === 0 && input.selectionEnd === input.value.length"
    )
    first_code = f"PLN-{submission.pk}-{first.pk}-01"
    bottle.press_sequentially(first_code)
    bottle.press("Enter")
    expect(plan.get_by_role("cell", name=first_code, exact=True)).to_be_visible()
    expect(plan).to_contain_text(FIELD_NOTES)
    assert plan_requests == []


def test_lookup_without_prepared_samples_restores_live_filters_on_reconnect(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    toolbar = page.get_by_role("search", name="Filter planned samples")
    bottle = toolbar.get_by_label("Planned bottle code", exact=True)
    unassigned = f"PLN-{sample.submission_id}-{sample.pk}-99"
    bottle.fill(unassigned)
    bottle.press("Enter")
    expect(page.get_by_text("No planned samples match these filters", exact=True)).to_be_visible()
    empty_url = page.url

    disconnect(page)
    search = toolbar.get_by_role("searchbox", name="Search")
    expect(search).to_be_disabled()
    expect(bottle).to_be_disabled()
    expect(toolbar.get_by_role("button", name="Open prepared sample", exact=True)).to_be_disabled()
    expect(
        page.get_by_text("Reconnect to prepare samples before looking up a bottle offline.")
    ).to_be_visible()
    expect(page).to_have_url(empty_url)

    page.context.set_offline(False)
    expect(search).to_be_enabled()
    expect(toolbar.get_by_role("button", name="Apply", exact=True)).to_be_enabled()
    bottle.clear()
    search.fill(sample.client_sample_id)
    search.press("Enter")
    expect(sample_row(page, sample)).to_be_visible()


def test_prepare_selected_plans_then_save_print_and_deliver(page: Page, demo: Lab, planned_samples):
    sample, second, unselected, missing_tests = planned_samples
    sample.collection_type = "composite"
    sample.planned_collection_on = date(2024, 11, 2)
    sample.save(update_fields=["collection_type", "planned_collection_on"])
    sample.containers.filter(description="250 mL HDPE").update(quantity=2)
    submission = sample.submission
    submission.refresh_from_db()
    submission.carrier = "Synthetic Courier / FIELD-0004"
    submission.cooler_count = 0
    submission.declared_seal_numbers = "0007-A\n<B&08>"
    submission.special_instructions = "Use the <North> gate.\nPack the two bottles together."
    submission.save(
        update_fields=["carrier", "cooler_count", "declared_seal_numbers", "special_instructions"]
    )
    revision = submission.revision
    collect_url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    selected_urls = [
        reverse("field:collect-sample", args=[submission.pk, item.pk]) for item in (sample, second)
    ]
    location = "Synthetic offline location at the access gate"
    collection_zone = "America/Los_Angeles"
    bottle_codes = [f"PLN-{submission.pk}-{sample.pk}-{number:02d}" for number in range(1, 4)]
    containers_and_codes = (
        ("250 mL HDPE", ", ".join(bottle_codes[:2])),
        ("1 L amber glass", bottle_codes[2]),
    )
    started_wall = "2024-11-03 01:50:37.123456"
    started_at = datetime(2024, 11, 3, 8, 50, 37, 123456, tzinfo=UTC)

    page.add_init_script("window.print = () => { document.body.dataset.printInvoked = 'yes'; }")
    open_planned_samples(page, demo)
    prepare = page.get_by_role("button", name=PREPARE, exact=True)
    expect(prepare).to_be_disabled()
    expect(
        sample_row(page, missing_tests).get_by_role(
            "checkbox", name=f"Select {missing_tests.client_sample_id}, no tests requested"
        )
    ).to_be_disabled()
    expect(sample_row(page, missing_tests)).to_contain_text("No tests requested")
    obtained = []
    page.on(
        "request",
        lambda request: (
            obtained.append(request)
            if request.method == "GET" and request.url.endswith("/collect/")
            else None
        ),
    )
    prepare_samples(page, sample, second)
    expect(page.get_by_text("2 samples ready offline.", exact=True)).to_be_visible()
    expect(sample_row(page, unselected).get_by_text("Ready offline", exact=True)).to_be_hidden()
    assert len(obtained) == 2
    assert all(any(request.url.endswith(url) for request in obtained) for url in selected_urls)
    assert all(request.headers["x-vr-form"] == "1" for request in obtained)
    assert all(request.headers.get("x-field-collection-scope") for request in obtained)

    sample.refresh_from_db()
    submission.refresh_from_db()
    assert sample.collected_at is None
    assert submission.revision == revision
    assert not FieldCollectionDelivery.objects.exists()

    disconnect(page)
    expect(prepare).to_be_disabled()
    open_sample(page, unselected)
    expect(page.get_by_text(UNPREPARED, exact=True)).to_be_visible()
    page.get_by_role("button", name="Close form", exact=True).click()

    open_sample(page, sample)
    dialog = page.get_by_role("dialog", name="Record collection")
    plan = dialog.get_by_role("region", name="Collection plan")
    expect(plan).to_contain_text(FIELD_NOTES)
    for label, value in (
        ("Matrix", "Water"),
        ("Sample source", "Surface water"),
        ("Sample type", "Field duplicate"),
        ("Collection type", "Composite"),
        ("Planned collection date", sample.planned_collection_on.isoformat()),
        ("Shipment instructions", submission.special_instructions),
        ("Planned carrier / tracking", submission.carrier),
        ("Declared coolers / packages", "0"),
        ("Declared custody seal numbers", submission.declared_seal_numbers),
    ):
        fact = plan.locator("dl > div").filter(has=page.get_by_text(label, exact=True))
        expect(fact.locator("dd")).to_have_text(value)
    for test in sample.tests.select_related("analyte", "method"):
        expect(plan).to_contain_text(test.analyte.name)
        expect(plan).to_contain_text(test.method.code)
    for container in sample.containers.all():
        row = plan.get_by_role("row").filter(has_text=container.description)
        expect(row.get_by_role("cell", name=str(container.quantity), exact=True)).to_be_visible()
    expect(plan.get_by_text(f"Draft revision {revision}.", exact=False)).to_be_visible()
    for description, codes in containers_and_codes:
        row = plan.get_by_role("row").filter(has_text=description)
        expect(row.get_by_role("cell", name=codes, exact=True)).to_be_visible()
    page.set_viewport_size({"width": 375, "height": 812})
    for _, codes in containers_and_codes:
        mobile_row = plan.locator("[data-field-mobile-bottle-codes]").filter(has_text=codes)
        expect(mobile_row).to_be_visible()
        assert mobile_row.evaluate("""row => {
            const range = document.createRange();
            range.selectNodeContents(row);
            const rects = [...range.getClientRects()].filter(rect => rect.width);
            return rects.length && rects.every(rect =>
                rect.left >= 0 && rect.right <= window.innerWidth
            );
        }""")
    page.set_viewport_size({"width": 1366, "height": 860})
    assert len(obtained) == 2

    zone = field(dialog, "Collection time zone")
    started = field(dialog, "Collection started at")
    collected = field(dialog, "Collected at")
    start_choices = dialog.get_by_role("group", name="Collection start occurrence")
    expect(started).to_have_value("")
    expect(collected).to_have_value("")
    end_choices = dialog.get_by_role("group", name="Collected time occurrence")
    first_start = start_choices.get_by_role(
        "radio", name=re.compile(r"First occurrence .*UTC-07:00")
    )
    second_end = end_choices.get_by_role("radio", name=re.compile(r"Second occurrence .*UTC-08:00"))
    pick(zone, collection_zone)
    started.fill("2025-01-15T08:45")
    collected.fill("2025-01-15T09:45")
    field(dialog, "Collector").fill("Example offline sampler")
    field(dialog, "Collection location").fill(location)
    expect(start_choices).to_be_hidden()
    expect(end_choices).to_be_hidden()

    # The end wall time is earlier, but its chosen occurrence is later in UTC.
    started.fill("2024-11-03T01:45")
    collected.fill("2024-11-03T01:15")
    first_start.check()
    second_end.check()
    started.fill(started_wall.replace(" ", "T"))
    started.press("Tab")
    expect(first_start).not_to_be_checked()
    expect(second_end).to_be_checked()
    first_start.check()

    # Vancouver has the same two offsets at these times. Changing the named zone
    # still requires the sampler to make both choices again.
    pick(zone, "America/Vancouver")
    expect(first_start).not_to_be_checked()
    expect(second_end).not_to_be_checked()
    pick(zone, collection_zone)
    expect(first_start).not_to_be_checked()
    expect(second_end).not_to_be_checked()
    first_start.check()
    second_end.check()
    save_collection_on_device(dialog)
    assert len(obtained) == 2

    print_button = dialog.get_by_role("button", name="Print saved collection", exact=True)
    print_button.press("Enter")
    expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
    page.emulate_media(media="print")
    expect(page.get_by_role("heading", name="Saved field collection", exact=True)).to_be_visible()
    sheet = page.locator("[data-field-print-sheet]")
    for label, value in (
        ("Planned collection date", sample.planned_collection_on.isoformat()),
        ("Shipment instructions", submission.special_instructions),
        ("Collection time zone", collection_zone),
        ("Collection started at", started_wall),
        ("Collection start occurrence", "UTC-07:00"),
        ("Collected at", "2024-11-03 01:15"),
        ("Collected time occurrence", "UTC-08:00"),
    ):
        fact = sheet.locator("dl > div").filter(has=page.get_by_text(label, exact=True))
        expect(fact.locator("dd")).to_have_text(value)
    expect(sheet.get_by_text(location, exact=True)).to_be_visible()
    printed_containers = sheet.get_by_role("table", name="Declared containers")
    expect(sheet.get_by_text(f"Draft revision {revision}", exact=False)).to_be_visible()
    for description, codes in containers_and_codes:
        row = printed_containers.get_by_role("row").filter(has_text=description)
        expect(row.get_by_role("cell", name=codes, exact=True)).to_be_visible()
    for name, value in (
        ("carrier", submission.carrier),
        ("cooler_count", "0"),
        ("declared_seal_numbers", submission.declared_seal_numbers),
    ):
        copies = sheet.locator(f'[data-field-print-shipment-value="{name}"]')
        expect(copies).to_have_count(2)
        for copy in copies.all():
            expect(copy).to_be_visible()
            assert copy.inner_text() == value
    page.emulate_media(media="screen")
    page.evaluate("window.dispatchEvent(new Event('afterprint'))")
    assert not FieldCollectionDelivery.objects.exists()

    context = page.context
    page.close()
    context.set_offline(False)
    reopened = context.new_page()
    reopened.goto(reverse("field:device"))
    saved = reopened.get_by_role("region", name="Saved collections")
    saved.get_by_text("View saved details", exact=True).click()
    for label, value in (
        ("Collection started at", started_wall.replace(" ", "T")),
        ("Collection start occurrence", "UTC-07:00"),
        ("Collected time occurrence", "UTC-08:00"),
    ):
        fact = saved.locator("dl > div").filter(has=reopened.get_by_text(label, exact=True))
        expect(fact.locator("dd")).to_have_text(value)
    saved.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    restored = reopened.get_by_role("dialog", name="Record collection")
    expect(field(restored, "Collection started at")).to_have_value(started_wall)
    expect(field(restored, "Collected at")).to_have_value("2024-11-03 01:15")
    expect(
        restored.get_by_role("group", name="Collection start occurrence").get_by_role(
            "radio", name=re.compile(r"First occurrence .*UTC-07:00")
        )
    ).to_be_checked()
    expect(
        restored.get_by_role("group", name="Collected time occurrence").get_by_role(
            "radio", name=re.compile(r"Second occurrence .*UTC-08:00")
        )
    ).to_be_checked()
    send = restored.get_by_role("button", name="Send saved collection", exact=True)
    expect(send).to_be_enabled()
    with reopened.expect_request(
        lambda request: request.method == "POST" and request.url.endswith(collect_url)
    ) as request:
        send.click()
    body = request.value.post_data
    assert not any(code in body for code in bottle_codes)
    assert {
        "bottle_codes",
        "carrier",
        "cooler_count",
        "declared_seal_numbers",
        "planned_collection_on",
        "special_instructions",
    }.isdisjoint(parse_qs(body))
    expect(reopened.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    expect(sample_row(reopened, sample)).to_have_count(0)
    sample.refresh_from_db()
    submission.refresh_from_db()
    assert sample.collection_started_at == started_at
    assert sample.collected_at == datetime(2024, 11, 3, 9, 15, tzinfo=UTC)
    assert sample.collection_location == location
    assert submission.revision == revision + 1
    delivery = FieldCollectionDelivery.objects.get(event__object_id=str(submission.pk))
    assert delivery.event.action == "submission.sample_collected"
    assert delivery.event.after["sample_id"] == sample.pk
    assert delivery.event.after["time_zone"] == collection_zone
    assert delivery.event.after["collection_started_at"] == started_at.isoformat()


def test_refusing_invalid_offline_collection_times_preserves_the_prior_save(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    sample.collection_type = "composite"
    sample.save(update_fields=["collection_type"])
    # In Los Angeles this is between the two occurrences of 01:30. The browser is in New York.
    page.clock.set_fixed_time(datetime(2024, 11, 3, 9, 0, tzinfo=UTC))
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    disconnect(page)
    open_sample(page, sample)

    dialog = page.get_by_role("dialog", name="Record collection")
    save = dialog.get_by_role("button", name="Save on this device", exact=True)
    started = field(dialog, "Collection started at")
    collected = field(dialog, "Collected at")
    location = field(dialog, "Collection location")
    start_choices = dialog.get_by_role("group", name="Collection start occurrence")
    end_choices = dialog.get_by_role("group", name="Collected time occurrence")
    first_start = start_choices.get_by_role("radio", name=re.compile(r"^First occurrence"))
    second_start = start_choices.get_by_role("radio", name=re.compile(r"^Second occurrence"))
    first_end = end_choices.get_by_role("radio", name=re.compile(r"^First occurrence"))
    second_end = end_choices.get_by_role("radio", name=re.compile(r"^Second occurrence"))
    saved_wall = "2024-11-03 01:30:00.123456"
    saved_location = "Synthetic location at the gate"
    pick(field(dialog, "Collection time zone"), "America/Los_Angeles")

    # The start is still ambiguous. Either occurrence would be after the chosen end time.
    started.fill("2024-11-03 01:45")
    collected.fill(saved_wall)
    first_end.check()
    expect(start_choices.get_by_role("radio", checked=True)).to_have_count(0)
    save_collection_on_device(dialog)

    started.fill(saved_wall)
    first_start.check()
    location.fill(saved_location)
    save_collection_on_device(dialog)

    def reject_save(control, message):
        save.click()
        expect(dialog.get_by_text(message, exact=True)).to_be_visible()
        expect(control).to_have_accessible_description(re.compile(re.escape(message)))
        expect(control).to_have_attribute("aria-invalid", "true")
        expect(control).to_be_focused()

    future = "This time cannot be in the future according to this device’s clock."
    unsaved_location = "Unsaved correction at the outfall"
    location.fill(unsaved_location)
    collected.clear()
    second_start.check()
    reject_save(started, future)
    expect(started).to_have_value(saved_wall)
    expect(collected).to_have_value("")
    expect(second_start).to_be_checked()

    first_start.check()
    collected.fill(saved_wall)
    second_end.check()
    reject_save(collected, future)
    expect(second_end).to_be_checked()

    earlier_end = "2024-11-03 01:30:00.123455"
    collected.fill(earlier_end)
    first_end.check()
    reject_save(started, "Start must not be after the end time.")
    expect(started).to_have_value(saved_wall)
    expect(collected).to_have_value(earlier_end)
    expect(location).to_have_value(unsaved_location)
    assert not FieldCollectionDelivery.objects.exists()

    context = page.context
    page.close()
    context.set_offline(False)
    reopened = context.new_page()
    reopened.goto(reverse("field:device"))
    saved = reopened.get_by_role("region", name="Saved collections")
    saved.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    restored = reopened.get_by_role("dialog", name="Record collection")
    expect(field(restored, "Collection started at")).to_have_value(saved_wall)
    expect(field(restored, "Collected at")).to_have_value(saved_wall)
    expect(field(restored, "Collection location")).to_have_value(saved_location)

    # Delivery still uses the server's clock if the device clock now reads an earlier time.
    reopened.clock.set_fixed_time(datetime(2024, 11, 3, 8, 0, tzinfo=UTC))
    restored.get_by_role("button", name="Send saved collection", exact=True).click()
    expect(reopened.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    sample.refresh_from_db()
    saved_at = datetime(2024, 11, 3, 8, 30, 0, 123456, tzinfo=UTC)
    assert sample.collection_started_at == sample.collected_at == saved_at
    assert sample.collection_location == saved_location


@pytest.mark.parametrize(
    "collection_type, label, zone, gap, before, after",
    [
        pytest.param(
            "grab",
            "Collected at",
            "America/Los_Angeles",
            "2024-03-10 02:30",
            "2024-03-10 01:59",
            "2024-03-10 03:00",
            id="grab-hour-gap",
        ),
        pytest.param(
            "composite",
            "Collection started at",
            "Australia/Lord_Howe",
            "2024-10-06 02:15",
            "2024-10-06 01:59",
            "2024-10-06 02:30",
            id="composite-start-half-hour-gap",
        ),
        pytest.param(
            "composite",
            "Collected at",
            "Australia/Lord_Howe",
            "2024-10-06 02:15",
            "2024-10-06 01:59",
            "2024-10-06 02:30",
            id="composite-end-half-hour-gap",
        ),
    ],
)
def test_offline_save_requires_correcting_a_skipped_local_time(
    page: Page, demo: Lab, planned_samples, collection_type, label, zone, gap, before, after
):
    sample = planned_samples[0]
    sample.collection_type = collection_type
    sample.save(update_fields=["collection_type"])
    page.add_init_script("window.print = () => { document.body.dataset.printInvoked = 'yes'; }")
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    disconnect(page)
    open_sample(page, sample)

    dialog = page.get_by_role("dialog", name="Record collection")
    pick(field(dialog, "Collection time zone"), zone)
    if collection_type == "composite":
        field(dialog, "Collection started at").fill(before)
    field(dialog, "Collected at").fill(after)
    control = field(dialog, label)
    control.fill(before)
    location = field(dialog, "Collection location")
    previous_location = "Synthetic location at the gate"
    location.fill(previous_location)
    save_collection_on_device(dialog)

    new_location = "Synthetic location at the outfall"
    location.fill(new_location)
    control.fill(gap)
    dialog.get_by_role("button", name="Save on this device", exact=True).click()
    error = dialog.get_by_text(SKIPPED_TIME, exact=True)
    expect(error).to_be_visible()
    expect(control).to_have_accessible_description(re.compile(re.escape(SKIPPED_TIME)))
    expect(control).to_have_attribute("aria-invalid", "true")
    expect(control).to_be_focused()
    expect(control).to_have_value(gap)
    expect(location).to_have_value(new_location)

    dialog.get_by_role("button", name="Print saved collection", exact=True).click()
    expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
    page.emulate_media(media="print")
    sheet = page.locator("[data-field-print-sheet]")
    expect(sheet.get_by_text(previous_location, exact=True)).to_be_visible()
    saved_time = sheet.locator("dl > div").filter(has=page.get_by_text(label, exact=True))
    expect(saved_time.locator("dd")).to_have_text(before)
    page.emulate_media(media="screen")
    page.evaluate("window.dispatchEvent(new Event('afterprint'))")

    control.fill(after)
    expect(error).to_be_hidden()
    expect(control).not_to_have_attribute("aria-invalid", "true")
    save_collection_on_device(dialog)
    assert not FieldCollectionDelivery.objects.exists()
    dialog.get_by_role("button", name="Close form", exact=True).click()
    open_sample(page, sample)
    expect(control).to_have_value(after)
    expect(location).to_have_value(new_location)


def test_offline_save_remains_available_when_the_browser_cannot_read_the_site_zone(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    page.add_init_script("""{
        const original = Intl.DateTimeFormat;
        Intl.DateTimeFormat = new Proxy(original, {
            construct(target, [locales, options], newTarget) {
                if (options?.timeZone === 'America/Los_Angeles') {
                    throw new RangeError('Time zone unavailable on this device');
                }
                return Reflect.construct(target, [locales, options], newTarget);
            }
        });
    }""")
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    disconnect(page)
    open_sample(page, sample)

    dialog = page.get_by_role("dialog", name="Record collection")
    pick(field(dialog, "Collection time zone"), "America/Los_Angeles")
    wall = "2024-03-10 02:30"
    collected = field(dialog, "Collected at")
    collected.fill(wall)
    save_collection_on_device(dialog)
    expect(dialog.get_by_text(SKIPPED_TIME, exact=True)).to_be_hidden()
    dialog.get_by_role("button", name="Close form", exact=True).click()
    open_sample(page, sample)
    expect(collected).to_have_value(wall)
    assert not FieldCollectionDelivery.objects.exists()


def test_offline_save_reuses_the_servers_skipped_time_error(page: Page, demo: Lab, planned_samples):
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    open_sample(page, sample)

    dialog = page.get_by_role("dialog", name="Record collection")
    pick(field(dialog, "Collection time zone"), "America/Los_Angeles")
    collected = field(dialog, "Collected at")
    collected.fill("2024-03-10 02:30")
    dialog.get_by_role("button", name="Record collection", exact=True).click()
    error = dialog.get_by_text(SKIPPED_TIME, exact=True)
    expect(error).to_be_visible()

    disconnect(page)
    dialog.get_by_role("button", name="Save on this device", exact=True).click()
    expect(error).to_have_count(1)
    expect(collected).to_have_accessible_description(re.compile(re.escape(SKIPPED_TIME)))
    expect(collected).to_be_focused()
    expect(collected).to_have_value("2024-03-10 02:30")
    wait_for_local_collection_count(page, 0)
    assert not FieldCollectionDelivery.objects.exists()

    collected.fill("2024-03-10 03:00")
    save_collection_on_device(dialog)
    wait_for_local_collection_count(page, 1)


def test_server_occurrence_can_be_saved_and_recovered_with_different_browser_zone_rules(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    # The same wall time repeats in Casablanca under the server's rules and is skipped
    # in Los Angeles. Give this browser the latter rules for the selected site.
    page.context.add_init_script("""{
        const original = Intl.DateTimeFormat;
        Intl.DateTimeFormat = new Proxy(original, {
            construct(target, [locales, options], newTarget) {
                if (options?.timeZone === 'Africa/Casablanca') {
                    options = {...options, timeZone: 'America/Los_Angeles'};
                }
                return Reflect.construct(target, [locales, options], newTarget);
            }
        });
    }""")
    open_planned_samples(page, demo)
    open_sample(page, sample)

    dialog = page.get_by_role("dialog", name="Record collection")
    zone = "Africa/Casablanca"
    wall = "2024-03-10 02:30"
    pick(field(dialog, "Collection time zone"), zone)
    field(dialog, "Collected at").fill(wall)
    occurrences = dialog.get_by_role("group", name="Collected time occurrence")
    expect(occurrences).to_be_hidden()
    dialog.get_by_role("button", name="Record collection", exact=True).click()
    second = occurrences.get_by_role("radio", name=re.compile(r"Second occurrence .*UTC\+00:00"))
    expect(second).to_be_visible()
    disconnect(page)
    save_collection_on_device(dialog)
    expect(second).not_to_be_checked()
    second.check()
    save_collection_on_device(dialog)
    expect(dialog.get_by_role("button", name="Save on this device", exact=True)).to_be_enabled()
    expect(second).to_be_checked()

    context = page.context
    page.close()
    context.set_offline(False)
    reopened = context.new_page()
    reopened.goto(reverse("field:device"))
    reopened.get_by_role("region", name="Saved collections").get_by_role(
        "link", name=sample.client_sample_id, exact=True
    ).click()
    restored = reopened.get_by_role("dialog", name="Record collection")
    expect(field(restored, "Collected at")).to_have_value(wall)
    location = "Synthetic location after recovering a saved occurrence"
    field(restored, "Collection location").fill(location)
    save_collection_on_device(restored)
    restored.get_by_role("button", name="Send saved collection", exact=True).click()
    expect(reopened.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    sample.refresh_from_db()
    assert sample.collected_at == datetime(2024, 3, 10, 2, 30, tzinfo=UTC)
    assert sample.collection_location == location


def test_deliver_two_saved_collections_from_the_same_draft(page: Page, demo: Lab, planned_samples):
    first, second = planned_samples[:2]
    # An older draft can have requested tests but no declared container rows.
    second.containers.all().delete()
    submission = first.submission
    submission.refresh_from_db()
    revision = str(submission.revision)
    open_planned_samples(page, demo)
    prepare_samples(page, first, second)
    disconnect(page)
    delivery_ids = {}
    dialog = page.get_by_role("dialog", name="Record collection")
    for sample in (first, second):
        open_sample(page, sample)
        expect(dialog.locator('input[name="expected_revision"]')).to_have_value(revision)
        delivery_ids[sample.pk] = dialog.locator('input[name="delivery_id"]').input_value()
        field(dialog, "Collected at").fill("2025-01-15T08:45")
        field(dialog, "Collection location").fill(f"Synthetic location {sample.client_sample_id}")
        save_collection_on_device(dialog)
        dialog.get_by_role("button", name="Close form", exact=True).click()
    assert not FieldCollectionDelivery.objects.exists()

    context = page.context
    page.close()
    context.set_offline(False)
    reopened = context.new_page()
    reopened.add_init_script("window.print = () => { document.body.dataset.printInvoked = 'yes'; }")
    reopened.goto(reverse("field:device"))
    saved = reopened.get_by_role("region", name="Saved collections")
    form = reopened.get_by_role("dialog", name="Record collection")
    send = form.get_by_role("button", name="Send saved collection", exact=True)
    for sample in (first, second):
        link = saved.get_by_role("link", name=sample.client_sample_id, exact=True)
        expect(link).to_be_visible()
        if sample == second:
            # A list check cannot vouch for the form that opens later. If its own
            # check cannot reach the server the original save must remain intact.
            status_path = reverse("field:collection-status")
            reopened.route(f"**{status_path}", lambda route: route.abort(), times=1)
            link.click()
            expect(form).to_contain_text("Reconnect and reopen the form")
            expect(send).to_be_disabled()
            form.get_by_role("button", name="Close form", exact=True).click()

        link.click()
        expect(send).to_be_enabled()
        expect(field(form, "Collection location")).to_have_value(
            f"Synthetic location {sample.client_sample_id}"
        )
        if sample == second:
            form.get_by_role("button", name="Print saved collection").click()
            expect(reopened.locator("body")).to_have_attribute("data-print-invoked", "yes")
            reopened.emulate_media(media="print")
            sheet = reopened.locator("[data-field-print-sheet]")
            expect(sheet).to_contain_text(sample.client_sample_id)
            expect(sheet.get_by_text("No containers declared.", exact=True)).to_be_visible()
            expect(sheet.get_by_text("No field notes.", exact=True)).to_be_visible()
            for test in sample.tests.all():
                expect(sheet.get_by_text(requested_test_label(test), exact=True)).to_be_visible()
            source = sheet.locator("dl > div").filter(
                has=reopened.get_by_text("Sample source", exact=True)
            )
            expect(source.locator("dd")).to_have_text("Not stated")
            expect(sheet.locator("[data-field-print-stale]:visible")).to_have_count(0)
            reopened.emulate_media(media="screen")
            reopened.evaluate("window.dispatchEvent(new Event('afterprint'))")

        url = reverse("field:collect-sample", args=[submission.pk, sample.pk])
        with reopened.expect_request(
            lambda request, url=url: request.method == "POST" and request.url.endswith(url)
        ) as request:
            send.click()
        payload = parse_qs(request.value.post_data)
        assert payload["expected_revision"] == [revision]
        assert payload["delivery_id"] == [delivery_ids[sample.pk]]
        expect(reopened.get_by_text("Collection recorded.", exact=True)).to_be_visible()
        expect(sample_row(reopened, sample)).to_have_count(0)
        expect(saved.get_by_role("link", name=sample.client_sample_id, exact=True)).to_have_count(0)

    expect(saved).to_contain_text("No collections are saved on this device.")
    submission.refresh_from_db()
    assert submission.revision == int(revision) + 2
    for sample in (first, second):
        receipt = FieldCollectionDelivery.objects.get(delivery_id=delivery_ids[sample.pk])
        assert receipt.event.after["sample_id"] == sample.pk
        assert (
            receipt.event.after["collection_location"]
            == f"Synthetic location {sample.client_sample_id}"
        )


@pytest.mark.parametrize("surface", ["queue", "shipment"])
def test_expired_offline_window_blocks_opening_a_prepared_plan(
    page: Page, demo: Lab, planned_samples, settings, surface
):
    sample = planned_samples[0]
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    page.clock.install()
    if surface == "shipment":
        open_shipment(page, demo, sample.submission).click()
        table = page.get_by_role("table", name="Uncollected samples")
        row = table.get_by_role("row").filter(has_text=sample.client_sample_id)
        expect(row.get_by_text("Ready offline", exact=True)).to_be_visible()
    else:
        open_planned_samples(page, demo)
        prepare_samples(page, sample)
        row = sample_row(page, sample)
    disconnect(page)
    page.clock.fast_forward(timedelta(days=1, minutes=1) // timedelta(milliseconds=1))

    expect(row.get_by_text("Ready offline", exact=True)).to_be_hidden()
    bottle = page.get_by_label("Planned bottle code", exact=True)
    expect(page.get_by_role("button", name="Open prepared sample", exact=True)).to_be_disabled()
    expect(page.locator("[data-field-preparation-status]")).to_contain_text(
        "Offline access has expired."
    )
    expect(bottle).to_be_visible()
    row.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Form unavailable")
    expect(dialog.get_by_text("Offline access has expired.", exact=False)).to_be_visible()
    expect(dialog.get_by_role("region", name="Collection plan")).to_be_hidden()
    expect(dialog.get_by_role("button", name="Save on this device", exact=True)).to_be_hidden()


def test_expired_observations_can_be_copied_until_registration_is_revoked(
    page: Page, demo: Lab, planned_samples, settings
):
    sample = planned_samples[0]
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    page.clock.install()
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    disconnect(page)
    open_sample(page, sample)
    dialog = page.get_by_role("dialog", name="Record collection")
    location = field(dialog, "Collection location")
    observation = "Unsaved observation at the gate before the offline window expired"
    location.fill(observation)

    page.clock.fast_forward(timedelta(days=1, minutes=1) // timedelta(milliseconds=1))
    expect(dialog).to_contain_text("Offline access has expired.")
    expect(dialog).to_contain_text("Copy any unsaved details before closing this form.")
    expect(location).to_have_value(observation)
    expect(location).not_to_be_editable()
    expect(dialog.get_by_role("region", name="Collection plan")).to_be_hidden()
    expect(dialog.get_by_role("button", name="Save on this device", exact=True)).to_be_hidden()

    registration = FieldDevice.objects.get(owner=sample.submission.created_by)
    field_devices.revoke_device(
        actor=User.objects.get(username="demo_custodian"),
        pk=registration.pk,
        reason="Retired tablet.",
    )
    page.context.set_offline(False)
    expect(dialog).to_contain_text("This browser registration was revoked.")
    expect(location).to_be_hidden()
    dialog.get_by_role("button", name="Close form", exact=True).click()
    disconnect(page)
    expect(page.get_by_role("button", name="Open prepared sample", exact=True)).to_have_count(0)
    expect(page.get_by_role("group", name="Prepare samples for offline use")).to_have_count(0)
    expect(page.locator("#field-samples-closed")).to_contain_text(
        "This browser registration was revoked."
    )


def test_leaving_the_planned_samples_page_ends_preparation(page: Page, demo: Lab, planned_samples):
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    prepare_samples(page, sample)

    page.get_by_role("link", name="Field device", exact=True).click()
    expect(page.get_by_role("heading", name="Field device", level=1)).to_be_visible()
    page.go_back()
    expect(page.get_by_role("heading", name="Planned samples", level=1)).to_be_visible()
    expect(sample_row(page, sample).get_by_text("Ready offline", exact=True)).to_be_hidden()

    disconnect(page)
    open_sample(page, sample)
    expect(page.get_by_text(UNPREPARED, exact=True)).to_be_visible()


def test_prepared_plan_is_available_only_to_its_registered_account(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    coworker = make_user(
        "e2e_prepared_plan_coworker", demo.password, client=sample.submission.client
    )
    queue_url = reverse("field:planned-samples")
    device_url = reverse("field:device")
    open_planned_samples(page, demo)
    prepare_samples(page, sample)

    coworker_tab = page.context.new_page()
    coworker_tab.goto(device_url)
    disconnect(page)
    open_sample(page, sample)
    original_dialog = page.get_by_role("dialog", name="Record collection")
    field(original_dialog, "Collection location").fill(
        "Unsaved observation under the original account"
    )
    page.context.set_offline(False)

    sign_out(coworker_tab, "^demo_client")
    sign_in(coworker_tab, coworker.username, demo.password)
    coworker_tab.goto(queue_url)
    expect(coworker_tab.get_by_role("button", name=PREPARE, exact=True)).to_have_count(0)
    expect(
        coworker_tab.get_by_text("An active browser registration is required", exact=False)
    ).to_be_visible()
    field(coworker_tab, "Device name").fill("Coworker tablet registration")
    coworker_tab.get_by_role("button", name="Register this browser").click()
    expect(coworker_tab.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    coworker_tab.goto(queue_url)
    expect(select_sample(coworker_tab, sample)).to_be_enabled()
    expect(sample_row(coworker_tab, sample).get_by_text("Ready offline", exact=True)).to_be_hidden()

    # The original tab must also clear its ready state once the shared browser
    # session is checked under the other user's credentials.
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(original_dialog).to_contain_text("registration could not be verified")
    expect(original_dialog.get_by_role("region", name="Collection plan")).to_be_hidden()
    expect(field(original_dialog, "Collection location")).to_be_hidden()

    disconnect(coworker_tab)
    open_sample(coworker_tab, sample)
    expect(coworker_tab.get_by_text(UNPREPARED, exact=True)).to_be_visible()
    expect(coworker_tab.get_by_role("region", name="Collection plan")).to_be_hidden()


def test_prepared_plan_with_a_stale_revision_cannot_deliver_saved_collection(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    submission = sample.submission
    submission.refresh_from_db()
    revision = submission.revision
    location = "Synthetic location recorded using the older plan"
    page.add_init_script("window.print = () => { document.body.dataset.printInvoked = 'yes'; }")
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    disconnect(page)

    original_tests = [requested_test_label(test) for test in sample.tests.all()]
    original_containers = list(sample.containers.values_list("description", flat=True))
    soil = submission.samples.get(client_sample_id="TC-SOIL-01")
    revised_notes = "Collect at the revised soil station."
    submissions.save_sample(
        actor=submission.created_by,
        submission_id=submission.pk,
        expected_revision=revision,
        sample_id=sample.pk,
        tests=soil.tests.all(),
        containers=soil.containers.values("description", "preservation", "quantity"),
        client_sample_id=sample.client_sample_id,
        matrix=soil.matrix,
        source_type=Sample.Source.SEDIMENT,
        sample_type=Sample.SampleType.FIELD_BLANK,
        collection_type="composite",
        field_notes=revised_notes,
    )
    code = f"PLN-{submission.pk}-{sample.pk}-01"
    bottle = page.get_by_label("Planned bottle code", exact=True)
    bottle.fill(code)
    bottle.press("Enter")
    dialog = page.get_by_role("dialog", name="Record collection")
    prepared_plan = dialog.get_by_role("region", name="Collection plan")
    expect(prepared_plan).to_contain_text(FIELD_NOTES)
    expect(prepared_plan).to_contain_text(code)
    expect(prepared_plan).to_contain_text(f"Draft revision {revision}.")
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    field(dialog, "Collector").fill("Example field sampler")
    field(dialog, "Collection location").fill(location)
    dialog.get_by_role("button", name=MARK_READY, exact=True).click()
    expect(dialog.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_visible()
    unsaved = "Unsaved correction recorded before reconnecting"
    field(dialog, "Collection location").fill(unsaved)

    page.context.set_offline(False)
    expect(dialog).to_contain_text("The prepared collection plan changed.")
    expect(dialog).to_contain_text("Copy any unsaved details before closing this form.")
    expect(field(dialog, "Collection location")).to_have_value(unsaved)
    expect(field(dialog, "Collection location")).not_to_be_editable()
    expect(dialog.get_by_role("region", name="Collection plan")).to_be_hidden()
    expect(dialog.get_by_role("button", name="Send saved collection", exact=True)).to_be_hidden()

    page.goto(reverse("field:device"))
    saved = page.get_by_role("region", name="Saved collections")
    expect(saved).to_contain_text("The draft changed after this collection was saved.")
    expect(saved.get_by_text(READY_TO_SEND)).to_have_count(0)
    saved.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    expect(field(dialog, "Collection location")).to_have_value(location)
    expect(dialog.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_hidden()
    expect(dialog.get_by_role("button", name="Send saved collection", exact=True)).to_be_disabled()
    current_plan = dialog.get_by_role("region", name="Collection plan")
    revised_plan = [
        "Soil",
        "Sediment",
        "Field blank",
        "Composite",
        revised_notes,
        *(requested_test_label(test) for test in soil.tests.all()),
        *soil.containers.values_list("description", flat=True),
    ]
    for value in revised_plan:
        expect(current_plan.get_by_text(value, exact=True)).to_be_visible()

    dialog.get_by_role("button", name="Print saved collection", exact=True).click()
    expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
    page.emulate_media(media="print")
    sheet = page.locator("[data-field-print-sheet]")
    expect(
        sheet.get_by_text(
            "Local copy. Delivery to the laboratory is unconfirmed.", exact=True
        ).filter(visible=True)
    ).to_have_count(2)
    expect(sheet.locator("[data-field-print-stale]:visible")).to_have_text(
        ["The draft changed after this collection was saved."] * 2
    )
    for value in (
        "Water",
        "Surface water",
        "Field duplicate",
        "Grab",
        location,
        FIELD_NOTES,
        *original_tests,
        *original_containers,
    ):
        expect(sheet.get_by_text(value, exact=True)).to_be_visible()
    for value in (*revised_plan, unsaved):
        expect(sheet.get_by_text(value, exact=True)).to_have_count(0)

    sample.refresh_from_db()
    assert sample.collected_at is None
    assert not FieldCollectionDelivery.objects.exists()
    assert not AuditEvent.objects.filter(
        action="submission.sample_collected", object_id=str(submission.pk)
    ).exists()
