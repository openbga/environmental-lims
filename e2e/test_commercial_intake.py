"""Planned quote and chain of custody through actual receipt, delivery target and labels.

A client accepts an issued quote and declares a shipment of bottles that are not collected yet.
Staff accept it into intake (an empty order: nothing is received), then record the physical
receipt, which cannot be completed without the real collection time. The delivery target, the
schedule and the real label PDF follow. Both roles can print the frozen submission for paper
custody. Another client sees none of it.
"""

import re
from datetime import datetime, timedelta
from urllib.parse import urlparse

import pytest
from conftest import Lab
from django.urls import reverse
from helpers import (
    choose,
    choose_test,
    expect_chosen,
    field,
    grid_search,
    local_input,
    make_user,
    menu_item,
    native_select,
    pdf_pages,
    pdf_text,
    pick,
    save_download,
    sign_in,
    sign_out,
)
from playwright.sync_api import Page, expect

from commercial.models import Submission

pytestmark = pytest.mark.django_db(transaction=True)

QUOTE = "Spring sludge and effluent characterization"  # issued, not yet accepted, by the seed
COC = "E2E-CLIENT-COC-1"
CLIENT_SAMPLE = "E2E-CL-S1"
SEAL_LABEL = "Declared custody seal numbers"
SEAL_NUMBERS = "000041-AB,  000042\nCooler 2 / TAG-000043"
DRAFT_WORKSHEET = "Download draft field worksheet"
PLANNED_CODE = re.compile(r"\bPLN-\d+-\d+-\d+\b")


@pytest.fixture
def commercial(demo: Lab):
    from django.core.management import call_command

    call_command("seed_commercial_demo", verbosity=0)
    return demo


def inspect_shipment(page, *, relinquished_by="Example Courier"):
    """Record the arrival observations for both bottles in these synthetic shipments."""
    field(page, "Received at").fill(local_input(timedelta(minutes=-20)))
    field(page, "Relinquished by").fill(relinquished_by)
    field(page, "Cooler temperature").fill("3.900")
    pick(field(page, "Coolant on arrival"), label="Wet ice")
    choose(field(page, "Custody seal"), "Intact")
    choose(field(page, "Preservation check"), "Checked on receipt")
    field(page, "Storage location").fill("Receipt bench")
    pick(field(page, "Disposition"), label="Proceed")
    for number in (1, 2):
        bottle = page.get_by_role("group", name=f"Container {number}", exact=True)
        choose(field(bottle, "Condition at receipt"), "Intact")


def download_planned_codes(page, path, revision):
    labels = page.get_by_role("link", name="Download planned bottle labels", exact=True)
    save_download(page, labels.click, path)
    pages = [part for part in pdf_text(path).split("\f") if part.strip()]
    assert pages
    codes = []
    for part in pages:
        text = " ".join(part.split())
        assert re.search(rf"\bDraft revision {revision}\b", text)
        (code,) = PLANNED_CODE.findall(text)
        codes.append(code)
    return codes


