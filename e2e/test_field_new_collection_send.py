"""Send a new offline field collection after reconnecting (#214): the issue's three journeys."""

import re
import time

import pytest
from conftest import NARROW, Lab
from django.urls import reverse
from helpers import field, pdf_text, pick, save_download, sign_in
from playwright.sync_api import Page, expect
from test_dispatch_photos import photo_file
from test_field_new_collection import (
    LOCATION,
    PROJECT,
    SAMPLE_ID,
    fill_grab,
    intercept_saved_read,
    prepare_project,
    save,
    saved_button,
    start_button,
    stored_collections,
    water_test,
)
from test_prepared_field_samples import launch_field_offline, open_field_connected

from catalog.models import TestDefinition
from commercial import field_devices
from commercial.field_new_collections import NEW_COLLECTION_CONFLICT
from commercial.models import FieldCollectionDelivery, FieldDevice, Submission, SubmissionSnapshot
from core.models import AuditEvent
from receipt.models import Project
from receipt.widgets import test_option_data as option_data

pytestmark = pytest.mark.django_db(transaction=True)

SEND_URL = reverse("field:send-new-collection")
NOT_RECEIVED = "The laboratory has not received this collection."
UNCONFIRMED = "The laboratory did not confirm this collection."
LAB_TIME = re.compile(r"^Choices prepared \d{4}-\d{2}-\d{2} \d{2}:\d{2} [A-Z]")


def save_offline(page, demo, test, sample=SAMPLE_ID, prepared=False, image=None):
    """Prepare the project (once), save one grab without a connection and reconnect."""
    if not prepared:
        prepare_project(page, demo)
    launch = launch_field_offline(page)
    # The preparation time reads in the laboratory's zone, as on the server form.
    expect(start_button(launch)).to_have_accessible_description(LAB_TIME)
    start_button(launch).click()
    form = launch.locator("[data-field-offline-form]")
    fill_grab(form, test, sample)
    if image:
        pick(field(form, "Photo shows"), "label")
        field(form, "Photo file").set_input_files(image)
    save(form)
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(NOT_RECEIVED)
    return launch


def saved_panel(page):
    panel = page.get_by_role("region", name="Saved new collections")
    expect(
        panel.get_by_role("button", name=re.compile("^Send to the laboratory"))
    ).not_to_have_count(0)
    return panel


def send_button(panel, sample=SAMPLE_ID):
    return panel.get_by_role(
        "button", name=f"Send to the laboratory: {sample} · {PROJECT}", exact=True
    )


def records():
    return (
        Submission.objects.count(),
        SubmissionSnapshot.objects.count(),
        FieldCollectionDelivery.objects.count(),
    )


