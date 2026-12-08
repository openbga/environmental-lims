"""Deliver only the saved observations the sampler explicitly queued."""

import re
from datetime import UTC, datetime
from urllib.parse import parse_qs

import pytest
from conftest import Lab
from django.urls import reverse
from helpers import field, pick, sign_in, sign_out
from playwright.sync_api import Locator, Page, Request, Response, expect
from test_field_collection import (
    open_planned_samples,
    save_collection_on_device,
    wait_for_browser_value,
    wait_for_local_collection_count,
)
from test_prepared_field_samples import (
    MARK_READY,
    READY_COLLECTION_STATUS,
    disconnect,
    launch_field_offline,
    offline_sample,
    open_reopened_sample,
    open_sample,
    prepare_samples,
    wait_for_field_launch,
)
from test_prepared_field_samples import planned_samples as planned_samples

from commercial.models import FieldCollectionDelivery, Submission

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.only_browser("chromium")]


def fill_collection(form: Locator, location: str):
    pick(field(form, "Collection time zone"), "America/Los_Angeles")
    field(form, "Collected at").fill("2025-01-15T08:45")
    field(form, "Collector").fill("Example field sampler")
    field(form, "Collection location").fill(location)


def queue_collection(form: Locator):
    form.get_by_role("button", name="Queue for delivery", exact=True).click()
    expect(form.get_by_text(re.compile(r"^Queued for delivery\b"))).to_be_visible()
    return form.locator('input[name="delivery_id"]').input_value()


def collection_path(sample):
    return reverse("field:collect-sample", args=[sample.submission_id, sample.pk])


def is_collection_post(request: Request):
    return request.method == "POST" and request.url.endswith("/collect/")


def collection_posts(page: Page):
    posts = []

    def remember(request):
        if is_collection_post(request):
            posts.append(request)

    page.context.on("request", remember)
    return posts


def open_prepared_dialog(page: Page, demo: Lab, sample):
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    disconnect(page)
    open_sample(page, sample)
    return page.get_by_role("dialog", name="Record collection")


def close_collection(dialog: Locator):
    dialog.get_by_role("button", name="Close form", exact=True).click()
    expect(dialog).to_be_hidden()


def assert_recorded(page: Page, response: Response, delivery_id: str):
    assert response.status == 204
    assert response.headers["x-field-collection-recorded"] == delivery_id
    wait_for_local_collection_count(page, 0)
    assert FieldCollectionDelivery.objects.filter(delivery_id=delivery_id).exists()


def set_page_hidden(page: Page, hidden: bool):
    # Headless Chromium reports both tabs visible even when bringing one to the front.
    page.evaluate(
        """hidden => {
            Object.defineProperties(document, {
                hidden: { configurable: true, value: hidden },
                visibilityState: { configurable: true, value: hidden ? "hidden" : "visible" },
            });
            document.dispatchEvent(new Event("visibilitychange"));
        }""",
        hidden,
    )


