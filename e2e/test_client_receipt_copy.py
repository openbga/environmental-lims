"""The client's printable receipt copy (#222).

An accepted synthetic portal submission with two samples: before receipt the portal offers no
copy. The custodian receives one sample with a broken bottle, a discrepancy and a disposition
note. The client opens and prints the copy: the received sample's facts are there, the second
sample is still expected, and nothing the custodian wrote or their name is in the page source.
Another client is refused. The submitted custody sheet stays byte-identical, and a later staff
correction shows on the copy as a correction.
"""

import hashlib
import re
import uuid
from datetime import timedelta

import pytest
from conftest import Lab
from django.urls import reverse
from django.utils import timezone
from helpers import choose, field, local_input, make_user, pick, save_download, sign_in, sign_out
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.django_db(transaction=True)

DISCREPANCY = "E2E discrepancy: second bottle cracked at the shoulder"
DISPOSITION_NOTE = "E2E disposition note: analyse the intact bottle and qualify"
CORRECTION_REASON = "E2E correction: seal re-inspected under the bench light"
COC = "E2E-RECEIPT-COPY-COC"
PRINT_HOOK = "window.print = () => { document.body.dataset.printInvoked = 'yes'; }"


def accepted_two_sample_submission():
    from accounts.models import User
    from catalog.models import TestDefinition
    from commercial import submissions
    from commercial.models import Submission
    from receipt.models import Project

    client_user = User.objects.get(username="demo_client")
    project = Project.objects.filter(client=client_user.client).order_by("pk").first()
    tests = list(
        TestDefinition.objects.filter(matrix="water", is_active=True, method__is_active=True)[:1]
    )
    sub = submissions.create_submission(
        actor=client_user, token=uuid.uuid4(), project=project, coc_reference=COC
    )
    for number in (1, 2):
        submissions.save_sample(
            actor=client_user,
            submission_id=sub.pk,
            expected_revision=Submission.objects.get(pk=sub.pk).revision,
            tests=tests,
            containers=[{"description": "250 mL HDPE", "preservation": "HNO3", "quantity": 2}],
            client_sample_id=f"E2E-RC-{number}",
            matrix="water",
            collection_type="grab",
            collection_started_at=None,
            collected_at=timezone.now() - timedelta(hours=5),
            collector_name="E2E Sampler",
            collection_location="E2E Outfall 001",
            field_notes="",
        )
    sub.refresh_from_db()
    submissions.submit_submission(
        actor=client_user, submission_id=sub.pk, expected_revision=sub.revision
    )
    submissions.accept_submission(
        actor=User.objects.get(username="demo_project_manager"),
        submission_id=sub.pk,
        snapshot_number=1,
    )
    return Submission.objects.get(pk=sub.pk)


def download_sheet(page: Page, detail_url: str, path) -> bytes:
    page.goto(detail_url)
    link = page.get_by_role("link", name="Download paper custody sheet for version 1")
    return save_download(page, link.click, path)


