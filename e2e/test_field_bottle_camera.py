"""Exercise bottle lookup with synthetic camera streams and Code 128 labels."""

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from barcode import Code128
from conftest import Lab
from django.urls import reverse
from helpers import field
from playwright.sync_api import Page, expect
from test_field_collection import open_planned_samples
from test_prepared_field_samples import (
    disconnect,
    launch_field_offline,
    open_shipment,
    prepare_samples,
    reopened_bottle_lookup,
    sample_row,
    shipment_bottle_lookup,
    wait_for_field_launch,
)
from test_prepared_field_samples import planned_samples as planned_samples

from accounts.models import User
from commercial import field_devices
from commercial.labels import planned_bottle_groups
from commercial.models import FieldDevice

pytestmark = pytest.mark.django_db(transaction=True)

CAMERA_BROWSER = """{
    const camera = window.bottleCamera = {
        formats: ["code_128"],
        requestedFormats: [],
        requests: [],
        tracks: [],
        detections: [],
        frame: {},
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
        canvas.width = 960;
        canvas.height = 540;
        const video = canvas.captureStream(0);
        const [track] = video.getVideoTracks();
        camera.tracks.push(track);
        const context = canvas.getContext("2d");
        function paint() {
            if (track.readyState === "ended") return;
            const {
                width = 960, height = 540, top = 177, moduleWidth = 2,
                starts = [], tops = [], patterns = [],
            } = camera.frame;
            if (canvas.width !== width) canvas.width = width;
            if (canvas.height !== height) canvas.height = height;
            track.requestFrame();
            context.fillStyle = "white";
            context.fillRect(0, 0, width, height);
            context.fillStyle = "black";
            patterns.forEach((pattern, index) => {
                const center = (index + 0.5) * width / patterns.length;
                const left = starts[index] ?? Math.round(center - pattern.length * moduleWidth / 2);
                Array.from(pattern).forEach((bar, offset) => {
                    if (bar === "1") {
                        context.fillRect(
                            left + offset * moduleWidth, tops[index] ?? top, moduleWidth, 120
                        );
                    }
                });
            });
            setTimeout(paint, 100);
        }
        paint();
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


def planned_bottle_code(sample, number):
    codes = [code for _, bottles in planned_bottle_groups(sample) for _, code in bottles]
    return codes[number - 1]


def show_codes(page, *codes):
    page.evaluate(
        "codes => { window.bottleCamera.detections = codes.map(rawValue => "
        "({format: 'code_128', rawValue})); }",
        list(codes),
    )


def show_barcode_frame(page, *codes, layout=None):
    """Draw real Code 128 bars into the camera stream, using the label printer's encoder."""
    page.evaluate(
        "frame => { window.bottleCamera.frame = frame; }",
        {"patterns": [Code128(code).build()[0] for code in codes], **(layout or {})},
    )


def expect_live_preview(page, *, native=True):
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
    if native:
        assert formats and all(requested == ["code_128"] for requested in formats)
    else:
        assert formats == []
    request = page.evaluate("window.bottleCamera.requests.at(-1)")
    assert request["video"] and not request.get("audio")
    return preview


@pytest.mark.parametrize("reader", ["native", "bundled", "native-error"])
def test_camera_uses_the_connected_planned_sample_filter(
    page: Page, demo: Lab, planned_samples, reader
):
    detector_setup = {
        "native": "",
        "bundled": "window.BarcodeDetector = undefined;",
        "native-error": """
            window.BarcodeDetector.prototype.detect = async () => {
                window.bottleCamera.nativeFailed = true;
                throw new Error('Native detection failed');
            };
        """,
    }
    page.add_init_script(f"{CAMERA_BROWSER}\n{detector_setup[reader]}")
    sample = planned_samples[0]
    code = planned_bottle_code(sample, 2)
    open_planned_samples(page, demo)
    scan = camera_button(page)
    expect(scan).to_be_enabled()
    assert page.evaluate("window.bottleCamera.requests") == []
    if reader == "bundled":
        page.evaluate("window.bottleCamera.permission = 'denied'")
        scan.click()
        expect(page.locator("[data-field-camera-status]")).to_contain_text(
            "Camera access was denied."
        )
        expect(page.get_by_label("Planned bottle code", exact=True)).to_be_focused()
        page.evaluate("window.bottleCamera.permission = 'granted'")
    scan.click()
    expect_live_preview(page, native=reader != "bundled")

    if reader == "native":
        show_codes(page, code)
    else:
        show_barcode_frame(page, "C-00000001")
        expect(page.locator("[data-field-camera-status]")).to_contain_text(
            "This barcode does not contain a full planned bottle code."
        )
        if reader == "native-error":
            assert page.evaluate("window.bottleCamera.nativeFailed")
        show_barcode_frame(page, code)

    row = sample_row(page, sample)
    expect(row).to_contain_text("Match the label to draft revision")
    expect(page.locator("[data-field-plan]")).to_have_count(1)
    assert parse_qs(urlsplit(page.url).query)["bottle_code"] == [code]
    expect(page.get_by_role("dialog")).to_be_hidden()


