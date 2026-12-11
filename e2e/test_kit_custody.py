"""A client starts a custody record from a packed kit, records the collection, submits, and the
laboratory receives the bottles by the kit's own codes."""

import re
from decimal import Decimal

import pytest
from conftest import Lab
from django.urls import reverse
from helpers import field, pick, sign_in, sign_out
from playwright.sync_api import Page, expect
from test_commercial_intake import inspect_shipment
from test_field_collection import open_planned_samples
from test_prepared_field_samples import (
    launch_field_offline,
    offline_sample,
    open_reopened_sample,
    prepare_samples,
    reopened_bottle_lookup,
    wait_for_field_launch,
)

pytestmark = pytest.mark.django_db(transaction=True)


def packed_kit(*, pack_in_browser=None):
    """Two bottle lines for the demo client's project: the catalog and template by service, and
    the kit itself by service unless the caller packs it in the browser."""
    from helpers import lead_water

    from accounts.models import User
    from catalog.models import BottleType
    from catalog.services import save_bottle_type
    from receipt.kits import pack_kit, save_kit_template
    from receipt.models import Project

    lead = lead_water()
    admin = User.objects.get(username="demo_admin")
    manager = User.objects.get(username="demo_project_manager")
    project = Project.objects.get(name="Test Creek Outfall 001")
    bottles = []
    for code, volume, preservative in (
        ("E2E-HDPE-500", "500.125", "Nitric acid (HNO3) to pH < 2"),
        ("E2E-HDPE-250", "250", "None"),
    ):
        bottle, _ = save_bottle_type(
            actor=admin,
            instance=BottleType(
                code=code,
                name=f"E2E {code}",
                container_type="Plastic (HDPE)",
                preservative=preservative,
                nominal_volume=Decimal(volume),
                volume_unit="mL",
            ),
            tests=[lead],
        )
        bottles.append(bottle)
    template, _ = save_kit_template(
        actor=manager,
        project=project,
        name="E2E quarterly metals",
        lines=[
            {"bottle_type": bottles[0], "quantity": 2, "tests": [lead]},
            {"bottle_type": bottles[1], "quantity": 1, "tests": [lead]},
        ],
    )
    if pack_in_browser:
        return template
    return pack_kit(actor=manager, template=template)