@pytest.mark.only_browser("chromium")
@pytest.mark.parametrize("viewport", [None, NARROW], ids=["desktop", "narrow"])
def test_send_a_saved_collection_and_compare_it_with_the_submitted_version(
    page: Page, demo: Lab, viewport, tmp_path, new_context
):
    if viewport:
        page.set_viewport_size(viewport)
    test = water_test()
    project = Project.objects.get(name=PROJECT)
    before = records()
    launch = save_offline(page, demo, test)
    [record] = stored_collections(launch)

    device = open_field_connected(launch)
    errors = []
    device.on("pageerror", lambda error: errors.append(str(error)))
    if viewport:
        device.set_viewport_size(viewport)
    panel = saved_panel(device)
    expect(panel).to_contain_text(f"{SAMPLE_ID} · {PROJECT} — Saved on this device")
    panel.get_by_text("View saved details").click()
    # Preparation and save times read in the laboratory's zone, as on the server form.
    expect(panel).to_contain_text(
        re.compile(r"Choices prepared\s*\d{4}-\d{2}-\d{2} \d{2}:\d{2} [A-Z]")
    )
    with device.expect_request(lambda request: request.url.endswith(SEND_URL)) as sent:
        send_button(panel).click()
    body = sent.value.post_data
    assert f"delivery_id={record['delivery_id']}" in body and f"project={project.pk}" in body
    status = panel.locator("[data-field-new-recovery-status]")
    expect(status).to_contain_text(
        re.compile(rf"{SAMPLE_ID} · {PROJECT} was sent to the laboratory as SUB-\d+\.")
    )
    expect(status).to_contain_text("No new collections are saved on this browser.")
    # The confirmation is said once; the sent list keeps the entry and a link to its record.
    sent_list = panel.locator("[data-field-new-sent-list]")
    expect(sent_list).to_contain_text(f"{SAMPLE_ID} · {PROJECT} · Open SUB-")
    assert panel.inner_text().count("was sent to the laboratory as") == 1
    assert stored_collections(device) == []

    submission = Submission.objects.get(samples__client_sample_id=SAMPLE_ID)
    assert records() == (before[0] + 1, before[1] + 1, before[2] + 1)
    assert submission.status == Submission.Status.SUBMITTED and submission.project == project
    [snapshot] = submission.snapshots.all()
    device_record = FieldDevice.objects.get(name="Creek crew tablet")
    assert snapshot.data["field_submission"]["field_device_id"] == device_record.pk
    assert snapshot.data["field_submission"]["delivery_id"] == record["delivery_id"]
    [sample] = snapshot.data["samples"]
    fields = record["fields"]
    assert sample["client_sample_id"] == fields["client_sample_id"]
    assert (sample["matrix"], sample["source_type"]) == (fields["matrix"], fields["source_type"])
    assert (sample["sample_type"], sample["collection_type"]) == ("sample", "grab")
    assert sample["collection_time_zone"] == "America/Chicago"
    assert sample["collected_at"]["iso"] == "2025-01-15T08:45:00-06:00"
    assert sample["collector_name"] == fields["collector_name"]
    assert sample["collection_location"] == LOCATION
    assert [item["id"] for item in sample["tests"]] == [test.pk]
    assert [(c["description"], c["preservation"], c["quantity"]) for c in sample["containers"]] == [
        ("1 L plastic (HDPE)", "HNO3 (nitric acid)", 2)
    ]

    # The sampler opens the submitted record and its paper custody sheet.
    panel.get_by_role("link", name=f"Open {submission.number}", exact=True).click()
    expect(device.get_by_role("heading", name=submission.number, level=1)).to_be_visible()
    expect(device.get_by_text(SAMPLE_ID).first).to_be_visible()
    # The client page shows the frozen site time and zone, not the laboratory's clock.
    expect(device.get_by_role("row", name=re.compile(SAMPLE_ID))).to_contain_text(
        "2025-01-15 08:45 UTC-06:00"
    )
    paper = device.get_by_role("link", name=re.compile("^Download paper custody sheet"))
    pdf = tmp_path / "new-collection-custody-sheet.pdf"
    assert save_download(device, paper.click, pdf).startswith(b"%PDF-")
    paper_text = " ".join(pdf_text(pdf).split())
    for text in [
        submission.number,
        PROJECT,
        SAMPLE_ID,
        "America/Chicago",
        "2025-01-15 08:45",
        "Example field sampler",
        LOCATION,
        test.analyte.name,
        "1 L plastic (HDPE)",
    ]:
        assert text in paper_text, text
    # The sampler labelled the bottles by hand: no planned code or revision check is printed.
    assert "PLN-" not in paper_text and "different draft revision" not in paper_text
    assert not errors

    # Intake sees the sampler and browser, accepts it and receives it with the declaration.
    staff = new_context()
    try:
        intake = staff.new_page()
        sign_in(intake, "demo_custodian", demo.password)
        intake.goto(reverse("commercial:submission-detail", args=[submission.pk]))
        history = intake.get_by_role("region", name="History")
        expect(history).to_contain_text("Version 1 submitted from field device Creek crew tablet")
        expect(history).to_contain_text("Collection time zone · America/Chicago")
        intake.get_by_role("button", name="Accept into intake").click()
        intake.get_by_role("link", name=re.compile(f"^Receive {SAMPLE_ID}")).click()
        expect(field(intake, "Client sample ID")).to_have_value(SAMPLE_ID)
        expect(field(intake, "Collector name")).to_have_value("Example field sampler")
        expect(field(intake, "Collection location")).to_have_value(LOCATION)
        expect(intake.locator("[data-receipt-new-collection]")).to_contain_text(
            "leave the code blank for a hand-labelled bottle"
        )
    finally:
        staff.close()
    submission.refresh_from_db()
    assert submission.status == Submission.Status.ACCEPTED
    assert submission.samples.get().sample_id is None