def test_planned_quote_and_coc_become_an_actual_receipt_schedule_and_labels(
    page: Page, commercial: Lab, tmp_path
):
    # ---- client: the quote needs an explicit acceptance of the prices and terms
    sign_in(page, "demo_client", commercial.password)
    page.get_by_role("navigation", name="Portal").get_by_role("link", name="Quotes").click()
    page.get_by_role("row", name=re.compile(QUOTE)).get_by_role("link").click()
    page.get_by_role("button", name="Accept version 1", exact=True).click()
    expect(page.locator("#vr-form-title")).to_have_text("Accept quote version 1")
    field(page, "Your purchase order or reference").fill("PO-E2E-2041")
    page.locator("#vr-form-dialog").get_by_role(
        "button", name=re.compile(r"^Accept version 1")
    ).click()
    expect(page.get_by_text("Confirm that you accept the prices and terms.")).to_be_visible()
    expect(page.get_by_text("Quote accepted.")).to_have_count(0)
    # The refusal keeps what the client typed and marks the confirmation as the invalid field.
    expect(field(page, "Your purchase order or reference")).to_have_value("PO-E2E-2041")
    expect(page.get_by_label(re.compile("I accept these prices and terms"))).to_have_attribute(
        "aria-invalid", "true"
    )
    page.get_by_label(re.compile("I accept these prices and terms")).check()
    page.locator("#vr-form-dialog").get_by_role(
        "button", name=re.compile(r"^Accept version 1")
    ).click()
    expect(page.get_by_text("Quote accepted.")).to_be_visible()

    # ---- client: a shipment declared before sampling; required fields explained inline
    page.get_by_role("navigation", name="Portal").get_by_role("link", name="Submissions").click()
    page.get_by_role("link", name="New submission").first.click()
    page.get_by_role("button", name="Create submission").click()
    expect(page.locator("#id_coc_reference")).to_have_attribute("aria-invalid", "true")
    pick(field(page, "Project"), index=1)
    pick(page.get_by_label("Accepted quote"), index=1)
    page.locator("#id_coc_reference").fill(COC)
    field(page, "Carrier / tracking").fill("Example Courier")
    field(page, "Number of coolers / packages").fill("1")
    field(page.get_by_role("group", name="Shipment"), SEAL_LABEL).fill(SEAL_NUMBERS)
    page.get_by_role("button", name="Create submission").click()
    expect(page.get_by_text("Draft created.")).to_be_visible()
    draft_seals = page.get_by_text(SEAL_LABEL, exact=True).locator("xpath=following-sibling::dd")
    expect(draft_seals).to_be_visible()
    assert draft_seals.text_content() == SEAL_NUMBERS
    expect(page.get_by_role("button", name=DRAFT_WORKSHEET, exact=True)).to_be_disabled()
    expect(page.get_by_text("Add a sample to download the worksheet.", exact=True)).to_be_visible()
    draft_downloads = page.get_by_role("link", name=re.compile("^Download paper custody sheet"))
    expect(draft_downloads).to_have_count(0)

    page.get_by_role("link", name=re.compile("^Add sample")).first.click()
    field(page, "Your sample ID").fill(CLIENT_SAMPLE)
    pick(field(page, "Matrix"), label="Water")
    # Bottles are being prepared: no collection time, only a planned date.
    field(page, "Planned collection date").fill((local_input(timedelta(days=2)))[:10])
    field(page, "Collection location").fill("Synthetic Test Creek outfall 001")
    field(page, "Collector name").fill("Example Collector")
    choose_test(page, "Lead")
    container = page.get_by_role("group", name="Container type 1", exact=True)
    choose(field(container, "Container type"), "500 mL HDPE bottle")
    choose(field(container, "Preservative"), "HNO3 to pH < 2")
    field(container, "Quantity").fill("2")
    page.get_by_role("button", name="Add sample").click()
    expect(page.get_by_text(f"Saved {CLIENT_SAMPLE}.")).to_be_visible()
    page.get_by_role("button", name="Submit to laboratory").click()
    expect(page.get_by_text("Submitted. The laboratory will review it")).to_be_visible()
    submission_id = urlparse(page.url).path.strip("/").split("/")[-1]
    portal_download = page.get_by_role("link", name="Download paper custody sheet for version 1")
    portal_paper_path = portal_download.get_attribute("href")
    portal_pdf = tmp_path / "portal-custody-sheet.pdf"
    portal_pdf_bytes = save_download(page, portal_download.click, portal_pdf)
    assert portal_pdf_bytes.startswith(b"%PDF-")
    paper_text = pdf_text(portal_pdf)
    assert COC in paper_text and CLIENT_SAMPLE in paper_text
    assert SEAL_LABEL in " ".join(paper_text.split()) and "000041-AB, 000042" in paper_text
    assert "Cooler 2 / TAG-000043" in paper_text
    assert "Custody transfers" in paper_text and "Actual collection" in paper_text
    sign_out(page, "^demo_client")

    # ---- staff: acceptance opens an EMPTY order; planned labels are not lab accessions
    sign_in(page, "demo_custodian", commercial.password)
    page.get_by_role("link", name="Client submissions", exact=True).click()
    page.goto(f"/commercial/submissions/{submission_id}/")
    submitted_seals = page.get_by_text(SEAL_LABEL, exact=True).locator(
        "xpath=following-sibling::dd"
    )
    expect(submitted_seals).to_be_visible()
    assert submitted_seals.text_content() == SEAL_NUMBERS
    staff_download = page.get_by_role("link", name="Download paper custody sheet", exact=True)
    staff_pdf = tmp_path / "staff-custody-sheet.pdf"
    assert save_download(page, staff_download.click, staff_pdf) == portal_pdf_bytes
    assert COC in pdf_text(staff_pdf)
    page.get_by_role("button", name="Accept into intake").click()
    expect(page.get_by_text("Accepted into intake.")).to_be_visible()
    expect(page.get_by_text(re.compile(r"Received as VR-"))).to_have_count(0)
    href = page.get_by_role("link", name="Planned bottle labels").get_attribute("href")
    planned = tmp_path / "planned"
    planned.mkdir()
    (planned / "labels.pdf").write_bytes(page.context.request.get(href).body())
    text = pdf_text(planned / "labels.pdf")
    assert "PLANNED" in text and CLIENT_SAMPLE in text and "PLN-" in text
    assert pdf_pages(planned / "labels.pdf") == 2  # two declared bottles
    first_code, second_code = PLANNED_CODE.findall(text)
    assert "VR-" not in text, "a planned label must not carry a laboratory accession"

    page.get_by_role("button", name="Menu", exact=True).click()
    page.get_by_role("dialog", name="Menu").get_by_role("link", name="Chains of custody").click()
    page.get_by_role("link", name=COC).click()
    order_path = urlparse(page.url).path
    expect(page.get_by_text("No samples received on this chain of custody yet")).to_be_visible()
    expect(page.get_by_role("button", name="Labels")).to_have_count(0)  # nothing to label yet

    # ---- staff: the physical receipt cannot be recorded without the real collection time
    page.goto(f"/commercial/submissions/{submission_id}/")
    page.get_by_role("link", name=re.compile(rf"^Receive {CLIENT_SAMPLE}")).click()
    inspection = page.get_by_role("group", name="Receipt inspection")
    declared_seals = inspection.get_by_text(SEAL_LABEL, exact=True).locator(
        "xpath=following-sibling::dd"
    )
    expect(declared_seals).to_be_visible()
    assert declared_seals.text_content() == SEAL_NUMBERS
    expect_chosen(field(inspection, "Custody seal"), "")
    expect(page.get_by_text("The client declared no collection time.")).to_be_visible()
    expect(field(page, "Collected / composite ended at")).to_have_value("")
    expect(field(page, "Client sample ID")).to_have_value(CLIENT_SAMPLE)  # declared, prefilled
    page.get_by_role("button", name="Receive sample").click()
    expect(page.locator("#id_collected_at")).to_have_attribute("aria-invalid", "true")
    expect(declared_seals).to_contain_text("000041-AB")
    field(page, "Collected / composite ended at").fill(local_input(timedelta(hours=-5)))
    for number in (1, 2):
        bottle = page.get_by_role("group", name=f"Container {number}", exact=True)
        expect_chosen(field(bottle, "Container type"), "500 mL HDPE bottle")
    inspect_shipment(page)
    # Physical arrival order can differ from the order on the planned label sheet.
    first_bottle = page.get_by_role("group", name="Container 1", exact=True)
    second_bottle = page.get_by_role("group", name="Container 2", exact=True)
    first_code_field = field(first_bottle, "Planned bottle code")
    second_code_field = field(second_bottle, "Planned bottle code")
    expect(first_code_field).to_have_value("")
    first_code_field.fill(second_code.lower())
    first_code_field.press("Enter")  # Keyboard scanners may append a carriage return.
    expect(first_code_field).to_be_focused()
    second_code_field.fill(first_code)
    changed_location = "Synthetic Test Creek outfall 002"
    field(page, "Collection location").fill(changed_location)
    page.get_by_role("button", name="Receive sample").click()
    reason = field(page, "Reason for changing declared details")
    expect(reason).to_have_attribute("aria-invalid", "true")
    expect(field(page, "Collection location")).to_have_value(changed_location)
    reason.fill("The signed custody sheet identifies outfall 002.")
    page.get_by_role("button", name="Receive sample").click()
    expect(page.get_by_text(re.compile(r"Received VR-\d+"))).to_be_visible()
    lab_id = re.search(r"VR-\d+", page.get_by_text(re.compile(r"Received VR-\d+")).inner_text())[0]
    expect(page.get_by_role("link", name=re.compile(f"Received as {lab_id}"))).to_be_visible()

    history = page.locator(".vr-history-item").filter(
        has_text="The signed custody sheet identifies outfall 002."
    )
    expect(history.locator("del")).to_have_text("Synthetic Test Creek outfall 001")
    expect(history).to_contain_text(changed_location)
    expect(history).to_contain_text(lab_id)
    expect(history).to_contain_text("Received against submitted version 1")
    for planned_code, lab_label in ((second_code, f"{lab_id}-01"), (first_code, f"{lab_id}-02")):
        link = history.get_by_role("listitem").filter(has_text=planned_code)
        expect(link).to_contain_text(lab_label)
    page.get_by_role("link", name=re.compile(f"Received as {lab_id}")).click()
    observed_seal = page.get_by_text("Custody seal", exact=True).locator(
        "xpath=following-sibling::dd"
    )
    expect(observed_seal).to_have_text("Intact")

    # ---- staff: delivery target needs a reason and is kept in history
    page.goto(order_path)
    menu_item(page, "More", "Change delivery target").click()
    target = local_input(timedelta(days=7))
    field(page, "Delivery target").fill(target)
    page.get_by_role("button", name="Change delivery target").click()
    expect(page.locator("#id_reason")).to_have_attribute("aria-invalid", "true")
    # Input preserved: the submitted value in the server's format, and the same value as shown.
    expect(native_select(field(page, "Delivery target"))).to_have_value(target)
    expect(field(page, "Delivery target")).to_have_value(target.replace("T", " "))
    page.locator("#id_reason").fill("Agreed with the client at receipt")
    page.get_by_role("button", name="Change delivery target").click()
    expect(
        page.get_by_text("Delivery target updated; prior target retained in history.")
    ).to_be_visible()
    # History: the full schedule page lists it (form dialogs leave history panels out).
    schedule = page.request.get(f"{order_path}schedule/")
    assert "Agreed with the client at receipt" in schedule.text()
    page.get_by_role("button", name="Menu", exact=True).click()
    page.get_by_role("dialog", name="Menu").get_by_role("link", name="Delivery schedule").click()
    grid_search(page, "Filter the delivery schedule").fill(lab_id)
    page.get_by_role("button", name="Apply").click()
    rows = page.locator("table.vr-table tbody tr").filter(has_text=lab_id)
    expect(rows).to_have_count(1)  # Lead only: the one declared test
    expect(rows.first).to_contain_text(target[:10])
    expect(rows.first).to_contain_text("Lead")

    # ---- staff: actual labels exist now: one page per container, times the copies asked for
    page.goto(order_path)
    page.get_by_role("button", name="Labels").click()
    page.get_by_label("Copies of each").fill("2")
    url = page.evaluate(
        """() => { const f = document.querySelector('form.vr-labels-menu');
                   return f.action + '?' + new URLSearchParams(new FormData(f)); }"""
    )
    response = page.context.request.get(url)
    assert response.ok and response.headers["content-type"].startswith("application/pdf")
    labels = tmp_path / "actual"
    labels.mkdir()
    (labels / "labels.pdf").write_bytes(response.body())
    assert pdf_pages(labels / "labels.pdf") == 4  # 2 containers x 2 copies
    assert lab_id in pdf_text(labels / "labels.pdf")
    sign_out(page)

    # ---- isolation: another client sees none of the submission, quote or labels
    from receipt.models import Client

    other = Client.objects.create(name="Other Synthetic Client")
    make_user("other_client", commercial.password, client=other)
    sign_in(page, "other_client", commercial.password)
    assert page.goto(f"/portal/submissions/{submission_id}/").status == 404
    assert page.goto(f"/portal/submissions/{submission_id}/edit/").status == 404
    assert page.request.get(portal_paper_path).status == 404
    assert page.goto(f"{order_path}labels/").status == 403  # staff only
    page.goto("/portal/submissions/")
    expect(page.get_by_text(COC)).to_have_count(0)