def test_pack_start_collect_submit_and_receive_with_the_kits_codes(page: Page, demo: Lab):
    from commercial.models import Submission, SubmissionKit
    from receipt.kit_models import Kit
    from receipt.models import Sample

    template = packed_kit(pack_in_browser=True)

    # Staff pack the kit in the browser.
    sign_in(page, "demo_custodian", demo.password)
    page.goto(reverse("receipt:kit-create"))
    dialog = page.locator("#vr-form-dialog")
    pick(field(dialog, "Kit template"), label=f"{template.project.client.name} / {template}")
    dialog.get_by_role("button", name="Pack kit", exact=True).click()
    expect(page.get_by_role("heading", level=1, name=re.compile(r"^KIT-\d{6}$"))).to_be_visible()
    kit = Kit.objects.get()
    codes = [b.code for b in kit.bottles.order_by("sequence")]
    assert len(codes) == 3
    expect(page.get_by_text("Custody record", exact=True)).to_have_count(0)
    sign_out(page, "^demo_custodian|^Demo")

    # The client's sampler starts the record from one bottle label, typed in lower case.
    sign_in(page, "demo_client", demo.password)
    page.get_by_role("navigation", name="Portal").get_by_role("link", name="Submissions").click()
    page.get_by_role("link", name="Field device", exact=True).click()
    field(page, "Device name").fill("Creek crew tablet")
    page.get_by_role("button", name="Register this browser").click()
    expect(page.locator(".vr-page-meta .vr-status")).to_have_text("Active")
    page.get_by_role("link", name="Start from a kit", exact=True).click()
    # The page is a form, so it opens in the shared dialog over the page it was clicked on.
    dialog = page.get_by_role("dialog", name="Start from a kit")
    expect(dialog).to_be_visible()
    reference = field(dialog, "Kit number or bottle code")
    assert reference.get_attribute("maxlength") is None  # a browser must never shorten the code

    reference.fill(f"{kit.number}-099")
    dialog.get_by_role("button", name="Start custody record", exact=True).click()
    refusal = "does not match a kit you can start a custody record from"
    expect(dialog.get_by_text(refusal).first).to_be_visible()
    assert not Submission.objects.exists()

    # A real code followed by spaces and a 41st character, inserted in one native action: the
    # control keeps all 41 characters, so it is refused as too long and no record is started.
    page.keyboard.press("ControlOrMeta+A")
    full = codes[2] + " " * (40 - len(codes[2])) + "X"
    reference.click()
    page.keyboard.press("ControlOrMeta+A")
    page.keyboard.insert_text(full)
    expect(reference).to_have_value(full)
    dialog.get_by_role("button", name="Start custody record", exact=True).click()
    expect(dialog.get_by_text("Enter at most 40 characters")).to_be_visible()
    assert not Submission.objects.exists()

    reference.fill(codes[2].lower())
    dialog.get_by_role("button", name="Start custody record", exact=True).click()
    expect(page.get_by_text("Draft created from the kit.")).to_be_visible()
    submission = Submission.objects.get()
    assert SubmissionKit.objects.get().kit == kit
    expect(page.get_by_text(f"Started from kit {kit.number}")).to_be_visible()
    samples = list(submission.samples.order_by("position"))
    assert len(samples) == 2
    expect(page.get_by_role("link", name=samples[0].client_sample_id)).to_be_visible()

    # The labels the client prints carry the kit's codes.
    labels = page.request.get(
        reverse(
            "client_commercial:submission-draft-labels", args=[submission.pk, submission.revision]
        )
    )
    assert labels.ok and labels.body().startswith(b"%PDF-")

    # In Field work the sampler finds a sample by one bottle code, as for any planned code.
    page.goto(reverse("field:planned-samples"))
    bottle = page.get_by_label("Planned bottle code", exact=True)
    bottle.fill(codes[0].lower())
    bottle.press("Enter")
    expect(page.locator("[data-field-plan]")).to_have_count(1)
    row = page.get_by_role("row").filter(has_text=samples[0].client_sample_id)
    expect(row).to_contain_text(submission.coc_reference)
    row.get_by_role("link", name=samples[0].client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    expect(dialog).to_be_visible()
    plan = dialog.get_by_role("region", name="Collection plan")
    expect(plan).to_contain_text("500.125 mL Plastic (HDPE)")
    expect(plan.get_by_role("cell", name=", ".join(codes[:2]), exact=True)).to_be_visible()
    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    field(dialog, "Collector").fill("E2E Sampler")
    field(dialog, "Collection location").fill("Synthetic creek outfall 001")
    dialog.get_by_role("button", name="Record collection", exact=True).click()
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()

    # The second sample too, then submit the draft.
    page.goto(reverse("field:planned-samples"))
    page.get_by_role("link", name=samples[1].client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")
    expect(dialog.get_by_role("region", name="Collection plan")).to_contain_text(codes[2])
    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    field(dialog, "Collected at").fill("2025-01-15T08:50")
    field(dialog, "Collector").fill("E2E Sampler")
    field(dialog, "Collection location").fill("Synthetic creek outfall 001")
    dialog.get_by_role("button", name="Record collection", exact=True).click()
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()

    page.goto(reverse("client_commercial:submission-detail", args=[submission.pk]))
    page.get_by_role("button", name="Submit to laboratory").click()
    expect(page.get_by_text("Submitted. The laboratory will review it")).to_be_visible()
    sign_out(page, "^demo_client")

    # Staff: the kit shows its record, the submission shows its kit, and receipt matches by code.
    sign_in(page, "demo_custodian", demo.password)
    page.goto(reverse("receipt:kit-detail", args=[kit.pk]))
    expect(page.get_by_text(submission.number).first).to_be_visible()
    expect(page.get_by_text("Custody record started")).to_be_visible()
    page.goto(reverse("commercial:submission-detail", args=[submission.pk]))
    expect(page.get_by_role("link", name=kit.number).first).to_be_visible()
    page.get_by_role("button", name="Accept into intake").click()
    page.get_by_role("link", name=f"Receive {samples[0].client_sample_id}", exact=True).click()
    expect(page.get_by_text(f"From kit {kit.number}")).to_be_visible()
    inspect_shipment(page)
    first = page.get_by_role("group", name="Container 1", exact=True)
    second = page.get_by_role("group", name="Container 2", exact=True)
    # Physical arrival order can differ from the label sheet; a scanner types the code then Enter.
    field(first, "Planned bottle code").fill(codes[1].lower())
    field(first, "Planned bottle code").press("Enter")
    field(second, "Planned bottle code").fill(codes[0])
    page.get_by_role("button", name="Receive sample").click()
    expect(page.get_by_text(re.compile(r"Received VR-\d+"))).to_be_visible()
    lab_id = re.search(r"VR-\d+", page.get_by_text(re.compile(r"Received VR-\d+")).inner_text())[0]
    history = page.locator(".vr-history-item").filter(has_text="Received against submitted version")
    for code, label in ((codes[1], f"{lab_id}-01"), (codes[0], f"{lab_id}-02")):
        expect(history.get_by_role("listitem").filter(has_text=code)).to_contain_text(label)
    assert Sample.objects.filter(submission_sample=samples[0]).exists()
    assert not page.console_errors


@pytest.mark.only_browser("chromium")
def test_a_kit_bottle_code_opens_the_prepared_sample_offline(page: Page, demo: Lab):
    from accounts.models import User
    from commercial import kit_custody

    kit = packed_kit()
    sampler = User.objects.get(username="demo_client")
    submission = kit_custody.start_custody_record(actor=sampler, reference=kit.number)
    first, second = list(submission.samples.order_by("position"))
    # The sampler fills in where the second sample is taken; the kit gave everything else.
    for sample in (first, second):
        sample.collector_name, sample.collection_location = "E2E Sampler", "Synthetic outfall"
        sample.save(update_fields=["collector_name", "collection_location"])
    code = kit.bottles.order_by("sequence").last().code
    first_code = kit.bottles.order_by("sequence").first().code

    open_planned_samples(page, demo)
    prepare_samples(page, first, second)
    wait_for_field_launch(page)

    launch = launch_field_offline(page)
    lookup = reopened_bottle_lookup(launch)
    bottle = field(lookup, "Planned bottle code")
    status = launch.locator("#prepared-bottle-status")
    plan = launch.get_by_role("region", name="Collection plan")
    requests = []
    launch.on("request", lambda r: requests.append(r.url) if r.is_navigation_request() else None)

    bottle.fill(f"{kit.number}-099")
    bottle.press("Enter")
    expect(status).to_contain_text("No prepared sample matches this bottle code.")
    expect(plan).to_be_hidden()
    bottle.fill("KIT-12")
    bottle.press("Enter")
    expect(status).to_contain_text("Enter the full code printed on the bottle label.")

    bottle.fill(code.lower())
    bottle.press("Enter")
    expect(plan.get_by_role("cell", name=code, exact=True)).to_be_visible()
    form = launch.locator("[data-field-offline-form]")
    expect(field(form, "Collection location")).to_have_value("Synthetic outfall")
    launch.get_by_role("button", name="Back to prepared samples", exact=True).click()
    bottle.fill(first_code)
    bottle.press("Enter")
    expect(plan.get_by_role("cell", name=re.compile(re.escape(first_code)))).to_be_visible()
    launch.get_by_role("button", name="Back to prepared samples", exact=True).click()
    expect(offline_sample(launch, first)).to_be_visible()
    open_reopened_sample(launch, second)
    assert requests == []