@pytest.mark.only_browser("chromium")
def test_lost_confirmation_and_changed_content_under_the_same_identity(
    page: Page, demo: Lab, new_context
):
    test = water_test()
    launch = save_offline(page, demo, test)
    device = open_field_connected(launch)
    panel = saved_panel(device)
    before = records()

    # The laboratory records the send, but its reply never reaches the device.
    def lose_reply(route):
        route.fetch()
        route.abort("connectionreset")

    device.route("**" + SEND_URL, lose_reply)
    send_button(panel).click()
    status = panel.locator("[data-field-new-recovery-status]")
    expect(status).to_contain_text(UNCONFIRMED, timeout=20_000)
    device.unroute("**" + SEND_URL)
    assert records() == tuple(count + 1 for count in before)
    [kept] = stored_collections(device)
    number = Submission.objects.get(samples__client_sample_id=SAMPLE_ID).number

    send_button(panel).click()
    expect(status).to_contain_text(f"was sent to the laboratory as {number}.")
    assert records() == tuple(count + 1 for count in before)
    assert stored_collections(device) == []
    submission = Submission.objects.get(number=number)
    assert submission.snapshots.count() == 1
    assert FieldCollectionDelivery.objects.filter(delivery_id=kept["delivery_id"]).count() == 1

    # A second entry is sent, its reply is lost, then it is changed offline and sent again.
    second = "SYN-UNPLANNED-214-B"
    launch = save_offline(device, demo, test, sample=second, prepared=True)
    device = open_field_connected(launch)
    panel = saved_panel(device)
    device.route("**" + SEND_URL, lose_reply)
    send_button(panel, second).click()
    status = panel.locator("[data-field-new-recovery-status]")
    expect(status).to_contain_text(UNCONFIRMED, timeout=20_000)
    device.unroute("**" + SEND_URL)
    original = Submission.objects.get(samples__client_sample_id=second)
    original_data = original.snapshots.get().data

    launch = launch_field_offline(device)
    # Hold completion of this saved copy's read. An early edit must not be replaced by restore.
    intercept_saved_read(launch, abort=False)
    saved_button(launch, second).click()
    form = launch.locator("[data-field-offline-form]")
    save_status = form.locator("[data-field-new-collection-status]")
    expect(launch.locator("body")).to_have_attribute("data-read-held", "yes")
    expect(form.locator("form")).to_be_hidden()
    expect(save_status).to_contain_text("Opening saved collection")
    launch.evaluate("window.finishReadingCollection()")
    expect(field(form, "Collector")).to_have_value("Example field sampler")
    field(form, "Collector").fill("Changed after the lost reply")
    expect(save_status).to_contain_text("Unsaved changes")
    save(form)
    expect(save_status).to_contain_text("Saved on this device")
    [updated] = stored_collections(launch)
    assert updated["fields"]["collector_name"] == "Changed after the lost reply"
    device = open_field_connected(launch)
    panel = saved_panel(device)
    send_button(panel, second).click()
    status = panel.locator("[data-field-new-recovery-status]")
    expect(status).to_contain_text(
        f"{second} · {PROJECT}: The laboratory already has a different collection"
    )
    refusal = panel.locator(f"[data-field-new-recovery='{kept['delivery_id']}']")
    entry = panel.locator("[data-field-new-recovery]").filter(has_text=second)
    expect(entry.get_by_role("status").filter(has_text="Not sent")).to_contain_text(original.number)
    expect(entry.get_by_role("link", name=f"Open {original.number}", exact=True)).to_be_visible()
    expect(refusal).to_have_count(0)
    assert [row["fields"]["collector_name"] for row in stored_collections(device)] == [
        "Changed after the lost reply"
    ]
    original.refresh_from_db()
    assert original.snapshots.get().data == original_data
    assert original.samples.get().collector_name == "Example field sampler"
    assert Submission.objects.filter(samples__client_sample_id=second).count() == 1
    conflict = AuditEvent.objects.get(action=NEW_COLLECTION_CONFLICT)
    assert conflict.after["collector_name"] == "Changed after the lost reply"

    # Intake sees the original beside the refused attempt.
    staff = new_context()
    try:
        intake = staff.new_page()
        sign_in(intake, "demo_custodian", demo.password)
        intake.goto(reverse("commercial:submission-detail", args=[original.pk]))
        history = intake.get_by_role("region", name="History")
        expect(history).to_contain_text("Field collection retry refused")
        comparison = history.get_by_role("table", name="Field collection delivery comparison")
        row = comparison.get_by_role("row").filter(has_text="Collector")
        expect(row).to_contain_text("Example field sampler")
        expect(row).to_contain_text("Changed after the lost reply")
    finally:
        staff.close()