@pytest.mark.parametrize(
    ("lookup", "native"),
    [
        ("offline-planned", True),
        ("offline-shipment", True),
        ("connected-shipment", True),
        ("offline-shipment", False),
    ],
    ids=["offline-planned", "offline-shipment", "connected-shipment", "offline-bundled"],
)
def test_camera_opens_the_matching_prepared_collection_plan(
    page: Page, demo: Lab, planned_samples, lookup, native
):
    page.add_init_script(
        CAMERA_BROWSER + ("" if native else "\nwindow.bottleCamera.formats = ['qr_code'];")
    )
    first, target, *_ = planned_samples
    shipment = target.submission
    first_code = planned_bottle_code(first, 1)
    code = planned_bottle_code(target, 2)
    show = show_codes if native else show_barcode_frame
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

    requests = []

    def track_request(request):
        if (
            (offline and urlsplit(request.url).scheme in {"http", "https"})
            or request.is_navigation_request()
            or request.url.endswith("/collect/")
        ):
            requests.append(request)

    page.on("request", track_request)
    assert page.evaluate("window.bottleCamera.requests") == []
    camera_button(page).click()
    preview = expect_live_preview(page, native=native)

    status = page.locator("[data-field-camera-status]")
    dialog = page.get_by_role("dialog", name="Record collection")
    if not native:
        two_codes = ("PLN-12-34-01", "PLN-12-34-02")
        # At this size and placement the bundled reader decodes the first label
        # and localizes a second label whose contents it cannot decode.
        show_barcode_frame(
            page,
            *two_codes,
            layout={
                "width": 1280,
                "height": 480,
                "top": 165,
                "moduleWidth": 3,
                "starts": [70, 737],
            },
        )
        expect(status).to_have_text("Show one bottle barcode at a time.")
        expect(preview).to_be_visible()
        expect(search.get_by_label("Planned bottle code")).to_have_value("")
        expect(dialog).to_be_hidden()
        assert not requests

        show_barcode_frame(page, "C-00000001")
        expect(status).to_contain_text("This barcode does not contain a full planned bottle code.")
        # Fixed code patterns keep this frame independent of generated database IDs.
        # Separating the two labels vertically lets the bundled reader decode both.
        show_barcode_frame(
            page,
            *two_codes,
            layout={
                "width": 1280,
                "height": 960,
                "moduleWidth": 3,
                "starts": [70, 737],
                "tops": [100, 550],
            },
        )
    else:
        show_codes(page, first_code, code)
    expect(status).to_have_text("Show one bottle barcode at a time.")
    expect(preview).to_be_visible()
    expect(search.get_by_label("Planned bottle code")).to_have_value("")
    expect(dialog).to_be_hidden()
    assert not requests

    show(page, code)

    plan = dialog.get_by_role("region", name="Collection plan")
    expect(plan.get_by_role("cell", name=code, exact=True)).to_be_visible()
    expect(field(dialog, "Collection location")).to_have_value(target.collection_location)
    expect(dialog.locator("[data-field-prepared]")).to_have_count(int(offline))
    expect(preview).to_be_hidden()
    assert preview.evaluate("video => video.srcObject === null")
    assert page.evaluate("window.bottleCamera.tracks.map(track => track.readyState)") == ["ended"]
    if offline:
        assert not requests
    else:
        [opened] = requests
        collect_url = reverse("field:collect-sample", args=[shipment.pk, target.pk])
        assert opened.url.endswith(collect_url)
        assert opened.headers["x-field-collection-scope"]

    dialog.get_by_role("button", name="Close form", exact=True).click()
    expect(search.get_by_label("Planned bottle code")).to_be_focused()