@pytest.mark.parametrize(
    "surface", ["field:device", "field:planned-samples", "field:prepare-shipment"]
)
@pytest.mark.parametrize("planned_samples", [5], indirect=True)
def test_opening_saved_collections_delivers_only_the_offline_queue_serially(
    page: Page, demo: Lab, planned_samples, surface: str
):
    first, second, manual, draft, _ = planned_samples
    submission = first.submission
    submission.refresh_from_db()
    original_revision = submission.revision
    open_planned_samples(page, demo)
    prepare_samples(page, first, second, manual, draft)
    wait_for_field_launch(page)
    activity = []

    def posted(request):
        if is_collection_post(request):
            activity.append(("post", request))

    def acknowledged(response):
        if is_collection_post(response.request):
            activity.append(("acknowledgment", response))

    context = page.context
    context.on("request", posted)
    context.on("response", acknowledged)
    offline = launch_field_offline(page)
    locations = {}
    delivery_ids = {}
    for sample in (first, manual, draft, second):
        form = open_reopened_sample(offline, sample)
        location = f"Synthetic offline observation for {sample.client_sample_id}"
        if sample == draft:
            field(form, "Collection location").fill(location)
            save_collection_on_device(form)
        else:
            fill_collection(form, location)
            if sample == manual:
                form.get_by_role("button", name=MARK_READY, exact=True).click()
                expect(form.get_by_text(READY_COLLECTION_STATUS, exact=False)).to_be_visible()
            else:
                delivery_ids[sample.pk] = queue_collection(form)
                locations[sample.pk] = location
        offline.get_by_role("button", name="Back to prepared samples", exact=True).click()
    wait_for_local_collection_count(offline, 4)
    for sample in (first, second):
        expect(offline_sample(offline, sample)).to_have_accessible_description(
            "Saved on this device · Queued for delivery"
        )
    assert activity == []
    assert not FieldCollectionDelivery.objects.exists()

    offline.close()
    context.set_offline(False)
    connected = context.new_page()
    surface_url = reverse(
        surface, args=[submission.pk] if surface == "field:prepare-shipment" else []
    )
    first_path, second_path = collection_path(first), collection_path(second)
    with (
        connected.expect_response(
            lambda response: (
                is_collection_post(response.request) and response.url.endswith(first_path)
            )
        ),
        connected.expect_response(
            lambda response: (
                is_collection_post(response.request) and response.url.endswith(second_path)
            )
        ),
    ):
        connected.goto(surface_url)
    saved = connected.get_by_role("region", name="Saved collections")
    wait_for_local_collection_count(connected, 2)
    for sample in (first, second):
        expect(saved.get_by_role("link", name=sample.client_sample_id, exact=True)).to_have_count(0)
    expect(
        saved.get_by_role("button", name=f"Send collection for {manual.client_sample_id}")
    ).to_be_enabled()
    expect(saved.get_by_role("link", name=draft.client_sample_id, exact=True)).to_be_visible()
    expect(
        saved.get_by_role("button", name=f"Send collection for {draft.client_sample_id}")
    ).to_have_count(0)
    expect(connected).to_have_url(re.compile(f"{re.escape(surface_url)}$"))

    assert [event for event, _ in activity] == ["post", "acknowledgment"] * 2
    acknowledged_ids = set()
    for (_, post), (_, response) in zip(activity[::2], activity[1::2], strict=True):
        payload = parse_qs(post.post_data)
        assert payload["expected_revision"] == [str(original_revision)]
        assert response.url == post.url
        assert response.status == 204
        assert response.headers["x-field-collection-recorded"] == payload["delivery_id"][0]
        acknowledged_ids.add(payload["delivery_id"][0])
    assert acknowledged_ids == set(delivery_ids.values())
    submission.refresh_from_db()
    assert submission.status == Submission.Status.DRAFT
    assert submission.revision == original_revision + 2
    for sample in (first, second):
        sample.refresh_from_db()
        assert sample.collected_at == datetime(2025, 1, 15, 16, 45, tzinfo=UTC)
        assert sample.collection_location == locations[sample.pk]
        delivery = FieldCollectionDelivery.objects.get(delivery_id=delivery_ids[sample.pk])
        assert delivery.event.actor_id == submission.created_by_id
        assert delivery.event.after["sample_id"] == sample.pk
    for sample in (manual, draft):
        sample.refresh_from_db()
        assert sample.collected_at is None


@pytest.mark.parametrize("blocker", ["hidden tab", "columns dialog"])
def test_reconnection_waits_for_the_saved_collections_page_to_be_available(
    page: Page, demo: Lab, planned_samples, blocker: str
):
    sample = planned_samples[0]
    dialog = open_prepared_dialog(page, demo, sample)
    fill_collection(dialog, "Synthetic observation recorded before regaining service")
    delivery_id = queue_collection(dialog)
    close_collection(dialog)

    posts = collection_posts(page)
    columns = page.get_by_role("dialog", name="Columns")
    if blocker == "hidden tab":
        set_page_hidden(page, True)
    else:
        page.get_by_role("button", name="Columns", exact=True).click()
        expect(columns).to_be_visible()
    page.context.set_offline(False)
    expect(
        page.locator("[data-field-recovery]").get_by_text("Queued for delivery", exact=True)
    ).to_have_count(1)
    assert posts == []
    assert not FieldCollectionDelivery.objects.exists()

    with page.expect_response(lambda response: is_collection_post(response.request)) as sent:
        if blocker == "hidden tab":
            set_page_hidden(page, False)
        else:
            columns.get_by_role("button", name="Done", exact=True).click()
    assert_recorded(page, sent.value, delivery_id)
    assert len(posts) == 1