@pytest.mark.only_browser("chromium")
def test_retired_test_inactive_project_and_revoked_browser_block_the_send(page: Page, demo: Lab):
    test = water_test()
    project = Project.objects.get(name=PROJECT)
    image = photo_file("bottle.png", "PNG", "green")
    launch = save_offline(page, demo, test, image=image)
    # The laboratory retires the test while the sampler is still out of coverage.
    TestDefinition.objects.filter(pk=test.pk).update(is_active=False)
    before = records()
    events = AuditEvent.objects.count()

    device = open_field_connected(launch)
    panel = saved_panel(device)
    send_button(panel).click()
    status = panel.locator("[data-field-new-recovery-status]")
    expect(status).to_contain_text(f"{SAMPLE_ID} · {PROJECT} was not sent.")
    entry = panel.locator("[data-field-new-recovery]").filter(has_text=SAMPLE_ID)
    notice = entry.get_by_role("status").filter(has_text="Not sent")
    expect(notice).to_contain_text(
        "Intended tests: A chosen test is no longer offered by the laboratory."
    )
    entry.get_by_text("View saved details").click()
    expect(entry).to_contain_text(option_data(test)["text"])
    expect(entry).to_contain_text(LOCATION)
    expect(entry).to_contain_text("Bottle label · Saved on this device")
    device.reload()
    panel = saved_panel(device)
    expect(panel).to_contain_text("A chosen test is no longer offered by the laboratory.")
    assert stored_collections(device)[0]["photo"]["kind"] == "label"
    assert records() == before and AuditEvent.objects.count() == events

    # The project is deactivated instead: the reason changes, nothing is recorded.
    TestDefinition.objects.filter(pk=test.pk).update(is_active=True)
    project.is_active = False
    project.save()
    device.reload()
    panel = saved_panel(device)
    send_button(panel).click()
    entry = panel.locator("[data-field-new-recovery]").filter(has_text=SAMPLE_ID)
    expect(entry.get_by_role("status").filter(has_text="Not sent")).to_contain_text(
        "Project: This project is inactive; contact the laboratory."
    )
    assert records() == before and AuditEvent.objects.count() == events
    assert [row["fields"]["client_sample_id"] for row in stored_collections(device)] == [SAMPLE_ID]

    # A revoked browser cannot send: the refusal clears the device copy as revocation does.
    project.is_active = True
    project.save()
    device.reload()
    panel = saved_panel(device)
    device_record = FieldDevice.objects.get(name="Creek crew tablet")
    field_devices.revoke_device(
        actor=device_record.owner.__class__.objects.get(username="demo_custodian"),
        pk=device_record.pk,
        reason="Lost tablet",
    )
    send_button(panel).click()
    expect(panel.locator("[data-field-new-recovery-status]")).to_contain_text(
        "This browser registration was revoked. Contact the laboratory."
    )
    assert records() == before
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


@pytest.mark.only_browser("chromium")
def test_saved_new_collections_check_on_their_own_when_the_shared_check_fails(
    page: Page, demo: Lab
):
    launch = save_offline(page, demo, water_test())
    context = launch.context
    blocked = {"until": None}

    def first_checks_fail(route):
        # Every registration check in the first seconds fails, including the planned panel's.
        if blocked["until"] is None:
            blocked["until"] = time.monotonic() + 3
        if time.monotonic() < blocked["until"]:
            route.abort("connectionreset")
        else:
            route.continue_()

    context.route("**" + reverse("field:collection-status"), first_checks_fail)
    device = open_field_connected(launch)
    panel = device.get_by_role("region", name="Saved new collections")
    expect(panel.get_by_role("button", name=re.compile("^Send to the laboratory"))).to_be_visible(
        timeout=20_000
    )
    expect(panel).to_contain_text(f"{SAMPLE_ID} · {PROJECT} — Saved on this device")


@pytest.mark.only_browser("chromium")
def test_a_browser_without_random_identifiers_refuses_to_save(page: Page, demo: Lab):
    prepare_project(page, demo)
    page.add_init_script("delete Crypto.prototype.randomUUID;")
    page.goto(reverse("field:new-collection", args=[Project.objects.get(name=PROJECT).pk]))
    form = page.locator("[data-field-new-collection]")
    fill_grab(form, water_test())
    save(form)
    expect(form.locator("[data-field-new-collection-status]")).to_contain_text(
        "This browser cannot make a delivery identifier for a new collection."
    )
    assert stored_collections(page) == []