def test_download_draft_field_worksheet_and_keep_the_submitted_sheet(
    page: Page, commercial: Lab, tmp_path
):
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    client_path = reverse("client_commercial:submission-detail", args=[submission.pk])
    worksheet = page.get_by_role("link", name=DRAFT_WORKSHEET, exact=True)
    paper_sheet = page.get_by_role("link", name="Download paper custody sheet for version 1")
    original_revision = submission.revision

    sign_in(page, "demo_client", commercial.password)
    page.goto(client_path)
    original_codes = download_planned_codes(page, tmp_path / "draft-labels.pdf", original_revision)
    draft_pdf = tmp_path / "draft-worksheet.pdf"
    assert save_download(page, worksheet.click, draft_pdf).startswith(b"%PDF-")
    text = " ".join(pdf_text(draft_pdf).split())
    for value in (
        "Draft field worksheet",
        f"Draft revision {original_revision}",
        submission.coc_reference,
        submission.carrier,
        "TC-OF001-PLAN",
        "Planned bottle codes",
        "Planned collection date",
        "Actual collection",
        "Collector signature",
        "Custody transfers",
        "Relinquishing signature",
    ):
        assert value in text
    assert PLANNED_CODE.findall(text) == original_codes
    expect(paper_sheet).to_have_count(0)

    page.get_by_role("button", name="Submit to laboratory").click()
    expect(page.get_by_text("Submitted. The laboratory will review it")).to_be_visible()
    expect(worksheet).to_have_count(0)
    submitted_pdf = tmp_path / "submitted-sheet.pdf"
    submitted_bytes = save_download(page, paper_sheet.click, submitted_pdf)
    submitted_text = " ".join(pdf_text(submitted_pdf).split())
    assert "Paper chain of custody" in submitted_text
    assert f"Declaration v1 | Draft revision {original_revision}" in submitted_text
    assert PLANNED_CODE.findall(submitted_text) == original_codes
    sign_out(page, "^demo_client")

    sign_in(page, "demo_custodian", commercial.password)
    page.goto(reverse("commercial:submission-detail", args=[submission.pk]))
    staff_sheet = page.get_by_role("link", name="Download paper custody sheet", exact=True)
    assert save_download(page, staff_sheet.click, tmp_path / "staff-sheet.pdf") == submitted_bytes
    page.get_by_role("button", name="Return to client", exact=True).click()
    dialog = page.get_by_role("dialog", name="Return submission for changes")
    field(dialog, "What the client should correct").fill("Update the tracking and bottle count.")
    dialog.get_by_role("button", name="Return to client", exact=True).click()
    expect(page.get_by_text("Returned to the client for changes.")).to_be_visible()
    sign_out(page)

    sign_in(page, "demo_client", commercial.password)
    page.goto(client_path)
    expect(worksheet).to_be_visible()
    page.get_by_role("link", name="Edit", exact=True).click()
    new_carrier = "Synthetic Courier / NEW-00072"
    field(page, "Carrier / tracking").fill(new_carrier)
    field(page, SEAL_LABEL).fill(SEAL_NUMBERS)
    page.get_by_role("button", name="Save changes").click()
    expect(page.get_by_text("Details saved.")).to_be_visible()
    page.get_by_role("link", name="TC-OF001-PLAN", exact=True).click()
    container = page.get_by_role("group", name="Container type 1", exact=True)
    field(container, "Quantity").fill("2")
    page.get_by_role("button", name="Save changes").click()
    expect(page.get_by_text("Saved TC-OF001-PLAN.")).to_be_visible()
    submission.refresh_from_db()
    assert submission.revision > original_revision
    revised_codes = download_planned_codes(
        page, tmp_path / "revised-labels.pdf", submission.revision
    )
    assert len(revised_codes) == len(original_codes) + 1
    returned_pdf = tmp_path / "revised-worksheet.pdf"
    save_download(page, worksheet.click, returned_pdf)
    revised_text = " ".join(pdf_text(returned_pdf).split())
    assert f"Draft revision {submission.revision}" in revised_text
    assert new_carrier in revised_text and "000041-AB, 000042" in revised_text
    assert PLANNED_CODE.findall(revised_text) == revised_codes
    assert new_carrier not in submitted_text

    page.get_by_role("button", name="Submit to laboratory").click()
    expect(page.get_by_text("Submitted. The laboratory will review it")).to_be_visible()
    second_sheet = page.get_by_role("link", name="Download paper custody sheet for version 2")
    second_pdf = tmp_path / "submitted-sheet-v2.pdf"
    save_download(page, second_sheet.click, second_pdf)
    second_text = " ".join(pdf_text(second_pdf).split())
    assert f"Declaration v2 | Draft revision {submission.revision}" in second_text
    assert PLANNED_CODE.findall(second_text) == revised_codes
    assert save_download(page, paper_sheet.click, tmp_path / "frozen-sheet.pdf") == submitted_bytes


