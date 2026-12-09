"""Print the original carrier handover while it is still saved on the browser."""

import re
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from conftest import Lab
from django.urls import reverse
from django.utils import timezone
from helpers import field, pdf_pages, pdf_text, pick
from playwright.sync_api import Page, expect
from test_dispatch_photos import photo_file
from test_field_dispatch import _register_browser
from test_field_dispatch import accepted_shipment as accepted_shipment
from test_prepared_carrier_dispatch import (
    ACTION,
    DETAILS,
    DEVICE,
    SAVE,
    SEND,
    fill_handover,
    open_connected_dispatch,
    open_prepared_dispatch,
    prepare_dispatch,
    saved_handovers,
)
from test_prepared_field_samples import launch_field_offline, open_field_connected

from commercial import field_dispatch
from receipt.models import CustodyEvent

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.only_browser("chromium")]

PRINT = "Print saved handover"
PAPER_TITLE = "Saved carrier handover"
LOCAL_COPY = "Local copy. Delivery to the laboratory is unconfirmed."

# Enter the production print path while replacing only the native print dialog.
PRINT_HOOK = """window.print = () => {
    document.body.dataset.printInvoked = 'yes';
    if (window.failHandoverPrint) throw new Error('Synthetic print failure');
}"""


def stored_handover(page, *, legacy=False):
    """Read the only handover, optionally making it match the pre-print row schema."""
    return page.evaluate(
        """legacy => new Promise((resolve, reject) => {
            const open = indexedDB.open('vr-field-carrier-handovers');
            open.onerror = () => reject(open.error);
            open.onsuccess = () => {
                const db = open.result;
                const tx = db.transaction('handovers', legacy ? 'readwrite' : 'readonly');
                const store = tx.objectStore('handovers');
                const rows = store.getAll();
                let entry;
                rows.onsuccess = () => {
                    if (rows.result.length !== 1) {
                        reject(new Error('Expected exactly one saved handover'));
                        return;
                    }
                    [entry] = rows.result;
                    if (legacy) {
                        delete entry.samplerName;
                        delete entry.deviceName;
                        store.put(entry);
                    }
                };
                tx.onabort = () => { db.close(); reject(tx.error); };
                tx.oncomplete = async () => {
                    db.close();
                    if (entry?.photoBlob) {
                        const bytes = await entry.photoBlob.arrayBuffer();
                        entry.photoBlob = Array.from(new Uint8Array(bytes));
                    }
                    resolve(entry);
                };
            };
        })""",
        legacy,
    )


def print_pdf(page, button, path, *, format, photo_status="None saved"):
    sheet = page.locator("[data-field-print-sheet]")
    expect(sheet).to_be_hidden()
    page.evaluate("delete document.body.dataset.printInvoked")
    button.press("Enter")
    expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
    page.emulate_media(media="print")
    expect(sheet.get_by_role("heading", name=PAPER_TITLE, exact=True)).to_be_visible()
    expect(sheet.locator("img, canvas, input, textarea, [contenteditable]")).to_have_count(0)
    expect(sheet.locator("[data-handover-photo]")).to_have_text(photo_status)
    assert (
        sheet.get_by_text(DETAILS["Observed seal numbers"], exact=True).inner_text()
        == (DETAILS["Observed seal numbers"])
    )
    # Let Chromium switch from screen to print itself so afterprint can restore focus.
    page.emulate_media(media="null")
    page.pdf(path=path, format=format)
    page.evaluate("window.dispatchEvent(new Event('afterprint'))")
    expect(sheet).to_be_hidden()
    expect(button).to_be_focused()
    assert pdf_pages(path) == 1
    printed = pdf_text(path).replace("−", "-")
    # Poppler can join adjacent words based on the installed font metrics.
    assert "".join(photo_status.split()) in "".join(printed.split())
    return printed


def assert_paper(printed, shipment, snapshot, selected, remaining, captured_at):
    compact = re.sub(r"\s+", "", printed)
    local = captured_at.astimezone(ZoneInfo("America/New_York"))
    offset = local.strftime("%z")
    for value in (
        PAPER_TITLE,
        LOCAL_COPY,
        shipment.number,
        shipment.coc_reference,
        f"Accepted version {snapshot.number}",
        f"UTC{offset[:3]}:{offset[3:]}",
        *selected,
        *DETAILS.values(),
    ):
        assert re.sub(r"\s+", "", value) in compact
    assert any(
        stamp.strftime("%Y-%m-%d %H:%M:%S").replace(" ", "") in compact.replace("T", "")
        for stamp in (captured_at, local)
    )
    seal_lines = DETAILS["Observed seal numbers"].splitlines()
    assert "\n".join(seal_lines) in printed
    for value in (remaining, SAVE, PRINT, SEND, ACTION, "Discard saved handover", "Sign out"):
        assert re.sub(r"\s+", "", value) not in compact