@pytest.mark.only_browser("chromium")
@pytest.mark.parametrize("native", [True, False], ids=["native", "bundled"])
def test_first_camera_scan_from_reopened_field_work_is_available_offline(
    page: Page, demo: Lab, planned_samples, settings, native
):
    context = page.context
    context.add_init_script(
        CAMERA_BROWSER + ("" if native else "\nwindow.BarcodeDetector = undefined;")
    )
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    page.clock.install()
    sample = planned_samples[1]
    shipment = sample.submission
    shipment.refresh_from_db()
    code = planned_bottle_code(sample, 2)
    open_shipment(page, demo, shipment).click()
    expect(page.locator("[data-field-preparation-status]")).to_contain_text(
        "3 of 3 eligible samples ready offline."
    )
    wait_for_field_launch(page)

    launch = launch_field_offline(page)
    assert context.pages == [launch]
    lookup = reopened_bottle_lookup(launch)
    bottle = field(lookup, "Planned bottle code")
    scan = camera_button(launch)
    requests = []

    def track_request(request):
        if request.is_navigation_request() or request.resource_type in {"fetch", "xhr"}:
            requests.append(request.url)

    launch.on("request", track_request)
    assert launch.evaluate("window.bottleCamera.requests") == []
    if not native:
        launch.evaluate("window.bottleCamera.permission = 'denied'")
        scan.click()
        expect(launch.locator("[data-field-camera-status]")).to_contain_text(
            "Camera access was denied."
        )
        expect(bottle).to_be_focused()
        expect(bottle).to_be_editable()
        launch.evaluate("window.bottleCamera.permission = 'granted'")

    scan.click()
    preview = expect_live_preview(launch, native=native)
    show = show_codes if native else show_barcode_frame
    show(launch, code)
    plan = launch.get_by_role("region", name="Collection plan")
    expect(plan.get_by_role("cell", name=code, exact=True)).to_be_visible()
    expect(plan).to_contain_text(f"Draft revision {shipment.revision}.")
    expect(field(launch, "Collection location")).to_have_value(sample.collection_location)
    expect(preview).to_be_hidden()
    assert preview.evaluate("video => video.srcObject === null")
    assert launch.evaluate("window.bottleCamera.tracks[0].readyState") == "ended"

    if native:
        launch.get_by_role("button", name="Back to prepared samples", exact=True).click()
        show_codes(launch)
        scan.click()
        expect_live_preview(launch)
        launch.clock.fast_forward(timedelta(days=1, minutes=1) // timedelta(milliseconds=1))
        expect(launch.locator("[data-field-offline-status]")).to_contain_text(
            "Offline access has expired."
        )
        expect(lookup).to_be_hidden()
        expect(preview).to_be_hidden()
        assert launch.evaluate("window.bottleCamera.tracks.at(-1).readyState") == "ended"
    assert requests == []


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
    code = planned_bottle_code(sample, 1)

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


def test_camera_stays_hidden_without_camera_api(page: Page, demo: Lab, planned_samples):
    page.add_init_script(
        CAMERA_BROWSER
        + "\nwindow.BarcodeDetector = navigator.mediaDevices.getUserMedia = undefined;"
    )
    open_planned_samples(page, demo)
    sample = planned_samples[0]
    code = planned_bottle_code(sample, 1)
    expect(camera_button(page)).to_be_hidden()
    assert page.evaluate("window.bottleCamera.requests") == []

    bottle = page.get_by_label("Planned bottle code", exact=True)
    bottle.press_sequentially(code)
    bottle.press("Enter")
    expect(sample_row(page, sample)).to_contain_text("Match the label to draft revision")
    expect(camera_button(page)).to_be_hidden()


@pytest.mark.parametrize(
    ("channel", "can_purge"),
    [("broadcast", True), ("storage", True), ("broadcast", False)],
    ids=["broadcast", "storage", "purge-unavailable"],
)
def test_revocation_seen_in_another_tab_stops_an_open_camera(
    page: Page, demo: Lab, channel, can_purge
):
    if channel == "storage":
        page.context.add_init_script("window.BroadcastChannel = undefined")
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
    if not can_purge:
        other.add_init_script(
            """const transaction = IDBDatabase.prototype.transaction;
            IDBDatabase.prototype.transaction = function(stores, mode, ...options) {
                if (mode === 'readwrite' && Array.isArray(stores) && stores.includes('drafts')) {
                    throw new DOMException('Site storage cannot write', 'QuotaExceededError');
                }
                return transaction.call(this, stores, mode, ...options);
            };"""
        )
    other.goto(reverse("field:device"))
    expect(other.locator(".vr-page-meta .vr-status")).to_have_text("Revoked")
    if not can_purge:
        expect(
            other.get_by_text("Some saved field records may still be on this device.", exact=False)
        ).to_be_visible()
    else:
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
    # The camera and its status must update even while this tab has no focus.
    notice = page.locator("#field-samples-closed")
    expect(notice).to_be_visible()
    expect(notice).to_contain_text("This browser registration was revoked.")
    expect(notice).not_to_contain_text("sign in again")
    expect(preview).to_be_hidden()
    expect(scan).to_have_count(0)
    assert page.evaluate("window.bottleCamera.tracks[0].readyState") == "ended"
