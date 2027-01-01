"""Start and save an unplanned field collection offline, then recover it (#213)."""

import re
from datetime import timedelta

import pytest
from conftest import NARROW, Lab
from django.urls import reverse
from helpers import expect_chosen, field, make_user, native_select, pick, sign_in, sign_out
from playwright.sync_api import Page, expect
from test_field_collection import open_planned_samples
from test_prepared_field_samples import (
    launch_field_offline,
    open_field_connected,
    wait_for_field_launch,
)

from commercial import field_devices
from commercial.forms import SubmissionSampleForm
from commercial.models import FieldDevice, Submission, SubmissionSample
from core.models import AuditEvent
from receipt.models import Client, Project
from receipt.widgets import test_option_data as option_data

pytestmark = pytest.mark.django_db(transaction=True)

PROJECT = "Test Creek Outfall 001"
SAMPLE_ID = "SYN-UNPLANNED-213"
SAVED_NOTE = "Saved on this device · Not sent to the laboratory"
NOT_RECEIVED = "The laboratory has not received this collection."
LOCATION = "Synthetic Test Creek footbridge, unplanned grab"


def water_test():
    return SubmissionSampleForm.base_fields["tests"].queryset.filter(matrix="water").first()


def prepare_project(page, demo, name=PROJECT):
    open_planned_samples(page, demo)
    page.goto(reverse("field:device"))
    page.get_by_role("link", name="New collections", exact=True).click()
    expect(page.get_by_role("heading", name="New collections", level=1)).to_be_visible()
    row = page.get_by_role("row").filter(has=page.get_by_role("link", name=name, exact=True))
    row.get_by_role("checkbox", name=f"Select {name}", exact=True).check()
    page.get_by_role("button", name="Prepare for offline use", exact=True).click()
    expect(row.get_by_text(re.compile(r"^Ready offline · Choices prepared "))).to_be_visible()
    wait_for_field_launch(page)
    return row


def start_button(launch, name=PROJECT):
    return launch.locator("[data-field-offline-projects]").get_by_role(
        "button", name=f"Start new collection · {name}", exact=True
    )


def saved_button(launch, sample=SAMPLE_ID, name=PROJECT):
    return launch.locator("[data-field-offline-new-collections]").get_by_role(
        "button", name=f"Open {sample} · {name}", exact=True
    )


def choose_intended_test(form, test):
    box = form.get_by_role("combobox", name="Intended tests")
    box.click()
    box.fill(test.analyte.name)
    form.page.locator(".ts-dropdown").get_by_role("option").filter(
        has_text=re.compile(rf"^{re.escape(test.analyte.name)} · {re.escape(test.method.code)}")
    ).first.click()
    box.fill("")
    form.page.keyboard.press("Escape")


def fill_grab(form, test, sample=SAMPLE_ID):
    field(form, "Your sample ID").fill(sample)
    pick(field(form, "Matrix"), "water")
    pick(field(form, "Sample source"), "surface_water")
    pick(field(form, "Collection time zone"), "America/Chicago")
    field(form, "Collected at").fill("2025-01-15T08:45")
    field(form, "Collector").fill("Example field sampler")
    field(form, "Collection location").fill(LOCATION)
    choose_intended_test(form, test)
    first = form.locator("[data-formset-row]").first
    pick(field(first, "Container type"), label="1 L plastic (HDPE)")
    pick(field(first, "Preservative"), label="HNO3 (nitric acid)")
    field(first, "Quantity").fill("2")


def save(form):
    form.get_by_role("button", name="Save on this device", exact=True).click()


def intercept_saved_read(page: Page, *, abort: bool):
    """Abort or hold the next read of an individual new collection, leaving list reads alone."""
    page.evaluate(
        """(abort) => {
            const get = IDBObjectStore.prototype.get;
            IDBObjectStore.prototype.get = function (...args) {
                const request = get.apply(this, args);
                const tx = this.transaction;
                if (this.name === "collections" && tx.db.name === "vr-field-new-collections") {
                    IDBObjectStore.prototype.get = get;
                    if (abort) tx.abort();
                    else {
                        const finish = tx.oncomplete;
                        tx.oncomplete = () => {
                            window.finishReadingCollection = finish;
                            document.body.dataset.readHeld = "yes";
                        };
                    }
                }
                return request;
            };
        }""",
        abort,
    )