def test_visible_field_tab_takes_over_after_the_other_tab_releases_delivery(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    dialog = open_prepared_dialog(page, demo, sample)
    fill_collection(dialog, "Synthetic observation waiting for another field tab")
    delivery_id = queue_collection(dialog)
    close_collection(dialog)
    set_page_hidden(page, True)
    page.evaluate(
        """() => new Promise(acquired => {
            const { scope } = document.querySelector("[data-field-recovery]").dataset;
            const hold = new Promise(release => { window.releaseDeliveryLock = release; });
            navigator.locks.request(`vr-field-delivery:${scope}`, () => {
                acquired();
                return hold;
            });
        })"""
    )

    posts = collection_posts(page)
    page.context.set_offline(False)
    visible = page.context.new_page()
    visible.goto(reverse("field:device"))
    saved = visible.get_by_role("region", name="Saved collections")
    expect(saved.get_by_text("Queued for delivery", exact=True)).to_be_visible()
    wait_for_browser_value(
        visible,
        """async () => {
            const { scope } = document.querySelector("[data-field-recovery]").dataset;
            const locks = await navigator.locks.query();
            return locks.pending.filter(lock => lock.name === `vr-field-delivery:${scope}`).length;
        }""",
        1,
        "waiting delivery locks",
    )
    assert posts == []
    assert not FieldCollectionDelivery.objects.exists()

    with visible.expect_response(lambda response: is_collection_post(response.request)) as sent:
        page.evaluate("window.releaseDeliveryLock()")
    assert_recorded(visible, sent.value, delivery_id)
    assert len(posts) == 1


@pytest.mark.parametrize("withdraw", ["Save on this device", MARK_READY])
def test_editing_blocks_automatic_delivery_and_can_withdraw_queue_consent(
    page: Page, demo: Lab, planned_samples, withdraw: str
):
    sample = planned_samples[0]
    dialog = open_prepared_dialog(page, demo, sample)
    fill_collection(dialog, "Synthetic observation before correction")
    delivery_id = queue_collection(dialog)
    location = field(dialog, "Collection location")
    location.fill("Synthetic corrected station")
    posts = collection_posts(page)

    page.context.set_offline(False)
    expect(dialog.get_by_role("button", name="Send saved collection", exact=True)).to_be_enabled()
    expect(
        page.locator("[data-field-recovery]").get_by_text("Queued for delivery", exact=True)
    ).to_have_count(1)
    expect(location).to_have_value("Synthetic corrected station")
    assert posts == []
    assert not FieldCollectionDelivery.objects.exists()
    dialog.get_by_role("button", name=withdraw, exact=True).click()
    status = (
        READY_COLLECTION_STATUS if withdraw == MARK_READY else "Collection saved on this device."
    )
    expect(dialog.get_by_text(status, exact=False)).to_be_visible()
    close_collection(dialog)
    page.goto(reverse("field:device"))
    saved = page.get_by_role("region", name="Saved collections")
    link = saved.get_by_role("link", name=sample.client_sample_id, exact=True)
    expect(link).to_be_visible()
    send = saved.get_by_role("button", name=f"Send collection for {sample.client_sample_id}")
    if withdraw == MARK_READY:
        expect(send).to_be_enabled()
    else:
        expect(send).to_have_count(0)
    link.click()
    expect(location).to_have_value("Synthetic corrected station")
    expect(dialog.locator('input[name="delivery_id"]')).to_have_value(delivery_id)
    assert posts == []
    assert not FieldCollectionDelivery.objects.exists()


def test_interrupted_automatic_send_leaves_the_same_observation_for_explicit_retry(
    page: Page, demo: Lab, planned_samples
):
    sample = planned_samples[0]
    collect_url = collection_path(sample)
    dialog = open_prepared_dialog(page, demo, sample)
    fill_collection(dialog, "Synthetic observation before a network interruption")
    delivery_id = queue_collection(dialog)
    close_collection(dialog)

    posts = collection_posts(page)
    page.route(f"**{collect_url}", lambda route: route.abort(), times=1)
    page.context.set_offline(False)
    saved = page.get_by_role("region", name="Saved collections")
    retry = saved.get_by_role("button", name=f"Retry send collection for {sample.client_sample_id}")
    expect(retry).to_be_enabled()
    assert len(posts) == 1
    assert not FieldCollectionDelivery.objects.exists()

    page.goto(reverse("field:device"))
    expect(retry).to_be_enabled()
    wait_for_local_collection_count(page, 1)
    assert len(posts) == 1
    with page.expect_response(lambda response: is_collection_post(response.request)) as sent:
        retry.click()
    assert_recorded(page, sent.value, delivery_id)
    assert len(posts) == 2
    original, repeated = (parse_qs(post.post_data, keep_blank_values=True) for post in posts)
    for name in ("delivery_id", "expected_revision", "collected_at", "collection_location"):
        assert repeated[name] == original[name]


def test_definite_refusal_keeps_that_observation_and_allows_the_next_queued_delivery(
    page: Page, demo: Lab, planned_samples
):
    samples = planned_samples[:2]
    open_planned_samples(page, demo)
    prepare_samples(page, *samples)
    disconnect(page)
    dialog = page.get_by_role("dialog", name="Record collection")
    observations = {}
    for sample in samples:
        open_sample(page, sample)
        location = f"Synthetic queue observation for {sample.client_sample_id}"
        fill_collection(dialog, location)
        observations[collection_path(sample)] = (sample, queue_collection(dialog), location)
        close_collection(dialog)
    wait_for_local_collection_count(page, 2)

    posts = collection_posts(page)
    # Refuse whichever observation reaches the server first. The sibling uses the real endpoint.
    page.route(
        "**/collect/",
        lambda route: route.fulfill(
            status=422, headers={"X-Field-Collection-State": "collection-invalid"}
        ),
        times=1,
    )
    with (
        page.expect_response(
            lambda response: is_collection_post(response.request) and response.status == 422
        ) as refused,
        page.expect_response(
            lambda response: is_collection_post(response.request) and response.status == 204
        ) as accepted,
    ):
        page.context.set_offline(False)
    rejected_path = next(path for path in observations if refused.value.url.endswith(path))
    rejected_sample, rejected_id, rejected_location = observations.pop(rejected_path)
    [(accepted_sample, accepted_id, accepted_location)] = observations.values()
    assert accepted.value.headers["x-field-collection-recorded"] == accepted_id
    wait_for_local_collection_count(page, 1)
    assert len(posts) == 2
    delivery = FieldCollectionDelivery.objects.get()
    assert str(delivery.delivery_id) == accepted_id
    assert delivery.event.after["sample_id"] == accepted_sample.pk
    assert delivery.event.after["collection_location"] == accepted_location
    rejected_sample.refresh_from_db()
    assert rejected_sample.collected_at is None

    saved = page.get_by_role("region", name="Saved collections")
    expect(saved.get_by_text("Queued for delivery", exact=True)).to_have_count(0)
    expect(
        saved.get_by_role(
            "button",
            name=re.compile(
                rf"^(Retry send|Send) collection for {re.escape(rejected_sample.client_sample_id)}$"
            ),
        )
    ).to_have_count(0)
    saved.get_by_role("link", name=rejected_sample.client_sample_id, exact=True).click()
    expect(dialog.locator('input[name="delivery_id"]')).to_have_value(rejected_id)
    expect(field(dialog, "Collection location")).to_have_value(rejected_location)


@pytest.mark.parametrize("condition", ["new sign-in", "no Web Locks"])
def test_saved_collection_stays_available_for_manual_delivery_without_a_valid_queue(
    page: Page, demo: Lab, planned_samples, condition: str
):
    sample = planned_samples[0]
    dialog = open_prepared_dialog(page, demo, sample)
    fill_collection(dialog, "Synthetic observation saved during the first sign-in")
    delivery_id = queue_collection(dialog)
    wait_for_local_collection_count(page, 1)

    posts = collection_posts(page)
    context = page.context
    page.close()
    context.set_offline(False)
    connected = context.new_page()
    if condition == "new sign-in":
        connected.goto(reverse("client_commercial:submission-detail", args=[sample.submission_id]))
        sign_out(connected, "^demo_client")
        sign_in(connected, "demo_client", demo.password)
    else:
        connected.add_init_script("Object.defineProperty(navigator, 'locks', { value: undefined })")
    connected.goto(reverse("field:device"))
    saved = connected.get_by_role("region", name="Saved collections")
    send = saved.get_by_role("button", name=f"Send collection for {sample.client_sample_id}")
    expect(send).to_be_enabled()
    expect(saved.get_by_text("Ready to send", exact=True)).to_be_visible()
    wait_for_local_collection_count(connected, 1)
    assert posts == []
    assert not FieldCollectionDelivery.objects.exists()

    with connected.expect_response(lambda response: is_collection_post(response.request)) as sent:
        send.click()
    assert_recorded(connected, sent.value, delivery_id)
    assert len(posts) == 1
