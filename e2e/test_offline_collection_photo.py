"""Collection photos stay with the sampler's saved observations until acknowledged."""

from hashlib import sha256

import pytest
from conftest import NARROW
from helpers import HANDOVER_PRINT_HOOK, field, pick
from playwright.sync_api import expect
from test_collection_photos import hold_photo_read
from test_dispatch_photos import photo_file
from test_field_collection import open_planned_samples, wait_for_local_collection_count
from test_field_collection_queue import (
    collection_path,
    fill_collection,
    is_collection_post,
    queue_collection,
)
from test_field_new_collection import (
    fill_grab,
    prepare_project,
    save,
    saved_button,
    start_button,
    stored_collections,
    water_test,
)
from test_field_new_collection_send import (
    SEND_URL,
    UNCONFIRMED,
    saved_panel,
    send_button,
)
from test_prepared_field_samples import (
    launch_field_offline,
    open_field_connected,
    open_reopened_sample,
    prepare_samples,
    wait_for_field_launch,
)
from test_prepared_field_samples import planned_samples as planned_samples

from commercial.models import CollectionPhoto, FieldCollectionDelivery

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.only_browser("chromium")]


def assert_old_tab_cannot_strip_photo(page, name, previous):
    # The previous client opens explicit versions and only sends text fields.
    # It must not see, dispatch or delete any new row containing a photo.
    old_tab = page.context.new_page()
    try:
        old_tab.goto(page.url)
        assert (
            old_tab.evaluate(
                """
            ([name, version]) => new Promise((resolve, reject) => {
                const opening = indexedDB.open(name, version);
                opening.onsuccess = () => { opening.result.close(); resolve("opened"); };
                opening.onblocked = () => reject(new Error("Another tab blocked the upgrade."));
                opening.onerror = () => resolve(opening.error.name);
            })""",
                [name, previous],
            )
            == "VersionError"
        )
    finally:
        old_tab.close()


def include_photo(form, image, kind="sampling_point"):
    pick(field(form, "Photo shows"), kind)
    field(form, "Photo file").set_input_files(image)


def print_saved(form, button, subject):
    page = form.page
    page.evaluate("() => { " + HANDOVER_PRINT_HOOK + " }")
    form.locator(button).click()
    expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
    sheet = page.locator("body > [data-field-print-sheet]")
    expect(sheet).to_contain_text("Delivery to the laboratory is unconfirmed")
    expect(sheet).to_contain_text(f"{subject} · Saved on this device")
    page.evaluate("window.dispatchEvent(new Event('afterprint'))")
    expect(sheet).to_have_count(0)


def check_original(image, kind):
    photo = CollectionPhoto.objects.get()
    assert photo.kind == kind
    assert photo.sha256 == sha256(image["buffer"]).hexdigest()
    assert bytes(photo.content) == image["buffer"]
    assert FieldCollectionDelivery.objects.filter(event_id=photo.collection_id).count() == 1


@pytest.mark.parametrize("action", ["Queue for delivery", "Mark ready to send"])
def test_edit_during_photo_read_requires_review_before_delivery(
    page, demo, planned_samples, action
):
    sample = planned_samples[0]
    open_planned_samples(page, demo)
    prepare_samples(page, sample)
    wait_for_field_launch(page)
    offline = launch_field_offline(page)
    form = open_reopened_sample(offline, sample)
    fill_collection(form, "Original observation")
    image = photo_file("creek.jpg", "JPEG", "darkgreen")
    include_photo(form, image)
    hold_photo_read(field(form, "Photo file"))
    button = form.get_by_role("button", name=action, exact=True)
    button.click()
    offline.wait_for_function("typeof window.finishRead === 'function'")
    field(form, "Collection location").fill("Corrected station")
    offline.evaluate("window.finishRead()")
    expect(button).to_be_enabled()
    wait_for_local_collection_count(offline, 0)
    expect(
        form.get_by_text("The collection changed. Review your entries and try again.")
    ).to_be_visible()

    queue_collection(form)
    device = open_field_connected(offline)
    wait_for_local_collection_count(device, 0)
    check_original(image, "sampling_point")
    sample.refresh_from_db()
    assert sample.collection_location == "Corrected station"


def test_planned_photo_survives_reopening_and_serial_queue(page, demo, planned_samples):
    first, second = planned_samples[:2]
    open_planned_samples(page, demo)
    prepare_samples(page, first, second)
    wait_for_field_launch(page)
    offline = launch_field_offline(page)
    offline.set_viewport_size(NARROW)
    form = open_reopened_sample(offline, first)
    fill_collection(form, "Original observation")
    image = photo_file("creek.jpg", "JPEG", "darkgreen")
    include_photo(form, image)
    queue_collection(form)
    assert_old_tab_cannot_strip_photo(offline, "vr-field-collections", 2)
    offline = launch_field_offline(offline)
    form = open_reopened_sample(offline, first)
    expect(form.locator("[data-field-collection-photo-status]")).to_contain_text("Sampling point")
    print_saved(form, "[data-field-print]", "Sampling point")
    field(form, "Collection location").fill("Edited observation")
    queue_collection(form)
    offline.get_by_role("button", name="Back to prepared samples", exact=True).click()
    form = open_reopened_sample(offline, second)
    fill_collection(form, "No photo")
    queue_collection(form)
    wait_for_local_collection_count(offline, 2)
    assert not FieldCollectionDelivery.objects.exists()

    events = []

    def posted(request):
        if is_collection_post(request):
            events.append("post")
            if request.url.endswith(collection_path(first)):
                assert "multipart/form-data" in request.headers["content-type"]
            else:
                assert "application/x-www-form-urlencoded" in request.headers["content-type"]

    def responded(response):
        if is_collection_post(response.request):
            events.append(response.status)

    offline.context.on("request", posted)
    offline.context.on("response", responded)
    device = open_field_connected(offline)
    wait_for_local_collection_count(device, 0)
    assert events == ["post", 204, "post", 204]
    check_original(image, "sampling_point")
    first.refresh_from_db()
    assert first.collection_location == "Edited observation"
    assert FieldCollectionDelivery.objects.count() == 2