def stored_collections(page):
    return page.evaluate(
        """() => new Promise((resolve, reject) => {
            const opening = indexedDB.open('vr-field-new-collections');
            opening.onerror = () => reject(opening.error);
            opening.onsuccess = () => {
                const db = opening.result;
                const request = db.transaction('collections').objectStore('collections').getAll();
                request.onsuccess = () => { db.close(); resolve(request.result); };
                request.onerror = () => reject(request.error);
            };
        })"""
    )


def watch_requests(context):
    seen = []

    def record(request):
        seen.append((request.method, request.url, request.post_data or ""))

    context.on("request", record)
    return seen


@pytest.mark.only_browser("chromium")
def test_new_collection_warns_before_leaving_until_latest_changes_are_saved(page, demo):
    row = prepare_project(page, demo)
    row.get_by_role("link", name=PROJECT, exact=True).click()
    form = page.locator("[data-field-new-collection]")
    cancel = form.get_by_role("link", name="Cancel", exact=True)
    status = form.locator("[data-field-new-collection-status]")
    prompts = []

    def stay(dialog):
        prompts.append(dialog.type)
        dialog.dismiss()

    page.on("dialog", stay)
    location = field(form, "Collection location")
    location.fill(LOCATION)
    save(form)
    expect(status).to_contain_text("Review the highlighted fields")
    cancel.click()
    assert prompts == ["beforeunload"]
    expect(location).to_have_value(LOCATION)

    fill_grab(form, water_test())
    save(form)
    expect(status).to_contain_text(NOT_RECEIVED)
    location.fill("Synthetic creek east bank")
    expect(status).to_contain_text("Unsaved changes")
    cancel.click()
    assert prompts == ["beforeunload", "beforeunload"]
    expect(location).to_have_value("Synthetic creek east bank")

    save(form)
    expect(status).to_contain_text(NOT_RECEIVED)
    # Searching without selecting a test does not change the saved observations.
    search = form.get_by_role("combobox", name="Intended tests")
    search.fill("unused search")
    search.press("Escape")
    expect(status).to_contain_text(NOT_RECEIVED)
    cancel.click()
    expect(page.get_by_role("heading", name="New collections", level=1)).to_be_visible()
    assert prompts == ["beforeunload", "beforeunload"]
    [record] = stored_collections(page)
    assert record["fields"]["collection_location"] == "Synthetic creek east bank"


@pytest.mark.only_browser("chromium")
@pytest.mark.parametrize(
    ("offline", "start", "error"),
    [
        (False, "incomplete", "Enter a date and time as"),
        (True, "2024-11-03T01:15", "Choose an occurrence for the time shown."),
    ],
    ids=["invalid-date", "repeated-hour-offline"],
)
def test_grab_ignores_hidden_composite_start(page, demo, offline, start, error):
    row = prepare_project(page, demo)
    if offline:
        page = launch_field_offline(page)
        start_button(page).click()
    else:
        row.get_by_role("link", name=PROJECT, exact=True).click()
    form = page.locator("[data-field-new-collection]")
    fill_grab(form, water_test())
    kind = field(form, "Collection type")
    status = form.locator("[data-field-new-collection-status]")
    pick(kind, "composite")
    field(form, "Collection started at").fill(start)
    pick(kind, "grab")
    save(form)
    expect(status).to_contain_text(NOT_RECEIVED)
    [record] = stored_collections(page)
    assert record["fields"]["collection_type"] == "grab"
    assert record["fields"]["collected_at"] == "2025-01-15T08:45"
    assert "collection_started_at" not in record["fields"]
    assert "collection_started_at_occurrence" not in record["fields"]

    pick(kind, "composite")
    save(form)
    expect(status).to_contain_text("Review the highlighted fields")
    expect(form.get_by_text(error)).to_be_visible()
    assert stored_collections(page) == [record]


@pytest.mark.only_browser("chromium")
@pytest.mark.parametrize("offline", [False, True], ids=["connected", "offline"])
def test_changed_bottle_count_requires_a_container_type(page, demo, offline):
    row = prepare_project(page, demo)
    if offline:
        page = launch_field_offline(page)
        start_button(page).click()
    else:
        row.get_by_role("link", name=PROJECT, exact=True).click()
    form = page.locator("[data-field-new-collection]")
    fill_grab(form, water_test())
    status = form.locator("[data-field-new-collection-status]")
    save(form)
    expect(status).to_contain_text(NOT_RECEIVED)
    [original] = stored_collections(page)

    second = form.locator("[data-formset-row]").nth(1)
    field(second, "Quantity").fill("3")
    save(form)
    expect(second.get_by_text("This field is required.")).to_be_visible()
    expect(status).to_contain_text("Review the highlighted fields")
    expect(field(second, "Quantity")).to_have_value("3")
    assert stored_collections(page) == [original]

    pick(field(second, "Container type"), label="1 L plastic (HDPE)")
    save(form)
    expect(status).to_contain_text(NOT_RECEIVED)
    [corrected] = stored_collections(page)
    assert [bottle["quantity"] for bottle in corrected["fields"]["containers"]] == [2, 3]


