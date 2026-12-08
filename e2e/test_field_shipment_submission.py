import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from helpers import field, make_user, pdf_text, pick, save_download, sign_in, sign_out
from playwright.sync_api import Page, expect
from test_documentation import open_help
from test_field_collection import (
    open_planned_samples,
    save_collection_on_device,
    wait_for_local_collection_count,
)
from test_prepared_field_samples import (
    disconnect,
    launch_field_offline,
    offline_sample,
    open_field_connected,
    prepare_samples,
    save_reopened_observation,
    wait_for_field_launch,
)

from accounts.models import User
from commercial import field_devices, submissions
from commercial.labels import planned_labels
from commercial.models import FieldCollectionDelivery, FieldDevice, Submission
from commercial.pricing import test_label as requested_test_label
from receipt.models import Client

pytestmark = pytest.mark.django_db(transaction=True)

PREPARE_SHIPMENT = "Prepare shipment for offline use"
DECLARATION_TITLE = "Prepared shipment declaration"
DECLARATION_READY = "Shipment declaration ready offline."


def shipment_entry(page, shipment, revision=None):
    name = f"Review {shipment.number}"
    if revision is not None:
        name += f" · Draft revision {revision}"
    return page.get_by_role("button", name=re.compile(f"^{re.escape(name)}"))


def declaration_summary(page):
    return page.locator("summary").filter(has_text=DECLARATION_TITLE)