def test_new_collection_reopens_prints_and_retries_the_same_photo(page, demo):
    prepare_project(page, demo)
    offline = launch_field_offline(page)
    start_button(offline).click()
    form = offline.locator("[data-field-offline-form]")
    fill_grab(form, water_test())
    image = photo_file("sample.png", "PNG", "darkblue")
    include_photo(form, image, "sample")
    offline.evaluate("""() => {
        const read = Blob.prototype.arrayBuffer;
        Blob.prototype.arrayBuffer = async function() {
            Blob.prototype.arrayBuffer = read;
            await new Promise(done => { window.finishPhotoRead = done; });
            return read.call(this);
        };
    }""")
    save(form)
    offline.wait_for_function("!!window.finishPhotoRead")
    field(form, "Collection location").fill("Rechecked location")
    offline.evaluate("window.finishPhotoRead()")
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text("newer changes")
    offline.once("dialog", lambda dialog: dialog.dismiss())
    offline.locator("[data-field-offline-back]").click()
    expect(field(form, "Collection location")).to_have_value("Rechecked location")
    save(form)
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(
        "Saved on this device"
    )
    expect(form.locator("[data-field-collection-photo-status]")).to_contain_text("Sample · Saved")
    assert_old_tab_cannot_strip_photo(offline, "vr-field-new-collections", 1)
    offline = launch_field_offline(offline)
    saved_button(offline).click()
    form = offline.locator("[data-field-offline-form]")
    expect(field(form, "Collection location")).to_have_value("Rechecked location")
    print_saved(form, "[data-field-new-print]", "Sample")
    device = open_field_connected(offline)
    panel = saved_panel(device)
    panel.get_by_text("View saved details").click()
    expect(panel).to_contain_text("Sample · Saved on this device")
    print_saved(panel, "[data-field-new-print]", "Sample")

    def lose_reply(route):
        route.fetch()
        route.abort("connectionreset")

    device.route("**" + SEND_URL, lose_reply, times=1)
    send_button(panel).click()
    status = panel.locator("[data-field-new-recovery-status]")
    expect(status).to_contain_text(UNCONFIRMED, timeout=20_000)
    check_original(image, "sample")
    [copy] = stored_collections(device)
    assert copy["photo"]["sha256"] == sha256(image["buffer"]).hexdigest()
    send_button(panel).click()
    expect(status).to_contain_text("was sent to the laboratory as")
    assert stored_collections(device) == []
    check_original(image, "sample")


def test_discard_new_collection_keeps_unsaved_replacement_photo(page, demo):
    prepare_project(page, demo)
    offline = launch_field_offline(page)
    start_button(offline).click()
    form = offline.locator("[data-field-offline-form]")
    fill_grab(form, water_test())
    include_photo(form, photo_file("sample.png", "PNG", "darkblue"), "sample")
    save(form)
    status = form.locator("[data-field-collection-photo-status]")
    expect(status).to_contain_text("Sample · Saved")
    [original] = stored_collections(offline)

    replacement = photo_file("label.png", "PNG", "green")
    include_photo(form, replacement, "label")
    discard = form.get_by_role("button", name="Discard saved collection")
    discard.click()
    form.get_by_role("button", name="Discard", exact=True).click()
    expect(discard).to_be_hidden()
    assert not stored_collections(offline)
    expect(status).to_be_hidden()
    expect(form.locator('select[name="photo_kind"]')).to_have_value("label")
    save(form)
    expect(status).to_contain_text("Bottle label · Saved")
    [saved] = stored_collections(offline)
    assert saved["delivery_id"] != original["delivery_id"]
    assert saved["photo"]["sha256"] == sha256(replacement["buffer"]).hexdigest()


def test_invalid_photo_and_browser_quota_keep_typed_observations(page, demo):
    prepare_project(page, demo)
    offline = launch_field_offline(page)
    start_button(offline).click()
    form = offline.locator("[data-field-offline-form]")
    fill_grab(form, water_test())
    image = photo_file("label.png", "PNG", "black")
    include_photo(form, {**image, "buffer": b"not a picture"}, "label")
    save(form)
    expect(form.get_by_text("Choose a readable, still JPEG or PNG photo.")).to_be_visible()
    field(form, "Photo file").set_input_files({**image, "buffer": bytes(10 * 1024 * 1024 + 1)})
    save(form)
    expect(form.get_by_text("Choose a photo file that is greater", exact=False)).to_be_visible()
    field(form, "Photo file").set_input_files(image)
    offline.evaluate("""() => {
        const put = IDBObjectStore.prototype.put;
        IDBObjectStore.prototype.put = function(value, ...args) {
            const request = put.call(this, value, ...args);
            if (this.name === 'collections' && value.photoBlob) {
                IDBObjectStore.prototype.put = put;
                this.transaction.abort();
            }
            return request;
        };
    }""")
    save(form)
    expect(form.get_by_text("The browser could not save the photo", exact=False)).to_be_visible()
    assert stored_collections(offline) == []
    form.get_by_role("button", name="Clear photo", exact=True).click()
    save(form)
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(
        "Saved on this device"
    )
    [copy] = stored_collections(offline)
    assert "photo" not in copy and "photoBlob" not in copy
    assert copy["fields"]["collector_name"] == "Example field sampler"
