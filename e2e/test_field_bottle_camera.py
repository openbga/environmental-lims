"""Use a live synthetic video stream with the native barcode and permission APIs substituted."""

from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import Lab
from django.urls import reverse
from helpers import field
from playwright.sync_api import Page, expect
from test_field_collection import open_planned_samples
from test_prepared_field_samples import (
    disconnect,
    open_shipment,
    prepare_samples,
    sample_row,
    shipment_bottle_lookup,
)
from test_prepared_field_samples import planned_samples as planned_samples

from accounts.models import User
from commercial import field_devices
from commercial.models import FieldDevice

pytestmark = pytest.mark.django_db(transaction=True)

CAMERA_BROWSER = """{
    const camera = window.bottleCamera = {
        formats: ["code_128"],
        requestedFormats: [],
        requests: [],
        tracks: [],
        detections: [],
        permission: "granted",
    };
    window.BarcodeDetector = class {
        static async getSupportedFormats() { return camera.formats; }
        constructor(options) { camera.requestedFormats.push(options.formats); }
        async detect(video) {
            if (video.readyState < HTMLMediaElement.HAVE_CURRENT_DATA) {
                throw new Error("No camera frame is ready");
            }
            return camera.detections;
        }
    };
    function stream() {
        const canvas = document.createElement("canvas");
        canvas.width = 32;
        canvas.height = 24;
        const video = canvas.captureStream(10);
        const [track] = video.getVideoTracks();
        camera.tracks.push(track);
        canvas.getContext("2d").fillRect(0, 0, canvas.width, canvas.height);
        return video;
    }
    navigator.mediaDevices.getUserMedia = async (constraints) => {
        camera.requests.push(constraints);
        if (camera.permission === "denied") {
            throw new DOMException("Permission denied", "NotAllowedError");
        }
        if (camera.permission === "pending") {
            return new Promise((resolve) => {
                camera.resolvePermission = () => resolve(stream());
            });
        }
        return stream();
    };
}"""


def camera_button(page):
    return page.get_by_role("button", name="Scan with camera", exact=True)


def show_codes(page, *codes):
    page.evaluate(
        "codes => { window.bottleCamera.detections = codes.map(rawValue => "
        "({format: 'code_128', rawValue})); }",
        list(codes),
    )


def expect_live_preview(page):
    preview = page.locator("[data-field-camera-video]")
    expect(preview).to_be_visible()
    page.wait_for_function(
        """() => {
            const video = document.querySelector('[data-field-camera-video]');
            return video?.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA &&
                video.srcObject?.getVideoTracks()[0]?.readyState === 'live';
        }"""
    )
    formats = page.evaluate("window.bottleCamera.requestedFormats")
    assert formats and all(requested == ["code_128"] for requested in formats)
    request = page.evaluate("window.bottleCamera.requests.at(-1)")
    assert request["video"] and not request.get("audio")
    return preview


def test_camera_uses_the_connected_planned_sample_filter(page: Page, demo: Lab, planned_samples):
    page.add_init_script(CAMERA_BROWSER)
    sample = planned_samples[0]
    code = f"PLN-{sample.submission_id}-{sample.pk}-02"
    open_planned_samples(page, demo)
    scan = camera_button(page)
    expect(scan).to_be_enabled()
    assert page.evaluate("window.bottleCamera.requests") == []
    scan.click()
    expect_live_preview(page)

    show_codes(page, code)

    row = sample_row(page, sample)
    expect(row).to_contain_text("Match the label to draft revision")
    expect(page.locator("[data-field-plan]")).to_have_count(1)
    assert parse_qs(urlsplit(page.url).query)["bottle_code"] == [code]
    expect(page.get_by_role("dialog")).to_be_hidden()


@pytest.mark.parametrize("lookup", ["offline-planned", "offline-shipment", "connected-shipment"])
def test_camera_opens_the_matching_prepared_collection_plan(
    page: Page, demo: Lab, planned_samples, lookup
):
    page.add_init_script(CAMERA_BROWSER)
    first, target, *_ = planned_samples
    shipment = target.submission
    code = f"PLN-{shipment.pk}-{target.pk}-02"
    if lookup == "offline-planned":
        open_planned_samples(page, demo)
        search = page.get_by_role("search", name="Filter planned samples")
        prepare_samples(page, first, target)
    else:
        prepare = open_shipment(page, demo, shipment)
        search = shipment_bottle_lookup(page)
        expect(camera_button(page)).to_be_disabled()
        prepare.click()
        expect(search.get_by_label("Planned bottle code")).to_be_enabled()
    offline = lookup.startswith("offline-")
    if offline:
        disconnect(page)

    opened = []

    def track_request(request):
        if request.is_navigation_request() or request.url.endswith("/collect/"):
            opened.append(request)

    page.on("request", track_request)
    assert page.evaluate("window.bottleCamera.requests") == []
    camera_button(page).click()
    preview = expect_live_preview(page)

    show_codes(page, f"PLN-{shipment.pk}-{first.pk}-01", code)
    expect(page.locator("[data-field-camera-status]")).to_have_text(
        "Show one bottle barcode at a time."
    )
    dialog = page.get_by_role("dialog", name="Record collection")
    expect(dialog).to_be_hidden()
    assert opened == []

    show_codes(page, code)

    plan = dialog.get_by_role("region", name="Collection plan")
    expect(plan.get_by_role("cell", name=code, exact=True)).to_be_visible()
    expect(field(dialog, "Collection location")).to_have_value(target.collection_location)
    expect(dialog.locator("[data-field-prepared]")).to_have_count(int(offline))
    expect(preview).to_be_hidden()
    assert preview.evaluate("video => video.srcObject === null")
    assert page.evaluate("window.bottleCamera.tracks.map(track => track.readyState)") == ["ended"]
    if offline:
        assert opened == []
    else:
        assert len(opened) == 1
        collect_url = reverse("field:collect-sample", args=[shipment.pk, target.pk])
        assert opened[0].url.endswith(collect_url)
        assert opened[0].headers["x-field-collection-scope"]

    dialog.get_by_role("button", name="Close form", exact=True).click()
    expect(search.get_by_label("Planned bottle code")).to_be_focused()


