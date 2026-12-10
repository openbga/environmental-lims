"""Recover an original direct handover photo and confirm its delivery before receipt."""

from hashlib import sha256

import pytest
from conftest import Lab
from django.urls import reverse
from helpers import HANDOVER_PRINT, HANDOVER_PRINT_HOOK, field, pick, sign_in
from playwright.sync_api import Page, expect
from test_direct_intake_handover import CONDITION, CONFIRM, DEVICE, SEALS, check_photo_download
from test_dispatch_photos import photo_file, read_handover_upload
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment
from test_offline_direct_handover import PENDING, SAVE, SAVED, SEND
from test_prepared_direct_handover import (
    open_connected_handover,
    open_prepared_handover,
    prepare_handover,
)
from test_prepared_field_samples import launch_field_offline, open_field_connected

from commercial.dispatch_photos import PHOTO_ADDED_ACTION
from core.models import AuditEvent

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.only_browser("chromium")]


@pytest.mark.browser_context_args(service_workers="block")
def test_direct_photo_stays_on_device_until_both_parts_are_acknowledged(
    page: Page, new_context, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    sample = snapshot.data["samples"][0]
    delivery = reverse(
        "field:deliver-direct-handover", args=[shipment.pk, snapshot.number, sample["id"]]
    )
    events = AuditEvent.objects.filter(object_id=str(shipment.pk))
    handovers = events.filter(action="submission.direct_handover")
    image = photo_file("synthetic-intake-seal.png", "PNG", "darkgreen")
    photo_identity = {"kind": "seal", "sha256": sha256(image["buffer"]).hexdigest()}
    _register_browser(page, demo.password, DEVICE)
    form = open_connected_handover(page, shipment, snapshot, sample)
    field(form, "Bottle condition").fill(CONDITION)
    field(form, "Observed seal numbers").fill(SEALS)
    field(form, "Photo file").set_input_files(image)
    save = form.get_by_role("button", name=SAVE, exact=True)
    save.click()
    expect(form.get_by_text("Choose a photo type.", exact=True)).to_be_visible()
    pick(field(form, "Photo type"), "seal")
    form.get_by_role("button", name="Record handover", exact=True).click()
    expect(form.get_by_text("Use Save handover on this device", exact=False)).to_be_visible()
    assert not handovers.exists()

    page.context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    # Abort the browser's first write of the original, as can happen when storage is full.
    page.evaluate("""() => {
        const add = IDBObjectStore.prototype.add;
        IDBObjectStore.prototype.add = function(value, ...args) {
            const request = add.call(this, value, ...args);
            if (this.name === 'handovers' && value.photoBlob) {
                IDBObjectStore.prototype.add = add;
                this.transaction.abort();
            }
            return request;
        };
    }""")
    save.click()
    expect(form.get_by_text("could not be saved", exact=False)).to_be_visible()
    expect(save).to_be_enabled()
    expect(field(form, "Bottle condition")).to_have_value(CONDITION)
    save.click()
    expect(form.get_by_text("Handover and photo saved on this device", exact=False)).to_be_visible()
    assert not handovers.exists()

    device = open_field_connected(page)
    saved = device.get_by_role("region", name=SAVED, exact=True)
    saved.get_by_text("View saved handover", exact=True).click()
    expect(saved).to_contain_text("Custody seal · Saved on this device")
    send = saved.get_by_role("button", name=SEND, exact=True)
    uploads = []

    def deliver(route):
        uploads.append(read_handover_upload(route.request))
        if len(uploads) == 3:
            route.continue_()
            return
        response = route.fetch(max_redirects=0)
        assert response.status == 200
        confirmed = response.json()
        assert confirmed["photo"] == photo_identity
        # The server committed both parts, but the client receives no matching photo receipt.
        if len(uploads) == 1:
            del confirmed["photo"]
        else:
            confirmed["photo"]["sha256"] = "0" * 64
        route.fulfill(response=response, json=confirmed)

    def delivery_response(response):
        return response.request.method == "POST" and response.url.endswith(delivery)

    device.route(f"**{delivery}", deliver)
    for _ in range(2):
        with device.expect_response(delivery_response):
            send.click()
        expect(saved).to_contain_text("Delivery is unconfirmed.")
        expect(send).to_be_enabled()
        device.reload()
    payload, uploaded = uploads[0]
    assert payload["photo"] == photo_identity
    assert uploaded == image["buffer"]
    handover = handovers.get()
    photo = handover.photos.get()
    assert handover.after["delivery_id"] == payload["delivery_id"]
    assert (photo.kind, photo.sha256) == ("seal", photo_identity["sha256"])
    assert bytes(photo.content) == uploaded

    with device.expect_response(delivery_response) as reply:
        send.click()
    assert reply.value.status == 200
    assert reply.value.json() == {"delivery_id": payload["delivery_id"], "photo": photo_identity}
    assert uploads == [(payload, uploaded)] * 3
    expect(saved).to_contain_text("Direct handover and photo recorded.")
    expect(send).to_have_count(0)
    assert handovers.get() == handover and handover.photos.get() == photo
    assert events.get(action=PHOTO_ADDED_ACTION).after["photo_id"] == str(photo.pk)

    staff = new_context().new_page()
    sign_in(staff, "demo_custodian", demo.password)
    staff.goto(reverse("commercial:submission-detail", args=[shipment.pk]))
    expect(staff.get_by_role("region", name="Direct handovers", exact=True)).to_contain_text(
        PENDING
    )
    staff.get_by_role("link", name=f"Receive {sample['client_sample_id']}", exact=True).click()
    receipt = staff.get_by_role("dialog", name="Receive sample", exact=True)
    evidence = receipt.get_by_role("region", name="Direct handover from the sampler")
    download = reverse(
        "commercial:dispatch-photo-download", args=[shipment.pk, handover.pk, photo.pk]
    )
    check_photo_download(evidence, download, photo.uploaded_at, uploaded)
    expect(receipt.get_by_role("checkbox", name=CONFIRM)).not_to_be_checked()
    assert not shipment.order.samples.exists()


def test_an_open_tab_drops_its_photo_selection_when_another_tab_saves_the_handover(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    sample = snapshot.data["samples"][0]
    context = page.context
    context.add_init_script(HANDOVER_PRINT_HOOK)
    _register_browser(page, demo.password, DEVICE)
    original = open_connected_handover(page, shipment, snapshot, sample)
    other_tab = context.new_page()
    other = open_connected_handover(other_tab, shipment, snapshot, sample)
    selected_file = photo_file("synthetic-second-tab-label.jpg", "JPEG", "slategray")
    pick(field(other, "Photo type"), "label")
    field(other, "Photo file").set_input_files(selected_file)
    selected_name = other.get_by_text(selected_file["name"], exact=False)
    expect(selected_name).to_be_visible()

    context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    field(original, "Bottle condition").fill(CONDITION)
    pick(field(original, "Photo type"), "seal")
    field(original, "Photo file").set_input_files(photo_file("synthetic-seal.png", "PNG", "green"))
    original.get_by_role("button", name=SAVE, exact=True).click()
    expect(
        original.get_by_text("Handover and photo saved on this device", exact=False)
    ).to_be_visible()

    expect(other).to_contain_text("This sample has a handover saved on this device.")
    expect(selected_name).to_be_hidden()
    expect(other.locator("input[name=photo_file]")).to_have_value("")
    expect(other.get_by_role("button", name=SAVE, exact=True)).to_be_disabled()
    other.get_by_role("button", name=HANDOVER_PRINT, exact=True).click()
    expect(other_tab.locator("body")).to_have_attribute("data-print-invoked", "yes")
    sheet = other_tab.locator("[data-field-print-sheet]")
    expect(sheet.locator("[data-handover-photo]")).to_have_text(
        "Custody seal · Saved on this device"
    )
    other_tab.evaluate("window.dispatchEvent(new Event('afterprint'))")
    assert not AuditEvent.objects.filter(
        object_id=str(shipment.pk), action="submission.direct_handover"
    ).exists()


def test_handover_prepared_before_photo_support_still_reopens_and_sends(
    page: Page, demo: Lab, accepted_shipment
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    sample = snapshot.data["samples"][0]
    _register_browser(page, demo.password, DEVICE)
    prepare_handover(open_connected_handover(page, shipment, snapshot, sample))
    # An older registered browser already has the original form HTML in its prepared store.
    page.evaluate("""() => new Promise((resolve, reject) => {
        const opening = indexedDB.open('vr-field-collections');
        opening.onerror = () => reject(opening.error);
        opening.onsuccess = () => {
            const db = opening.result;
            const tx = db.transaction('prepared', 'readwrite');
            const store = tx.objectStore('prepared');
            const read = store.getAll();
            read.onsuccess = () => {
                const [row] = read.result;
                const template = document.createElement('template');
                template.innerHTML = row.html;
                template.content.querySelector('[data-field-handover-photo]').remove();
                store.put({...row, html: template.innerHTML});
            };
            tx.oncomplete = () => { db.close(); resolve(); };
            tx.onabort = () => { db.close(); reject(tx.error); };
        };
    })""")
    launch = launch_field_offline(page)
    form = open_prepared_handover(launch, shipment, snapshot, sample)
    expect(field(form, "Photo file")).to_have_count(0)
    field(form, "Bottle condition").fill(CONDITION)
    form.get_by_role("button", name=SAVE, exact=True).click()
    expect(form.get_by_text("Handover saved on this device.", exact=False)).to_be_visible()

    device = open_field_connected(launch)
    saved = device.get_by_role("region", name=SAVED, exact=True)
    delivery = reverse(
        "field:deliver-direct-handover", args=[shipment.pk, snapshot.number, sample["id"]]
    )
    with device.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith(delivery)
    ) as sent:
        saved.get_by_role("button", name=SEND, exact=True).click()
    assert sent.value.status == 200
    payload = sent.value.request.post_data_json
    assert payload["condition"] == CONDITION and "photo" not in payload
    assert sent.value.json() == {"delivery_id": payload["delivery_id"]}
    expect(saved).to_contain_text("Direct handover recorded.")