@pytest.mark.only_browser("chromium")
def test_reopen_the_complete_prepared_declaration_without_network_or_sending(page: Page, demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    planned = shipment.samples.get(client_sample_id="TC-OF001-PLAN")
    tests = list(planned.tests.all())
    containers = list(planned.containers.values("description", "preservation", "quantity"))
    collected = submissions.save_sample(
        actor=shipment.created_by,
        submission_id=shipment.pk,
        expected_revision=shipment.revision,
        client_sample_id="TC-OF002-COLLECTED",
        matrix=planned.matrix,
        collection_type="composite",
        collection_started_at=datetime(2025, 1, 6, 13, 15, tzinfo=UTC),
        collected_at=datetime(2025, 1, 6, 17, 15, tzinfo=UTC),
        collector_name="Synthetic Portal Sampler",
        collection_location="Synthetic portal outfall",
        field_notes="Synthetic notes from the saved collection",
        tests=tests,
        containers=containers,
    )
    shipment.refresh_from_db()
    incomplete = submissions.save_sample(
        actor=shipment.created_by,
        submission_id=shipment.pk,
        expected_revision=shipment.revision,
        client_sample_id="TC-OF003-NO-TESTS",
        matrix=planned.matrix,
        collection_type="grab",
        collection_location="Synthetic planned outfall without tests",
        tests=tests,
        containers=containers,
    )
    incomplete.tests.clear()  # A draft saved before tests became required.
    shipment.refresh_from_db()
    revision = shipment.revision
    bottle = next(
        label for label in planned_labels(shipment) if label.sample_id == planned.client_sample_id
    )
    sample_ids = list(
        shipment.samples.order_by("position", "pk").values_list("client_sample_id", flat=True)
    )
    open_planned_samples(page, demo)
    page.goto(reverse("client_commercial:submission-detail", args=[shipment.pk]))
    page.get_by_role("link", name=PREPARE_SHIPMENT, exact=True).click()
    prepare_url = page.url
    summary = declaration_summary(page)
    declaration = summary.locator("..")
    expect(summary).to_be_visible()
    expect(declaration.get_by_role("heading", name=collected.client_sample_id)).to_be_hidden()
    outstanding = page.get_by_role("table", name="Uncollected samples")
    expect(outstanding.get_by_text(collected.client_sample_id, exact=True)).to_have_count(0)
    expect(outstanding.get_by_text("No tests requested", exact=True)).to_be_visible()

    open_help(page)
    help_drawer = page.locator("#vr-documentation")
    expect(help_drawer).to_contain_text(DECLARATION_TITLE)
    help_drawer.get_by_role("button", name="Close documentation", exact=True).click()
    page.get_by_role("button", name=PREPARE_SHIPMENT, exact=True).click()
    expect(page.get_by_role("status").filter(has_text=DECLARATION_READY)).to_be_visible()
    expect(outstanding.get_by_text("Ready offline", exact=True)).to_be_visible()
    wait_for_field_launch(page)

    page.context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    requests = []
    page.on("request", lambda request: requests.append((request.method, request.url)))
    collect_link = outstanding.get_by_role("link", name=planned.client_sample_id, exact=True)
    collect_link.click()
    dialog = page.get_by_role("dialog", name="Record collection")
    unsent_location = "Synthetic outfall saved on this device only"
    field(dialog, "Collection location").fill(unsent_location)
    save_collection_on_device(dialog)
    dialog.get_by_role("button", name="Close form", exact=True).click()
    expect(collect_link).to_be_focused()

    summary.press("Enter")
    expect(summary).to_be_focused()
    revision_fact = declaration.get_by_text("Draft revision", exact=True)
    expect(revision_fact.locator("xpath=following-sibling::dd")).to_have_text(str(revision))
    loaded = declaration.get_by_text("Loaded", exact=True).locator(
        "xpath=following-sibling::dd/time"
    )
    expect(loaded).to_have_attribute("datetime", re.compile(r"^\d{4}-\d\d-\d\dT"))
    loaded_at = loaded.get_attribute("datetime")
    expect(page.get_by_role("link", name="Review shipment", exact=True)).to_be_disabled()
    expect(page).to_have_url(prepare_url)
    assert requests == []

    context = page.context
    launch = launch_field_offline(page)
    assert context.pages == [launch]
    launch.set_viewport_size({"width": 320, "height": 844})
    expect(offline_sample(launch, planned)).to_be_visible()
    expect(offline_sample(launch, collected)).to_have_count(0)
    expect(offline_sample(launch, incomplete)).to_have_count(0)
    reopened = shipment_entry(launch, shipment, revision)
    expect(reopened).to_be_visible()
    assert launch.evaluate("document.documentElement.scrollWidth") <= 320

    def track_application_request(request):
        if not urlsplit(request.url).path.startswith("/static/"):
            requests.append((request.method, request.url))

    launch.on("request", track_application_request)
    reopened.press("Enter")
    declaration = declaration_summary(launch).locator("..")
    loaded = declaration.get_by_text("Loaded", exact=True).locator(
        "xpath=following-sibling::dd/time"
    )
    expect(loaded).to_have_attribute("datetime", loaded_at)
    expect(loaded).to_be_visible()
    draft_revision = declaration.get_by_text("Draft revision", exact=True)
    expect(draft_revision.locator("xpath=following-sibling::dd")).to_have_text(str(revision))
    expect(declaration).to_contain_text(re.compile(r"unsent", re.I))
    for value in (
        shipment.coc_reference,
        shipment.carrier,
        shipment.special_instructions,
        collected.collection_location,
        collected.collector_name,
        collected.field_notes,
    ):
        expect(declaration.get_by_text(value, exact=True)).to_be_visible()
    expect(declaration.get_by_role("heading", level=4)).to_have_text(sample_ids)
    collected_facts = declaration.get_by_role("heading", name=collected.client_sample_id).locator(
        ".."
    )
    for label, date_time in (
        ("Collection started", "2025-01-06T08:15:00-05:00"),
        ("Collected", "2025-01-06T12:15:00-05:00"),
    ):
        fact = collected_facts.get_by_text(label, exact=True).locator(
            "xpath=following-sibling::dd/time"
        )
        expect(fact).to_have_attribute("datetime", date_time)
    expect(declaration.get_by_text("Not collected yet", exact=True)).to_have_count(2)
    expect(declaration.get_by_text("None requested", exact=True)).to_be_visible()
    requested_test = declaration.get_by_text(requested_test_label(tests[0]), exact=True)
    expect(requested_test.first).to_be_visible()
    expect(declaration).to_contain_text(bottle.code)
    expect(declaration).not_to_contain_text(unsent_location)
    expect(declaration.locator("a[href], button, input, select, textarea, form")).to_have_count(0)
    online_review = launch.get_by_role("link", name="Review current shipment online", exact=True)
    expect(online_review).to_be_hidden()
    launch.get_by_role("button", name="Back to prepared work", exact=True).press("Enter")
    expect(reopened).to_be_focused()
    expect(declaration).to_have_count(0)
    reopened.press("Enter")
    assert requests == []
    shipment.refresh_from_db()
    assert shipment.revision == revision
    assert shipment.status == Submission.Status.DRAFT
    assert not shipment.snapshots.exists()
    assert not FieldCollectionDelivery.objects.exists()

    updated = submissions.update_submission(
        actor=shipment.created_by,
        submission_id=shipment.pk,
        expected_revision=revision,
        project=shipment.project,
        quote=shipment.quote,
        special_instructions="Synthetic instructions saved to the draft after departure.",
    )
    expect(declaration).to_contain_text(shipment.special_instructions)
    expect(declaration).not_to_contain_text(updated.special_instructions)
    context.set_offline(False)
    expect(online_review).to_be_visible()
    status_path = reverse("field:collection-status")
    with launch.expect_response(
        lambda response: (
            response.url.endswith(status_path)
            and str(shipment.pk) in response.request.post_data_json.get("shipments", [])
        )
    ) as checked:
        online_review.press("Enter")
    assert checked.value.ok
    expect(launch.get_by_role("heading", name="Review shipment", level=1)).to_be_visible()
    expect(launch.get_by_text(updated.special_instructions, exact=True)).to_be_visible()
    expect(
        launch.get_by_role("region", name="Samples").get_by_role("heading", level=3)
    ).to_have_text(sample_ids)
    expect(launch.get_by_role("button", name="Submit to laboratory", exact=True)).to_be_disabled()

    launch = launch_field_offline(launch)
    expect(offline_sample(launch, planned)).to_be_visible()
    expect(shipment_entry(launch, shipment)).to_have_count(0)
    wait_for_local_collection_count(launch, 1)


@pytest.mark.only_browser("chromium")
def test_opening_prepare_shipment_does_not_store_the_declaration(page: Page, demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    open_planned_samples(page, demo)
    prepare_path = reverse("field:prepare-shipment", args=[shipment.pk])
    page.goto(prepare_path)
    summary = declaration_summary(page)
    summary.click()
    expect(summary.locator("..").get_by_role("heading", name="TC-OF001-PLAN")).to_be_visible()
    wait_for_field_launch(page)

    # Carry the DOM observation to the next page even when Chromium reloads on Back.
    summary.evaluate(
        """summary => {
          const declaration = summary.closest("details");
          window.addEventListener("pagehide", () => {
            sessionStorage.setItem("e2e-declaration-discarded", String(!declaration.isConnected));
          }, { once: true });
        }"""
    )
    page.get_by_role("link", name="Review shipment", exact=True).click()
    expect(page.get_by_role("heading", name="Review shipment", level=1)).to_be_visible()
    assert page.evaluate("sessionStorage.getItem('e2e-declaration-discarded')") == "true"

    launch = launch_field_offline(page)
    expect(launch.locator("[data-field-offline-status]")).to_contain_text(
        re.compile("No .*prepared")
    )
    expect(shipment_entry(launch, shipment)).to_have_count(0)
    expect(declaration_summary(launch)).to_have_count(0)


def test_a_connected_revision_check_removes_readiness_from_an_older_preparation_tab(
    page: Page, demo: Lab
):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    open_planned_samples(page, demo)
    page.goto(reverse("field:prepare-shipment", args=[shipment.pk]))
    page.get_by_role("button", name=PREPARE_SHIPMENT, exact=True).click()
    ready = page.get_by_role("status").filter(has_text=DECLARATION_READY)
    expect(ready).to_be_visible()
    declaration_summary(page).click()
    updated = submissions.update_submission(
        actor=shipment.created_by,
        submission_id=shipment.pk,
        expected_revision=shipment.revision,
        project=shipment.project,
        special_instructions="Synthetic shipment instructions revised in the office.",
    )

    connected = page.context.new_page()
    status_path = reverse("field:collection-status")
    with connected.expect_response(
        lambda response: (
            response.url.endswith(status_path)
            and str(shipment.pk) in response.request.post_data_json.get("shipments", [])
        )
    ) as checked:
        connected.goto(reverse("field:device"))
    assert checked.value.json()["shipment_revisions"] == {str(shipment.pk): str(updated.revision)}
    preparation_status = page.locator("[data-field-preparation-status]")
    expect(preparation_status).to_contain_text("The shipment changed. Reload this page")
    expect(ready).to_have_count(0)
    expect(declaration_summary(page)).to_have_count(0)
    connected.close()


@pytest.mark.only_browser("chromium")
@pytest.mark.parametrize(
    "access_change", ["sign-out and sign-in", "different client", "revocation"]
)
def test_reopened_declaration_follows_the_current_registration_and_sign_in(
    page: Page, demo: Lab, access_change
):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    open_planned_samples(page, demo)
    page.goto(reverse("field:prepare-shipment", args=[shipment.pk]))
    page.get_by_role("button", name=PREPARE_SHIPMENT, exact=True).click()
    expect(page.get_by_role("status").filter(has_text=DECLARATION_READY)).to_be_visible()
    wait_for_field_launch(page)
    launch = launch_field_offline(page)
    shipment_entry(launch, shipment).click()
    expect(declaration_summary(launch).locator("..")).to_contain_text(shipment.coc_reference)

    launch.context.set_offline(False)
    device = launch.context.new_page()
    if access_change == "revocation":
        registration = FieldDevice.objects.get(owner=shipment.created_by)
        field_devices.revoke_device(
            actor=User.objects.get(username="demo_custodian"),
            pk=registration.pk,
            reason="Synthetic retired field tablet.",
        )
        device.goto(reverse("field:device"))
        expect(device.locator(".vr-page-meta .vr-status")).to_have_text("Revoked")
    else:
        device.goto(reverse("field:device"))
        sign_out(device, "^demo_client")

    launch.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(declaration_summary(launch)).to_have_count(0)
    expect(shipment_entry(launch, shipment)).to_have_count(0)
    launch.close()
    launch = launch_field_offline(device)
    status = launch.locator("[data-field-offline-status]")
    expect(status).to_contain_text(re.compile("Sign in again|revoked", re.I))
    expect(shipment_entry(launch, shipment)).to_have_count(0)
    if access_change == "revocation":
        return

    device = open_field_connected(launch)
    username = "demo_client"
    if access_change == "different client":
        other = Client.objects.create(name="Synthetic River Monitoring")
        username = make_user("e2e_other_field_client", demo.password, client=other).username
    sign_in(device, username, demo.password, visit=False)
    expect(device.get_by_role("heading", name="Field device", level=1)).to_be_visible()
    if access_change == "different client":
        field(device, "Device name").fill("Other client’s field tablet")
        device.get_by_role("button", name="Register this browser").click()
    expect(device.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    launch = launch_field_offline(device)
    expect(launch.locator("[data-field-offline-status]")).to_contain_text(
        re.compile("No .*prepared")
    )
    expect(shipment_entry(launch, shipment)).to_have_count(0)


@pytest.mark.only_browser("chromium")
def test_expiry_removes_the_open_declaration_and_retains_unsent_observations(
    page: Page, demo: Lab, settings
):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    planned = shipment.samples.get(client_sample_id="TC-OF001-PLAN")
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    page.clock.install()
    open_planned_samples(page, demo)
    page.goto(reverse("field:prepare-shipment", args=[shipment.pk]))
    page.get_by_role("button", name=PREPARE_SHIPMENT, exact=True).click()
    expect(page.get_by_role("status").filter(has_text=DECLARATION_READY)).to_be_visible()
    expect(page.get_by_text("Ready offline", exact=True)).to_be_visible()
    wait_for_field_launch(page)
    launch = launch_field_offline(page)
    save_reopened_observation(launch, planned, "Synthetic location saved before declaration expiry")
    launch.get_by_role("button", name="Back to prepared samples", exact=True).click()
    shipment_entry(launch, shipment).click()
    expect(declaration_summary(launch).locator("..")).to_contain_text(shipment.coc_reference)

    launch.clock.fast_forward(timedelta(days=1, minutes=1) // timedelta(milliseconds=1))
    expect(launch.locator("[data-field-offline-status]")).to_contain_text(
        "Offline access has expired."
    )
    expect(declaration_summary(launch)).to_have_count(0)
    expect(shipment_entry(launch, shipment)).to_have_count(0)
    launch = launch_field_offline(launch)
    expect(launch.locator("[data-field-offline-status]")).to_contain_text(
        "Offline access has expired."
    )
    expect(shipment_entry(launch, shipment)).to_have_count(0)
    wait_for_local_collection_count(launch, 1)
    assert not FieldCollectionDelivery.objects.exists()


@pytest.mark.only_browser("chromium")
def test_empty_shipment_declaration_can_retry_after_storage_failure_and_replace_its_revision(
    page: Page, demo: Lab
):
    call_command("seed_commercial_demo", verbosity=0)
    source = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    shipment = submissions.create_submission(
        actor=source.created_by,
        token=uuid4(),
        project=source.project,
        coc_reference="SYN-EMPTY-FIELD-SHIPMENT",
    )
    open_planned_samples(page, demo)
    prepare_path = reverse("field:prepare-shipment", args=[shipment.pk])
    page.goto(prepare_path)
    wait_for_field_launch(page)
    prepare = page.get_by_role("button", name=PREPARE_SHIPMENT, exact=True)
    page.evaluate("""() => {
        const put = IDBObjectStore.prototype.put;
        IDBObjectStore.prototype.put = function (value, ...args) {
            if (this.name === 'prepared' && value.sample_id === '') {
                this.transaction.abort();
                return;
            }
            return put.call(this, value, ...args);
        };
    }""")
    prepare.click()
    expect(page.get_by_role("status").filter(has_text="available only in this tab")).to_be_visible()
    disconnect(page)
    summary = declaration_summary(page)
    summary.click()
    expect(summary.locator("..").get_by_text("No samples yet", exact=True)).to_be_visible()
    launch = launch_field_offline(page)
    expect(launch.locator("[data-field-offline-status]")).to_contain_text(
        re.compile("No .*prepared")
    )
    expect(shipment_entry(launch, shipment)).to_have_count(0)

    page = open_field_connected(launch)
    page.goto(prepare_path)
    page.get_by_role("button", name=PREPARE_SHIPMENT, exact=True).click()
    expect(page.get_by_role("status").filter(has_text=DECLARATION_READY)).to_be_visible()
    launch = launch_field_offline(page)
    shipment_entry(launch, shipment, shipment.revision).click()
    expect(declaration_summary(launch).locator("..").get_by_text("No samples yet")).to_be_visible()

    updated = submissions.update_submission(
        actor=shipment.created_by,
        submission_id=shipment.pk,
        expected_revision=shipment.revision,
        project=shipment.project,
        special_instructions="Synthetic handling instructions added to the empty draft.",
    )
    page = open_field_connected(launch)
    page.goto(prepare_path)
    page.get_by_role("button", name=PREPARE_SHIPMENT, exact=True).click()
    expect(page.get_by_role("status").filter(has_text=DECLARATION_READY)).to_be_visible()
    launch = launch_field_offline(page)
    expect(shipment_entry(launch, updated)).to_have_count(1)
    expect(shipment_entry(launch, shipment, shipment.revision)).to_have_count(0)
    shipment_entry(launch, updated, updated.revision).click()
    expect(declaration_summary(launch).locator("..")).to_contain_text(updated.special_instructions)


@pytest.mark.only_browser("chromium")
def test_online_review_of_a_closed_shipment_clears_only_its_prepared_work(page: Page, demo: Lab):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    planned = shipment.samples.get(client_sample_id="TC-OF001-PLAN")
    other = submissions.create_submission(
        actor=shipment.created_by,
        token=uuid4(),
        project=shipment.project,
        coc_reference="SYN-UNRELATED-FIELD-SHIPMENT",
    )
    open_planned_samples(page, demo)
    for draft in (other, shipment):
        page.goto(reverse("field:prepare-shipment", args=[draft.pk]))
        page.get_by_role("button", name=PREPARE_SHIPMENT, exact=True).click()
        expect(page.get_by_role("status").filter(has_text=DECLARATION_READY)).to_be_visible()
    expect(page.get_by_text("Ready offline", exact=True)).to_be_visible()

    updated = submissions.update_submission(
        actor=shipment.created_by,
        submission_id=shipment.pk,
        expected_revision=shipment.revision,
        project=shipment.project,
        special_instructions="Synthetic revised instructions before sample preparation.",
    )

    def interrupt_background_shipment_check(route):
        if route.request.post_data_json.get("shipments"):
            route.abort()
        else:
            route.continue_()

    # A failed background check can leave an older declaration next to a freshly prepared sample.
    page.route("**" + reverse("field:collection-status"), interrupt_background_shipment_check)
    page.goto(reverse("field:planned-samples"))
    prepare_samples(page, planned)
    launch = launch_field_offline(page)
    save_reopened_observation(
        launch, planned, "Synthetic field observation saved before submission"
    )
    expect(launch.get_by_role("region", name="Collection plan")).to_contain_text(
        f"Draft revision {updated.revision}."
    )
    launch.get_by_role("button", name="Back to prepared samples", exact=True).click()
    shipment_entry(launch, shipment, shipment.revision).click()
    expect(declaration_summary(launch).locator("..")).to_contain_text(shipment.coc_reference)

    submissions.save_sample(
        actor=shipment.created_by,
        submission_id=shipment.pk,
        expected_revision=updated.revision,
        sample_id=planned.pk,
        client_sample_id=planned.client_sample_id,
        matrix=planned.matrix,
        collection_type="grab",
        collected_at=datetime(2025, 1, 6, 17, 15, tzinfo=UTC),
        tests=planned.tests.all(),
        containers=planned.containers.values("description", "preservation", "quantity"),
    )
    shipment.refresh_from_db()
    submissions.submit_submission(
        actor=shipment.created_by, submission_id=shipment.pk, expected_revision=shipment.revision
    )

    launch.context.set_offline(False)
    launch.get_by_role("link", name="Review current shipment online", exact=True).click()
    detail = reverse("client_commercial:submission-detail", args=[shipment.pk])
    expect(launch).to_have_url(re.compile(f"{re.escape(detail)}$"))
    launch = launch_field_offline(launch)
    expect(shipment_entry(launch, other)).to_be_visible()
    expect(shipment_entry(launch, shipment)).to_have_count(0)
    expect(offline_sample(launch, planned)).to_have_count(0)
    wait_for_local_collection_count(launch, 1)
    assert not FieldCollectionDelivery.objects.exists()


def test_saved_collection_then_review_and_send_the_whole_shipment(
    page: Page, demo: Lab, live_server, tmp_path
):
    call_command("seed_commercial_demo", verbosity=0)
    shipment = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    field_sample = shipment.samples.get(client_sample_id="TC-OF001-PLAN")
    sample_ids = list(shipment.samples.values_list("client_sample_id", flat=True))
    detail_url = reverse("client_commercial:submission-detail", args=[shipment.pk])
    prepare_url = reverse("field:prepare-shipment", args=[shipment.pk])
    review_url = reverse("field:review-shipment", args=[shipment.pk])

    open_planned_samples(page, demo)
    page.goto(detail_url)
    page.get_by_role("link", name="Prepare shipment for offline use", exact=True).click()
    page.get_by_role("link", name="Review shipment", exact=True).click()
    expect(page.get_by_role("heading", name="Review shipment", level=1)).to_be_visible()
    expect(page.get_by_role("button", name="Submit to laboratory", exact=True)).to_be_disabled()
    for sample_id in sample_ids:
        expect(page.get_by_role("heading", name=sample_id, exact=True)).to_be_visible()
    expect(page.get_by_role("alert").filter(has_text="Submission blocked")).to_contain_text(
        field_sample.client_sample_id
    )

    page.goto(prepare_url)
    page.get_by_role("button", name="Prepare shipment for offline use", exact=True).click()
    expect(page.get_by_text("Ready offline", exact=True)).to_be_visible()
    page.context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    review_link = page.get_by_role("link", name="Review shipment", exact=True)
    expect(review_link).to_be_disabled()
    expect(page.get_by_text("Reconnect to review the latest draft.", exact=True)).to_be_visible()
    review_link.press("Enter")
    expect(page).to_have_url(re.compile(f"{re.escape(prepare_url)}$"))
    expect(page.get_by_text("Ready offline", exact=True)).to_be_visible()
    page.get_by_role("link", name=field_sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    pick(field(dialog, "Collection time zone"), "America/Los_Angeles")
    field(dialog, "Collected at").fill("2025-01-06T09:15")
    field(dialog, "Collector").fill("Synthetic Field Sampler")
    field(dialog, "Collection location").fill("Synthetic Outfall 009")
    save_collection_on_device(dialog)
    assert not FieldCollectionDelivery.objects.exists()
    assert not shipment.snapshots.exists()

    page.context.set_offline(False)
    dialog.get_by_role("button", name="Close form", exact=True).click()
    expect(review_link).to_be_enabled()
    review_link.click()
    expect(page).to_have_url(re.compile(f"{re.escape(review_url)}$"))
    expect(page.get_by_role("button", name="Submit to laboratory", exact=True)).to_be_disabled()
    page.goto(reverse("field:device"))
    saved = page.get_by_role("region", name="Saved collections")
    saved.get_by_role("link", name=field_sample.client_sample_id, exact=True).click()
    dialog.get_by_role("button", name="Send saved collection", exact=True).click()
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    shipment.refresh_from_db()
    assert shipment.status == Submission.Status.DRAFT
    assert not shipment.snapshots.exists()

    # The final review and its action are normal online navigation and form submission.
    context = page.context.browser.new_context(
        base_url=live_server.url,
        storage_state=page.context.storage_state(),
        java_script_enabled=False,
    )
    try:
        review = context.new_page()
        review.goto(detail_url)
        review.get_by_role("link", name="Review shipment", exact=True).click()
        expect(review).to_have_url(re.compile(f"{re.escape(review_url)}$"))
        expect(review.get_by_role("region", name="Samples")).to_contain_text(
            "2025-01-06 09:15 UTC-08:00"
        )
        expect(review.get_by_text("Synthetic Field Sampler", exact=True)).to_be_visible()
        expect(review.get_by_text("Synthetic Outfall 009", exact=True)).to_be_visible()
        expect(review.get_by_text("America/Los_Angeles", exact=True)).to_be_visible()
        assert not shipment.snapshots.exists()

        action = review.get_by_role("button", name="Submit to laboratory", exact=True)
        with review.expect_request(
            lambda request: request.method == "POST" and request.url.endswith(review_url)
        ) as sent:
            action.press("Enter")
        payload = parse_qs(sent.value.post_data)
        assert payload["expected_revision"] == [str(shipment.revision)]
        assert payload["csrfmiddlewaretoken"]
        expect(review).to_have_url(re.compile(f"{re.escape(detail_url)}$"))
        expect(review.get_by_text("Shipment submitted for laboratory review.")).to_be_visible()
        paper = review.get_by_role("link", name=re.compile("^Download paper custody sheet"))
        pdf = tmp_path / "shipment-custody-sheet.pdf"
        assert save_download(review, paper.click, pdf).startswith(b"%PDF-")
        paper_text = " ".join(pdf_text(pdf).split())
        for text in [
            shipment.coc_reference,
            *sample_ids,
            "America/Los_Angeles",
            "2025-01-06 09:15:00-08:00",
        ]:
            assert text in paper_text
    finally:
        context.close()

    shipment.refresh_from_db()
    assert shipment.status == Submission.Status.SUBMITTED
    assert shipment.order_id is None
    assert shipment.snapshots.count() == 1
    assert not page.console_errors