def test_expected_receipt_keeps_both_instants_during_a_repeated_hour(page: Page, commercial: Lab):
    from django.utils import timezone

    from accounts.models import User
    from commercial import submissions

    sub = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    expected = sub.samples.get(client_sample_id="TC-OF001-B")
    start = datetime.fromisoformat("2024-11-03T01:02:17.123456-04:00")
    end = datetime.fromisoformat("2024-11-03T01:02:17.654321-05:00")
    expected.collection_started_at, expected.collected_at = start, end
    expected.save(update_fields=["collection_started_at", "collected_at"])
    submissions.submit_submission(
        actor=sub.created_by, submission_id=sub.pk, expected_revision=sub.revision
    )
    submissions.accept_submission(
        actor=User.objects.get(username="demo_custodian"), submission_id=sub.pk, snapshot_number=1
    )
    sign_in(page, "demo_custodian", commercial.password)
    page.goto(reverse("commercial:submission-receive", args=[sub.pk, expected.pk]))
    expect(
        page.get_by_text(SEAL_LABEL, exact=True).locator("xpath=following-sibling::dd")
    ).to_have_text("Not stated")
    for label, original in (
        ("Composite started at", start),
        ("Collected / composite ended at", end),
    ):
        control = field(page, label)
        wall_time = timezone.localtime(original).strftime("%Y-%m-%dT%H:%M:%S")
        expect(native_select(control)).to_have_value(wall_time)
        expect(control).to_have_value(wall_time.replace("T", " "))
        expect(
            page.get_by_text(timezone.localtime(original).isoformat(sep=" "), exact=False).first
        ).to_be_visible()
    inspect_shipment(page)
    page.get_by_role("button", name="Receive sample").click()
    expect(page.get_by_text(re.compile(r"Received VR-\d+"))).to_be_visible()
    expected.refresh_from_db()
    assert expected.sample.collection_started_at == start
    assert expected.sample.collected_at == end