def test_connected_capture_prints_saved_photo_description_and_survives_print_failure(
    page: Page, demo: Lab, accepted_shipment, tmp_path
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    first, second = snapshot.data["samples"][:2]
    selected = [sample["containers"][0]["bottle_codes"][0] for sample in (first, second)]
    remaining = first["containers"][1]["bottle_codes"][0]
    captured_at = timezone.now().replace(microsecond=123000)
    photo = photo_file("synthetic-paper-seal.png", "PNG", "darkgreen")
    page.add_init_script(PRINT_HOOK)
    _register_browser(page, demo.password, DEVICE)
    dialog = open_connected_dispatch(page, shipment)
    print_button = dialog.get_by_role("button", name=PRINT, exact=True)
    save = dialog.get_by_role("button", name=SAVE, exact=True)
    expect(print_button).to_be_hidden()
    save.click()
    expect(dialog.get_by_text("Review the highlighted fields", exact=False)).to_be_visible()
    expect(print_button).to_be_hidden()

    fill_handover(dialog, selected)
    pick(field(dialog, "Photo type"), "seal")
    field(dialog, "Photo file").set_input_files(photo)
    page.clock.set_fixed_time(captured_at)
    posts = []

    def observe_post(request):
        if request.method == "POST" and "/dispatch/" in request.url:
            posts.append(request)

    page.on("request", observe_post)
    save.click()
    expect(print_button).to_be_enabled()
    expect(dialog.get_by_role("link", name="Field device", exact=True)).to_be_focused()
    page.keyboard.press("Tab")
    expect(print_button).to_be_focused()
    original = stored_handover(page)
    assert original["photoBlob"] == list(photo["buffer"])

    tracking = field(dialog, "Tracking number")
    unsaved_tracking = "Synthetic tracking shown only in the open form"
    tracking.evaluate("(control, value) => control.value = value", unsaved_tracking)
    page.clock.set_fixed_time(captured_at + timedelta(hours=1))
    printed = print_pdf(
        page,
        print_button,
        tmp_path / "capture.pdf",
        format="Letter",
        photo_status="Custody seal · Saved on this device",
    )
    assert_paper(printed, shipment, snapshot, selected, remaining, captured_at)
    compact = "".join(printed.split())
    assert "".join(DEVICE.split()) in compact
    assert "".join(unsaved_tracking.split()) not in compact
    assert photo["name"] not in printed
    expect(tracking).to_have_value(unsaved_tracking)

    page.evaluate("window.failHandoverPrint = true; delete document.body.dataset.printInvoked")
    print_button.press("Space")
    expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
    expect(page.locator("[data-field-print-sheet]")).to_have_count(0)
    expect(print_button).to_be_focused()
    assert stored_handover(page) == original
    assert posts == []
    assert not field_dispatch.dispatch_events(shipment).exists()
    assert not shipment.order.samples.exists()


def test_reopened_offline_capture_and_legacy_recovery_print_before_delivery(
    page: Page, demo: Lab, accepted_shipment, tmp_path
):
    shipment = accepted_shipment
    snapshot = shipment.snapshots.get()
    first = snapshot.data["samples"][0]
    code = first["containers"][0]["bottle_codes"][0]
    remaining = first["containers"][1]["bottle_codes"][0]
    _register_browser(page, demo.password, DEVICE)
    prepare_dispatch(page, open_connected_dispatch(page, shipment))
    context = page.context
    context.add_init_script(PRINT_HOOK)
    launch = launch_field_offline(page)
    form = open_prepared_dispatch(launch, shipment)
    print_button = form.get_by_role("button", name=PRINT, exact=True)
    expect(print_button).to_be_hidden()
    fill_handover(form, [code])
    captured_at = timezone.now().replace(microsecond=321000)
    launch.clock.set_fixed_time(captured_at)
    posts = []

    def observe_post(request):
        if request.method == "POST" and "/dispatch/" in request.url:
            posts.append(request)

    context.on("request", observe_post)
    form.get_by_role("button", name=SAVE, exact=True).click()
    expect(print_button).to_be_enabled()
    original = stored_handover(launch)
    printed = print_pdf(launch, print_button, tmp_path / "offline.pdf", format="A4")
    assert_paper(printed, shipment, snapshot, [code], remaining, captured_at)
    assert stored_handover(launch) == original
    assert posts == []

    legacy = stored_handover(launch, legacy=True)
    device = open_field_connected(launch)
    panel = saved_handovers(device)
    panel.get_by_text("View saved handover", exact=True).click()
    recovery_print = panel.get_by_role("button", name=PRINT, exact=True)
    expect(recovery_print).to_be_enabled()
    printed = print_pdf(device, recovery_print, tmp_path / "recovered.pdf", format="Letter")
    assert_paper(printed, shipment, snapshot, [code], remaining, captured_at)
    compact = "".join(printed.split())
    assert compact.count("Unavailableinthiscopy") == 2
    assert "".join(DEVICE.split()) not in compact
    assert stored_handover(device) == legacy
    assert posts == []
    assert not field_dispatch.dispatch_events(shipment).exists()
    assert not shipment.order.samples.exists()
    assert not CustodyEvent.objects.filter(sample__order=shipment.order).exists()

    path = reverse("field:deliver-carrier-dispatch", args=[shipment.pk, snapshot.number])
    with device.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith(path)
    ) as result:
        panel.get_by_role("button", name=SEND, exact=True).click()
    assert result.value.ok
    assert len(posts) == 1
    assert posts[0].post_data_json == {
        "delivery_id": legacy["delivery_id"],
        **legacy["observations"],
    }
    expect(recovery_print).to_have_count(0)
    dispatch = field_dispatch.dispatch_events(shipment).get()
    assert dispatch.after["delivery_id"] == legacy["delivery_id"]