@pytest.mark.only_browser("chromium")
def test_saving_new_collection_closes_earlier_discard_prompt(page, demo):
    prepare_project(page, demo)
    launch = launch_field_offline(page)
    start_button(launch).click()
    form = launch.locator("[data-field-offline-form]")
    fill_grab(form, water_test())
    save(form)
    discard = form.get_by_role("button", name="Discard saved collection")
    confirm = form.get_by_role("button", name="Discard", exact=True)
    discard.click()
    expect(confirm).to_be_visible()

    field(form, "Collection location").fill("Corrected creek location")
    save(form)
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(NOT_RECEIVED)
    [saved] = stored_collections(launch)
    assert saved["fields"]["collection_location"] == "Corrected creek location"
    expect(confirm).to_be_hidden()
    discard.click()
    confirm.click()
    expect(discard).to_be_hidden()
    assert not stored_collections(launch)


@pytest.mark.only_browser("chromium")
@pytest.mark.parametrize("viewport", [None, NARROW], ids=["desktop", "narrow"])
def test_start_save_reopen_and_recover_an_unplanned_collection_offline(
    page: Page, demo: Lab, viewport
):
    if viewport:
        page.set_viewport_size(viewport)
    test = water_test()
    project = Project.objects.get(name=PROJECT)
    assert not Submission.objects.filter(project=project, status=Submission.Status.DRAFT).exists()
    prepare_project(page, demo)
    events = AuditEvent.objects.count()
    requests = watch_requests(page.context)

    launch = launch_field_offline(page)
    if viewport:
        launch.set_viewport_size(viewport)
    start = start_button(launch)
    expect(start).to_be_visible()
    expect(start).to_have_accessible_description(re.compile(r"^Choices prepared "))
    start.click()
    form = launch.locator("[data-field-offline-form]")
    expect(form.get_by_role("heading", name="Start new collection")).to_be_visible()
    expect(form.get_by_role("region", name="Project")).to_contain_text("Choices prepared")
    expect(launch.locator("[data-field-offline-status]")).to_contain_text(
        "The laboratory has not received them."
    )

    # The time order and the required entries are checked on the device.
    save(form)
    expect(
        form.get_by_text("Review the highlighted fields to save this collection.")
    ).to_be_visible()
    fill_grab(form, test)
    save(form)
    status = form.locator("[data-field-new-collection-status]")
    expect(status).to_contain_text(NOT_RECEIVED)
    expect(form.get_by_role("button", name="Discard saved collection", exact=True)).to_be_visible()

    [record] = stored_collections(launch)
    assert record["fields"]["client_sample_id"] == SAMPLE_ID
    assert record["fields"]["time_zone"] == "America/Chicago"
    assert record["fields"]["collected_at"] == "2025-01-15T08:45"
    assert record["fields"]["tests"] == [str(test.pk)]
    assert record["fields"]["containers"] == [
        {"description": "1 L plastic (HDPE)", "preservation": "HNO3 (nitric acid)", "quantity": 2}
    ]
    assert record["labels"]["tests"] == [option_data(test)["text"]]
    assert record["project"]["name"] == PROJECT and record["projectId"] == str(project.pk)
    assert "csrfmiddlewaretoken" not in str(record)

    # Close the app and open it again without a connection.
    launch = launch_field_offline(launch)
    saved = saved_button(launch)
    expect(saved).to_have_accessible_description(SAVED_NOTE)
    # A failed read must not leave an editable blank form in place of the saved collection.
    intercept_saved_read(launch, abort=True)
    saved.click()
    form = launch.locator("[data-field-offline-form]")
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(
        "Browser storage is unavailable"
    )
    expect(form.locator("form")).to_be_hidden()
    assert stored_collections(launch) == [record]
    launch.get_by_role("button", name="Back to prepared work").click()
    saved.click()
    expect(form.get_by_role("heading", name="Saved new collection")).to_be_visible()
    expect(field(form, "Your sample ID")).to_have_value(SAMPLE_ID)
    expect(native_select(field(form, "Matrix"))).to_have_value("water")
    expect(native_select(field(form, "Sample source"))).to_have_value("surface_water")
    expect(native_select(field(form, "Collection type"))).to_have_value("grab")
    expect(native_select(field(form, "Collection time zone"))).to_have_value("America/Chicago")
    expect(field(form, "Collected at")).to_have_value("2025-01-15 08:45")
    expect(field(form, "Collection location")).to_have_value(LOCATION)
    expect(form.locator("select[data-requested-tests]")).to_have_values([str(test.pk)])
    first = form.locator("[data-formset-row]").first
    expect_chosen(field(first, "Container type"), "1 L plastic (HDPE)")
    expect_chosen(field(first, "Preservative"), "HNO3 (nitric acid)")
    expect(field(first, "Quantity")).to_have_value("2")
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(NOT_RECEIVED)

    # Searching the catalog leaves the saved copy unchanged.
    search = form.get_by_role("combobox", name="Intended tests")
    search.fill("unused search")
    search.press("Escape")
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(NOT_RECEIVED)
    back = launch.get_by_role("button", name="Back to prepared work")
    back.click()
    expect(saved).to_be_focused()
    saved.click()
    expect(field(form, "Collection location")).to_have_value(LOCATION)

    # Removing a selection is an edit, even when made with the same search box.
    search.press("Backspace")
    expect(form.locator("select[data-requested-tests]")).to_have_values([])
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text("Unsaved changes")
    launch.once("dialog", lambda dialog: dialog.dismiss())
    back.click()
    expect(search).to_be_visible()
    launch.once("dialog", lambda dialog: dialog.accept())
    back.click()
    saved.click()
    expect(form.locator("select[data-requested-tests]")).to_have_values([str(test.pk)])

    # A composite keeps both times, and an end before the start is flagged.
    pick(field(form, "Collection type"), "composite")
    field(form, "Collection started at").fill("2025-01-15T09:30")
    launch.once("dialog", lambda dialog: dialog.dismiss())
    back.click()
    expect(field(form, "Collection started at")).to_have_value("2025-01-15 09:30")
    save(form)
    expect(form.get_by_text("Start must not be after the end time.")).to_be_visible()
    assert stored_collections(launch)[0]["fields"]["collection_type"] == "grab"
    field(form, "Collection started at").fill("2025-01-15T06:45")
    save(form)
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(NOT_RECEIVED)
    launch = launch_field_offline(launch)
    saved_button(launch).click()
    form = launch.locator("[data-field-offline-form]")
    expect(native_select(field(form, "Collection type"))).to_have_value("composite")
    expect(field(form, "Collection started at")).to_have_value("2025-01-15 06:45")
    expect(field(form, "Collected at")).to_have_value("2025-01-15 08:45")
    [record] = stored_collections(launch)
    assert record["fields"]["collection_started_at"] == "2025-01-15T06:45"

    # Nothing the sampler entered left the device, and the laboratory recorded nothing.
    assert not [request for request in requests if request[0] != "GET"]
    assert not [request for request in requests if SAMPLE_ID in request[1] + request[2]]
    assert AuditEvent.objects.count() == events
    assert not SubmissionSample.objects.filter(client_sample_id=SAMPLE_ID).exists()

    # Back online, the same registration can review the saved entry on Field device.
    device = open_field_connected(launch)
    if viewport:
        device.set_viewport_size(viewport)
    panel = device.get_by_role("region", name="Saved new collections")
    expect(panel).to_contain_text(f"{SAMPLE_ID} · {PROJECT} — {SAVED_NOTE}")
    panel.get_by_text("View saved details").click()
    expect(panel).to_contain_text(option_data(test)["text"])
    expect(panel).to_contain_text("2 × 1 L plastic (HDPE) · HNO3 (nitric acid)")
    expect(panel).to_contain_text("2025-01-15 06:45")
    assert not [request for request in requests if SAMPLE_ID in request[1] + request[2]]


