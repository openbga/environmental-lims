"""A registered sampler attaches photos to a recorded field collection (#240)."""

import re
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from helpers import field, pick, sign_in, sign_out
from playwright.sync_api import Page, expect
from test_dispatch_photos import photo_file
from test_field_dispatch import _register_browser
from test_field_new_collection import SAMPLE_ID, water_test
from test_field_new_collection_send import save_offline, saved_panel, send_button
from test_prepared_field_samples import open_field_connected

from accounts.models import User
from commercial import collection_photos, field_devices, submissions
from commercial.models import CollectionPhoto, FieldDevice, Submission

pytestmark = pytest.mark.django_db(transaction=True)
ADD_PHOTO = "Add collection photo"
DOWNLOAD = re.compile(r"^Download sampling point photo\b", re.IGNORECASE)


@pytest.fixture
def planned_sample(demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    return submission.samples.get(client_sample_id="TC-OF001-PLAN")


def record(sample, device):
    submission = sample.submission
    submission.refresh_from_db()
    field_devices.record_collection(
        actor=device.owner,
        browser_id=device.browser_id,
        submission_id=submission.pk,
        sample_id=sample.pk,
        expected_revision=submission.revision,
        collected_at=timezone.now().replace(second=0, microsecond=0) - timedelta(hours=1),
        collector_name="Synthetic sampler",
        collection_location="Synthetic outfall port",
        delivery_id=uuid4(),
        time_zone="America/New_York",
    )
    return collection_photos.collection_events(submission).get(after__sample_id=sample.pk)


def attach(page, row, image):
    row.get_by_role("link", name=re.compile(f"^{ADD_PHOTO}")).click()
    dialog = page.get_by_role("dialog", name=ADD_PHOTO, exact=True)
    pick(field(dialog, "Photo shows"), "sampling_point")
    field(dialog, "Photo file").set_input_files(image)
    dialog.get_by_role("button", name=ADD_PHOTO, exact=True).click()
    return dialog


def capture(request, page, locator, name):
    """Opt-in screenshots (--screenshots-dir) at 1280 px light and 390 px dark."""
    if output := request.config.getoption("--screenshots-dir"):
        for width, scheme in ((1280, "light"), (390, "dark")):
            page.set_viewport_size({"width": width, "height": 900})
            page.emulate_media(color_scheme=scheme)
            locator.screenshot(path=Path(output) / f"collection-photo-{name}-{width}-{scheme}.png")
        page.set_viewport_size({"width": 1280, "height": 900})
        page.emulate_media(color_scheme="light")


def download(page, scope):
    with page.expect_download() as downloaded:
        scope.get_by_role("link", name=DOWNLOAD).first.click()
    return Path(downloaded.value.path()).read_bytes()


def hold_photo_read(upload):
    # Hold the first file read until the sampler acts, then allow a normal retry.
    upload.evaluate("""input => {
        const file = input.files[0];
        const read = file.arrayBuffer.bind(file);
        file.arrayBuffer = () => new Promise(resolve => {
            window.finishRead = () => {
                delete file.arrayBuffer;
                resolve(read());
            };
        });
    }""")


@pytest.mark.only_browser("chromium")
@pytest.mark.parametrize("interruption", ["change-subject", "cancel"])
def test_interrupted_photo_preparation_requires_another_submit(
    page, demo, planned_sample, interruption
):
    _register_browser(page, demo.password, "Synthetic photo tablet")
    event = record(planned_sample, FieldDevice.objects.get(name="Synthetic photo tablet"))
    if interruption == "cancel":
        page.route("**/htmx.min.js", lambda route: route.abort())
    page.goto(reverse("field:add-collection-photo", args=[planned_sample.submission_id, event.pk]))
    subject = field(page, "Photo shows")
    pick(subject, "sample" if interruption == "change-subject" else "label")
    upload = field(page, "Photo file")
    image = photo_file("synthetic-label.png", "PNG", "navy")
    upload.set_input_files(image)
    hold_photo_read(upload)
    submit = page.get_by_role("button", name=ADD_PHOTO, exact=True)
    submit.click()
    expect(submit).to_be_disabled()
    if interruption == "cancel":
        with page.expect_event("dialog") as warning:
            page.once("dialog", lambda dialog: dialog.dismiss())
            page.get_by_role("link", name="Cancel", exact=True).click()
        assert warning.value.type == "beforeunload"
    else:
        pick(subject, "label")
    page.evaluate("window.finishRead()")
    expect(page.locator("[data-photo-status]")).to_have_text(
        "Review the photo and what it shows, then submit again."
    )
    assert not CollectionPhoto.objects.filter(collection=event).exists()
    submit.click()
    expect(page.get_by_text("Collection photo recorded.", exact=True)).to_be_visible()
    photo = CollectionPhoto.objects.get(collection=event)
    assert (photo.kind, photo.sha256) == ("label", sha256(image["buffer"]).hexdigest())


@pytest.mark.only_browser("chromium")
@pytest.mark.parametrize("keep_editing", [False, True], ids=["discard", "keep"])
def test_discard_prompt_stops_photo_preparation(page, demo, planned_sample, keep_editing):
    _register_browser(page, demo.password, "Synthetic photo tablet")
    event = record(planned_sample, FieldDevice.objects.get(name="Synthetic photo tablet"))
    page.goto(reverse("client_commercial:submission-detail", args=[planned_sample.submission_id]))
    page.get_by_role("link", name=re.compile(f"^{ADD_PHOTO}")).click()
    dialog = page.get_by_role("dialog", name=ADD_PHOTO, exact=True)
    pick(field(dialog, "Photo shows"), "label")
    upload = field(dialog, "Photo file")
    image = photo_file("synthetic-label.png", "PNG", "navy")
    upload.set_input_files(image)
    hold_photo_read(upload)
    submit = dialog.get_by_role("button", name=ADD_PHOTO, exact=True)
    submit.click()
    dialog.get_by_role("button", name="Close form").click()
    confirm = page.get_by_role("dialog", name="Discard unsaved changes?")
    keep = confirm.get_by_role("button", name="Keep editing")
    expect(keep).to_be_focused()
    if keep_editing:
        # A slow read can outlast the entire confirmation.
        keep.click()
        expect(confirm).to_be_hidden()
    page.evaluate("window.finishRead()")
    expect(dialog.locator("[data-photo-status]")).to_have_text(
        "Review the photo and what it shows, then submit again."
    )
    assert not CollectionPhoto.objects.filter(collection=event).exists()
    if not keep_editing:
        confirm.get_by_role("button", name="Discard changes").click()
        expect(dialog).to_be_hidden()
        return

    expect(upload).to_have_value(re.compile(r"synthetic-label\.png$"))
    submit.click()
    expect(page.get_by_text("Collection photo recorded.", exact=True)).to_be_visible()
    photo = CollectionPhoto.objects.get(collection=event)
    assert (photo.kind, photo.sha256) == ("label", sha256(image["buffer"]).hexdigest())


@pytest.mark.only_browser("chromium")
def test_full_page_keeps_unsent_photo_after_blocked_upload(page, demo, planned_sample):
    _register_browser(page, demo.password, "Synthetic photo tablet")
    event = record(planned_sample, FieldDevice.objects.get(name="Synthetic photo tablet"))
    page.route("**/htmx.min.js", lambda route: route.abort())
    page.goto(reverse("field:add-collection-photo", args=[planned_sample.submission_id, event.pk]))
    prompts = []

    def stay(dialog):
        prompts.append(dialog.type)
        dialog.dismiss()

    page.on("dialog", stay)
    assert page.evaluate("window.dispatchEvent(new Event('beforeunload', {cancelable: true}))")
    upload = field(page, "Photo file")
    upload.set_input_files({"name": "notes.png", "mimeType": "image/png", "buffer": b"notes"})
    submit = page.get_by_role("button", name=ADD_PHOTO, exact=True)
    submit.click()
    expect(page.locator("[data-photo-status]")).to_have_text("Choose what the photo shows.")
    cancel = page.get_by_role("link", name="Cancel", exact=True)
    cancel.click()
    assert prompts == ["beforeunload"]
    expect(upload).to_have_value(re.compile(r"notes\.png$"))

    # The server clears a rejected file, but returns the unsent photo subject.
    pick(field(page, "Photo shows"), "label")
    submit.click()
    expect(page.get_by_text("Upload a readable, still JPEG or PNG photo.")).to_be_visible()
    expect(upload).to_have_value("")
    cancel.click()
    assert prompts == ["beforeunload", "beforeunload"]

    image = photo_file("synthetic-label.png", "PNG", "navy")
    upload.set_input_files(image)
    submit.click()
    expect(page.get_by_text("Collection photo recorded.", exact=True)).to_be_visible()
    assert prompts == ["beforeunload", "beforeunload"]
    photo = CollectionPhoto.objects.get(collection=event)
    assert (photo.kind, photo.sha256) == ("label", sha256(image["buffer"]).hexdigest())


@pytest.mark.browser_context_args(service_workers="block")
def test_sampler_attaches_and_intake_downloads_collection_photos(
    page: Page, demo: Lab, planned_sample, request
):
    sample = planned_sample
    submission = sample.submission
    image = photo_file("synthetic-sampling-point.jpg", "JPEG", "slategray")
    digest = sha256(image["buffer"]).hexdigest()
    _register_browser(page, demo.password, "Synthetic collection photo tablet")
    device = FieldDevice.objects.get(name="Synthetic collection photo tablet")
    event = record(sample, device)
    detail = reverse("client_commercial:submission-detail", args=[submission.pk])

    page.goto(detail)
    panel = page.get_by_role("region", name="Field collections")
    row = panel.locator("[data-field-collection]").filter(has_text=sample.client_sample_id)
    expect(row).to_contain_text("Collection photos (0)")
    dialog = attach(page, row, image)
    expect(dialog).to_be_hidden()
    expect(page.get_by_text("Collection photo recorded.", exact=True)).to_be_visible()
    expect(row).to_contain_text("Collection photos (1)")
    expect(row).to_contain_text("reached the laboratory")
    capture(request, page, row, "panel")
    assert download(page, row) == image["buffer"]

    # The same file and type confirms the photo; refused files say why and add nothing.
    attach(page, row, image)
    expect(page.get_by_text("This collection photo was already recorded.")).to_be_visible()
    for refused, message in (
        (photo_file("too-many-pixels.png", "PNG", "navy", (4_001, 4_001)), "16 million pixels"),
        (
            {"name": "notes.png", "mimeType": "image/png", "buffer": b"synthetic text"},
            "still JPEG or PNG",
        ),
    ):
        dialog = attach(page, row, refused)
        expect(dialog.get_by_text(message, exact=False)).to_be_visible()
        # The re-rendered form can be sent again with another file.
        expect(dialog.get_by_role("button", name=ADD_PHOTO, exact=True)).to_be_enabled()
        capture(request, page, dialog, "refused")
        page.goto(detail)
    expect(row).to_contain_text("Collection photos (1)")
    assert CollectionPhoto.objects.filter(collection=event).count() == 1

    submitted = submissions.submit_submission(
        actor=device.owner,
        submission_id=submission.pk,
        expected_revision=Submission.objects.get(pk=submission.pk).revision,
    )
    sign_out(page, "^demo_client")
    sign_in(page, "demo_custodian", demo.password)
    page.goto(reverse("commercial:submission-detail", args=[submission.pk]))
    history = page.get_by_role("region", name="History")
    expect(history.get_by_text("Sampler’s collection photos (1)")).to_be_visible()
    expect(history.get_by_text("Collection photo added")).to_be_visible()
    assert sha256(download(page, history)).hexdigest() == digest

    submissions.accept_submission(
        actor=User.objects.get(username="demo_custodian"),
        submission_id=submitted.pk,
        snapshot_number=submitted.snapshots.latest("number").number,
    )
    page.goto(reverse("commercial:submission-receive", args=[submission.pk, sample.pk]))
    sampler = page.get_by_role("region", name="Sampler’s field data")
    expect(sampler.get_by_text("Sampler’s collection photos (1)")).to_be_visible()
    assert download(page, sampler) == image["buffer"]


def test_a_new_collection_sent_from_the_field_takes_photos(page: Page, demo: Lab):
    launch = save_offline(page, demo, water_test())
    device = open_field_connected(launch)
    panel = saved_panel(device)
    send_button(panel).click()
    sent = panel.locator("[data-field-new-sent-list]")
    sent.get_by_role("link", name=re.compile(r"^Open SUB-")).click()

    image = photo_file("synthetic-new-collection-label.png", "PNG", "darkgreen")
    row = device.get_by_role("region", name="Field collections").locator("[data-field-collection]")
    row = row.filter(has_text=SAMPLE_ID)
    expect(row).to_contain_text("Collection photos (0)")
    row.get_by_role("link", name=re.compile(f"^{ADD_PHOTO}")).click()
    dialog = device.get_by_role("dialog", name=ADD_PHOTO, exact=True)
    pick(field(dialog, "Photo shows"), "label")
    field(dialog, "Photo file").set_input_files(image)
    dialog.get_by_role("button", name=ADD_PHOTO, exact=True).click()
    expect(device.get_by_text("Collection photo recorded.", exact=True)).to_be_visible()
    expect(row).to_contain_text("Collection photos (1)")
    with device.expect_download() as downloaded:
        row.get_by_role("link", name=re.compile(r"^Download bottle label photo")).click()
    assert Path(downloaded.value.path()).read_bytes() == image["buffer"]

    submission = Submission.objects.get(samples__client_sample_id=SAMPLE_ID)
    photo = CollectionPhoto.objects.get()
    assert photo.collection.object_id == str(submission.pk)
    assert submission.snapshots.get().data["field_submission"]["delivery_id"]