def test_denied_and_cancelled_camera_leave_bottle_entry_available(
    page: Page, demo: Lab, planned_samples
):
    page.add_init_script(CAMERA_BROWSER)
    open_planned_samples(page, demo)
    scan = camera_button(page)
    cancel = page.get_by_role("button", name="Cancel scan", exact=True)
    status = page.locator("[data-field-camera-status]")
    bottle = page.get_by_label("Planned bottle code", exact=True)
    sample = planned_samples[0]
    code = f"PLN-{sample.submission_id}-{sample.pk}-01"

    page.evaluate("window.bottleCamera.permission = 'denied'")
    bottle.fill(code)
    scan.click()
    expect(status).to_contain_text("Camera access was denied.")
    expect(bottle).to_be_focused()
    expect(bottle).to_have_value(code)

    page.evaluate("window.bottleCamera.permission = 'pending'")
    scan.click()
    page.wait_for_function("typeof window.bottleCamera.resolvePermission === 'function'")
    cancel.click()
    expect(scan).to_be_focused()
    show_codes(page, code)
    page.evaluate("window.bottleCamera.resolvePermission()")
    page.wait_for_function("window.bottleCamera.tracks[0]?.readyState === 'ended'")
    expect(cancel).to_be_hidden()
    expect(page.locator("[data-field-camera-video]")).to_be_hidden()
    assert page.evaluate("window.bottleCamera.requests.length") == 2
    assert not parse_qs(urlsplit(page.url).query).get("bottle_code")

    show_codes(page)
    page.evaluate("window.bottleCamera.permission = 'granted'")
    scan.click()
    preview = expect_live_preview(page)
    cancel.press("Escape")
    expect(scan).to_be_focused()
    expect(preview).to_be_hidden()
    assert page.evaluate("window.bottleCamera.tracks.map(track => track.readyState)") == [
        "ended",
        "ended",
    ]

    bottle.press("Enter")
    expect(sample_row(page, sample)).to_contain_text("Match the label to draft revision")


def test_camera_stays_hidden_when_native_code_128_is_unavailable(
    page: Page, demo: Lab, planned_samples
):
    page.add_init_script(CAMERA_BROWSER + "\nwindow.bottleCamera.formats = ['qr_code'];")
    open_planned_samples(page, demo)
    sample = planned_samples[0]
    code = f"PLN-{sample.submission_id}-{sample.pk}-01"
    expect(camera_button(page)).to_be_hidden()
    assert page.evaluate("window.bottleCamera.requests") == []

    bottle = page.get_by_label("Planned bottle code", exact=True)
    bottle.press_sequentially(code)
    bottle.press("Enter")
    expect(sample_row(page, sample)).to_contain_text("Match the label to draft revision")
    expect(camera_button(page)).to_be_hidden()


def test_revocation_seen_in_another_tab_stops_an_open_camera(page: Page, demo: Lab):
    page.add_init_script(CAMERA_BROWSER)
    other = page.context.new_page()
    page.bring_to_front()
    open_planned_samples(page, demo)
    expect(page.get_by_role("region", name="Saved collections")).to_contain_text(
        "No collections are saved on this device."
    )
    scan = camera_button(page)
    scan.click()
    preview = expect_live_preview(page)
    # The open tab must learn the revocation from browser storage without a server reply.
    status_url = reverse("field:collection-status")
    page.route(f"**{status_url}", lambda route: route.abort())

    registration = FieldDevice.objects.get(owner__username="demo_client")
    field_devices.revoke_device(
        actor=User.objects.get(username="demo_custodian"),
        pk=registration.pk,
        reason="Retired tablet.",
    )
    other.goto(reverse("field:device"))
    expect(other.locator(".vr-page-meta .vr-status")).to_have_text("Revoked")
    other.wait_for_function(
        """() => new Promise((resolve, reject) => {
            const scope = document.querySelector('[data-field-revoked]').dataset.scope;
            const opening = indexedDB.open('vr-field-collections');
            opening.onerror = () => reject(opening.error);
            opening.onsuccess = () => {
                const db = opening.result;
                const read = db.transaction('revoked').objectStore('revoked').get(scope);
                read.onsuccess = () => resolve(Boolean(read.result));
                read.onerror = () => reject(read.error);
                db.close();
            };
        })"""
    )
    expect(preview).to_be_visible()

    page.evaluate("window.dispatchEvent(new Event('focus'))")

    expect(page.locator("[data-field-preparation-status]")).to_contain_text(
        "This browser registration was revoked."
    )
    expect(preview).to_be_hidden()
    expect(scan).to_be_disabled()
    assert page.evaluate("window.bottleCamera.tracks[0].readyState") == "ended"