def test_client_prints_what_the_laboratory_recorded_at_receipt(page: Page, demo: Lab, tmp_path):
    from accounts.models import User
    from commercial.models import SubmissionSnapshot

    sub = accepted_two_sample_submission()
    declaration = SubmissionSnapshot.objects.get(submission=sub).data
    detail_url = reverse("client_commercial:submission-detail", args=[sub.pk])
    copy_url = reverse("client_commercial:submission-receipt-copy", args=[sub.pk])
    custodian = User.objects.get(username="demo_custodian")
    custodian_names = [n for n in (custodian.get_full_name(), custodian.username) if n]

    # 1. Before anything is received, the portal offers no copy.
    sign_in(page, "demo_client", demo.password)
    page.goto(detail_url)
    expect(page.get_by_role("link", name="Receipt copy")).to_have_count(0)
    page.goto(copy_url)
    expect(page.get_by_text("Nothing received yet")).to_be_visible()
    expect(page.get_by_role("button", name="Print")).to_have_count(0)
    sheet_before = download_sheet(page, detail_url, tmp_path / "before.pdf")
    sign_out(page, "^demo_client")

    # 2. The custodian receives one sample: one bottle broken, a discrepancy and a note.
    sign_in(page, "demo_custodian", demo.password)
    page.goto(reverse("commercial:submission-detail", args=[sub.pk]))
    page.get_by_role("link", name=re.compile(r"^Receive E2E-RC-1")).click()
    field(page, "Received at").fill(local_input(timedelta(minutes=-20)))
    field(page, "Relinquished by").fill("E2E Courier")
    field(page, "Cooler temperature").fill("4.2")
    pick(field(page, "Coolant on arrival"), label="Wet ice")
    choose(field(page, "Custody seal"), "Intact")
    choose(field(page, "Preservation check"), "Preservation verified at receipt")
    field(page, "Storage location").fill("E2E receipt bench")
    for number, condition in ((1, "Intact"), (2, "Broken or cracked")):
        bottle = page.get_by_role("group", name=f"Container {number}", exact=True)
        choose(field(bottle, "Condition at receipt"), condition)
    field(page, "Discrepancy").fill(DISCREPANCY)
    pick(field(page, "Disposition"), label="Qualify")
    field(page, "Disposition note").fill(DISPOSITION_NOTE)
    page.get_by_role("button", name="Receive sample").click()
    received = page.get_by_text(re.compile(r"Received VR-\d+"))
    expect(received).to_be_visible()
    lab_id = re.search(r"VR-\d+", received.inner_text())[0]
    sign_out(page)

    # 3. The owning client opens the copy from the submission and prints it.
    sign_in(page, "demo_client", demo.password)
    page.goto(detail_url)
    page.get_by_role("link", name="Receipt copy").click()
    expect(page.get_by_role("heading", level=1, name="Receipt copy")).to_be_visible()
    received_samples = page.get_by_role("region", name="Received samples")
    for text in ("E2E-RC-1", lab_id, f"{lab_id}-02", "Broken or cracked", "Qualify", "4.2"):
        expect(received_samples).to_contain_text(text)
    expect(page.get_by_role("region", name="Still expected")).to_contain_text("E2E-RC-2")
    source = page.content()
    for hidden in (DISCREPANCY, DISPOSITION_NOTE, "E2E Courier", *custodian_names):
        assert hidden not in source, hidden
    page.add_init_script(PRINT_HOOK)
    page.reload()
    page.get_by_role("button", name="Print").click()
    expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
    page.emulate_media(media="print")
    expect(page.get_by_role("button", name="Print")).to_be_hidden()
    expect(page.get_by_text("Broken or cracked")).to_be_visible()
    page.pdf(path=tmp_path / "receipt-copy.pdf")
    page.emulate_media(media="screen")
    sign_out(page, "^demo_client")

    # 4. Another client is refused and learns nothing about either sample.
    from receipt.models import Client

    other = Client.objects.create(name="E2E Other Client", account_number="E2E-OTHER-1")
    make_user("e2e_other_client", demo.password, client=other)
    sign_in(page, "e2e_other_client", demo.password)
    response = page.goto(copy_url)
    assert response.status == 404
    for hidden in ("E2E-RC-1", "E2E-RC-2", lab_id, sub.number, "Broken or cracked"):
        assert hidden not in page.content(), hidden
    sign_out(page)

    # 5. The submitted custody sheet and the accepted declaration are unchanged.
    sign_in(page, "demo_client", demo.password)
    sheet_after = download_sheet(page, detail_url, tmp_path / "after.pdf")
    assert hashlib.sha256(sheet_after).digest() == hashlib.sha256(sheet_before).digest()
    assert SubmissionSnapshot.objects.get(submission=sub).data == declaration
    sign_out(page, "^demo_client")

    # 6. Staff correct an observation; the copy marks the corrected value.
    from receipt.models import Sample

    sample = Sample.objects.get(lab_id=lab_id)
    sign_in(page, "demo_custodian", demo.password)
    page.goto(reverse("receipt:sample-correct", args=[sample.pk, "observations"]))
    choose(field(page, "Custody seal"), "Broken or damaged")
    field(page, "Reason").fill(CORRECTION_REASON)
    page.get_by_role("button", name="Correct receipt observations").click()
    expect(page.get_by_text("Receipt correction recorded")).to_be_visible()
    sign_out(page)

    sign_in(page, "demo_client", demo.password)
    page.goto(copy_url)
    seal = page.get_by_text("Custody seal", exact=True).locator("xpath=following-sibling::dd")
    expect(seal).to_contain_text("Broken or damaged")
    expect(seal).to_contain_text("Corrected after receipt")
    expect(seal.locator("del")).to_have_text("Intact")
    expect(page.locator(".vr-history-item")).to_contain_text(
        f"E2E-RC-1 ({lab_id}) corrected by the laboratory"
    )
    assert CORRECTION_REASON not in page.content()