@pytest.mark.only_browser("chromium")
def test_another_client_on_the_same_browser_cannot_see_prepared_projects_or_saves(
    page: Page, demo: Lab
):
    test = water_test()
    other_client = Client.objects.create(name="Synthetic Second Client")
    other_project = Project.objects.create(client=other_client, name="Second client lagoon")
    other = make_user("e2e_second_client", demo.password, client=other_client)
    prepare_project(page, demo)
    launch = launch_field_offline(page)
    start_button(launch).click()
    form = launch.locator("[data-field-offline-form]")
    fill_grab(form, test)
    save(form)
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(NOT_RECEIVED)

    device = open_field_connected(launch)
    sign_out(device, "^demo_client")
    device.goto(reverse("field:device"))
    sign_in(device, other.username, demo.password, visit=False)
    field(device, "Device name").fill("Second client tablet")
    device.get_by_role("button", name="Register this browser").click()
    expect(device.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    expect(device.get_by_role("region", name="Saved new collections")).to_contain_text(
        "No new collections are saved on this browser."
    )
    expect(device.get_by_text(SAMPLE_ID)).to_have_count(0)
    device.get_by_role("link", name="New collections", exact=True).click()
    expect(device.get_by_role("link", name=other_project.name, exact=True)).to_be_visible()
    expect(device.get_by_role("link", name=PROJECT, exact=True)).to_have_count(0)
    wait_for_field_launch(device)

    launch = launch_field_offline(device)
    expect(launch.locator("[data-field-offline-status]")).to_contain_text(
        "No field work is prepared on this device."
    )
    expect(start_button(launch)).to_have_count(0)
    expect(saved_button(launch)).to_have_count(0)
    # The first client's save stays on the device for that client's own recovery.
    assert [row["fields"]["client_sample_id"] for row in stored_collections(launch)] == [SAMPLE_ID]


@pytest.mark.only_browser("chromium")
def test_expired_offline_window_stops_new_work_and_keeps_the_saved_entry(
    page: Page, demo: Lab, settings
):
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    test = water_test()
    page.clock.install()
    prepare_project(page, demo)
    launch = launch_field_offline(page)
    start_button(launch).click()
    form = launch.locator("[data-field-offline-form]")
    fill_grab(form, test)
    save(form)
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(NOT_RECEIVED)
    field(form, "Collection location").fill("Unsaved change before expiry")

    # Only the tab with actual edits should keep a copy open for transcription.
    unchanged = launch_field_offline(launch.context.new_page())
    saved_button(unchanged).click()
    reopened = unchanged.locator("[data-field-offline-form]")
    expect(field(reopened, "Collection location")).to_have_value(LOCATION)
    search = reopened.get_by_role("combobox", name="Intended tests")
    search.fill("unused search")
    search.press("Escape")

    launch.clock.fast_forward(timedelta(days=1, minutes=1) // timedelta(milliseconds=1))
    expect(unchanged.locator("[data-field-offline-status]")).to_contain_text(
        "Offline access has expired."
    )
    expect(reopened).to_be_empty()
    unchanged.close()
    expect(launch.locator("[data-field-offline-status]")).to_contain_text(
        "Offline access has expired."
    )
    expect(form).to_contain_text("Copy any unsaved details before closing this form.")
    expect(form.get_by_role("button", name="Save on this device", exact=True)).to_be_hidden()

    expired = launch_field_offline(launch.context.new_page())
    expect(expired.locator("[data-field-offline-status]")).to_contain_text(
        "Offline access has expired."
    )
    expect(start_button(expired)).to_have_count(0)
    expect(saved_button(expired)).to_have_count(0)
    assert [row["fields"]["collection_location"] for row in stored_collections(expired)] == [
        LOCATION
    ]
    expired.close()

    # The saved entry stays recoverable online under the same registration.
    launch.context.set_offline(False)
    device = launch.context.new_page()
    device.goto(reverse("field:device"))
    panel = device.get_by_role("region", name="Saved new collections")
    expect(panel).to_contain_text(f"{SAMPLE_ID} · {PROJECT} — {SAVED_NOTE}")
    panel.get_by_text("View saved details").click()
    expect(panel).to_contain_text(LOCATION)


@pytest.mark.only_browser("chromium")
def test_revoked_registration_clears_saved_new_collections(page: Page, demo: Lab):
    test = water_test()
    prepare_project(page, demo)
    launch = launch_field_offline(page)
    start_button(launch).click()
    form = launch.locator("[data-field-offline-form]")
    fill_grab(form, test)
    save(form)
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(NOT_RECEIVED)
    assert len(stored_collections(launch)) == 1

    device_record = FieldDevice.objects.get(name="Creek crew tablet")
    custodian = make_user("e2e_new_collection_custodian", demo.password, "custodian")
    field_devices.revoke_device(actor=custodian, pk=device_record.pk, reason="Lost tablet")
    device = open_field_connected(launch)
    expect(device.get_by_text("Registration revoked")).to_be_visible()
    device.wait_for_function(
        """async () => new Promise((resolve) => {
            const opening = indexedDB.open('vr-field-new-collections');
            opening.onsuccess = () => {
                const db = opening.result;
                const request = db.transaction('collections').objectStore('collections').count();
                request.onsuccess = () => { db.close(); resolve(request.result === 0); };
            };
        })"""
    )
    assert stored_collections(device) == []
