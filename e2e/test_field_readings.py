"""A sampler records field readings and preservation steps offline and delivers them later."""

import json
from urllib.parse import parse_qs

import pytest
from conftest import Lab
from django.core.management import call_command
from django.urls import reverse
from helpers import field, pdf_text, pick
from playwright.sync_api import Page, Playwright, Route, expect
from test_field_collection import (
    open_planned_samples,
    save_collection_on_device,
    wait_for_local_collection_count,
)
from test_field_collection_recovery import open_collection

from analytical.models import Result
from commercial import field_readings
from commercial.models import FieldCollectionDelivery, Submission, SubmissionSample
from commercial.tests.reading_value_cases import READING_VALUE_CASES, expected_text
from core.models import AuditEvent

pytestmark = pytest.mark.django_db(transaction=True)


def enter_time(group, label, value):
    """Type a local time and leave the field, as the sampler does, so the form checks it."""
    control = field(group, label)
    control.fill(value)
    control.blur()


@pytest.fixture
def planned_sample(demo: Lab) -> SubmissionSample:
    call_command("seed_commercial_demo", verbosity=0)
    submission = Submission.objects.get(coc_reference="TC-COC-2026-0303")
    return submission.samples.get(client_sample_id="TC-OF001-PLAN")


def test_offline_readings_warn_print_and_reach_the_laboratory_after_reconnecting(
    page: Page, demo: Lab, planned_sample: SubmissionSample, live_server, tmp_path
):
    sample = planned_sample
    submission = sample.submission
    collect = reverse("field:collect-sample", args=[submission.pk, sample.pk])
    prepare = reverse("field:prepare-shipment", args=[submission.pk])
    results_before = Result.objects.count()
    context = page.context
    context.add_init_script("window.print = () => { document.body.dataset.printInvoked = 'yes'; }")

    open_planned_samples(page, demo)
    page.goto(prepare)
    page.get_by_role("button", name="Prepare shipment for offline use", exact=True).click()
    expect(page.get_by_text("Ready offline", exact=True)).to_be_visible()
    context.set_offline(True)
    page.wait_for_function("!navigator.onLine")
    page.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    dialog = page.get_by_role("dialog", name="Record collection")

    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    field(dialog, "Collection location").fill("Synthetic culvert by the north gate")
    dialog.get_by_text("Field readings and preservation (optional)", exact=True).click()

    ph = dialog.get_by_role("group", name="pH", exact=True)
    field(ph, "Value").fill("7.2500")
    enter_time(ph, "Time measured", "2025-01-15T08:55")
    field(ph, "Instrument").fill("Synthetic meter 14")
    expect(ph.get_by_role("status")).to_be_hidden()
    # Twenty minutes after collection: a warning, not a refusal.
    enter_time(ph, "Time measured", "2025-01-15T09:05")
    warning = ph.locator("[data-field-time-warning]")
    expect(warning).to_be_visible()
    # The sampler reads the sentence Django saves: conditional on the analysis it was for.
    ph_text = field_readings.warning_text("ph", 20 * 60, collection_type="grab")
    expect(warning).to_contain_text(ph_text, use_inner_text=True)

    temperature = dialog.get_by_role("group", name="Temperature", exact=True)
    field(temperature, "Value").fill("11.5")
    pick(field(temperature, "Unit"), "°C")
    enter_time(temperature, "Time measured", "2025-01-15T08:50")
    expect(temperature.locator("[data-field-time-warning]")).to_be_hidden()
    conductivity = dialog.get_by_role("group", name="Conductivity", exact=True)
    field(conductivity, "Value").fill("450")
    pick(field(conductivity, "Unit"), "µS/cm")
    # Table II sets no 15-minute step for conductivity.
    enter_time(conductivity, "Time measured", "2025-01-15T11:00")
    expect(conductivity.locator("[data-field-time-warning]")).to_be_hidden()

    preservation = dialog.get_by_role("group", name="Field preservation", exact=True)
    enter_time(preservation, "Time filtered", "2025-01-15T08:50")
    enter_time(preservation, "Time preservative added", "2025-01-15T09:10")
    field(preservation, "Preservative added").fill("HNO3 to pH < 2")
    expect(preservation.locator("[data-field-time-warning]").nth(0)).to_be_hidden()
    expect(preservation.locator("[data-field-time-warning]").nth(1)).to_contain_text(
        field_readings.warning_text("preservation", 25 * 60, collection_type="grab"),
        use_inner_text=True,
    )

    field(dialog, "Collector").fill("Synthetic sampler")
    save_collection_on_device(dialog)
    wait_for_local_collection_count(page, 1)
    dialog.get_by_role("button", name="Print saved collection", exact=True).press("Enter")
    expect(page.locator("body")).to_have_attribute("data-print-invoked", "yes")
    local_print = page.locator("[data-field-print-sheet] [data-field-print-field-data]")
    expect(local_print).to_contain_text("not laboratory results")
    expect(local_print.locator("[data-field-print-readings] tbody tr")).to_have_count(3)
    expect(local_print).to_contain_text("7.2500")
    expect(local_print).to_contain_text("Synthetic meter 14")
    expect(local_print).to_contain_text("HNO3 to pH < 2")
    expect(local_print).to_contain_text("pH was recorded 20 min after collection")
    sheet = tmp_path / "saved-field-readings.pdf"
    page.pdf(path=sheet)
    printed = "".join(pdf_text(sheet).split())
    assert "Fieldreadingsandpreservation" in printed and "7.2500" in printed
    assert not FieldCollectionDelivery.objects.exists()
    page.evaluate("window.dispatchEvent(new Event('afterprint'))")
    page.close()

    context.set_offline(False)
    reopened = context.new_page()
    reopened.goto(reverse("field:device"))
    saved = reopened.get_by_role("region", name="Saved collections")
    saved.get_by_text("View saved details", exact=True).click()
    expect(saved).to_contain_text("7.2500 pH units")
    expect(saved).to_contain_text("Synthetic meter 14")
    saved.get_by_role("link", name=sample.client_sample_id, exact=True).click()
    restored = reopened.get_by_role("dialog", name="Record collection")
    expect(field(restored.get_by_role("group", name="pH", exact=True), "Value")).to_have_value(
        "7.2500"
    )
    with reopened.expect_request(
        lambda request: request.method == "POST" and request.url.endswith(collect)
    ) as send:
        restored.get_by_role("button", name="Send saved collection", exact=True).click()
    payload = parse_qs(send.value.post_data)
    assert payload["reading_ph_value"] == ["7.2500"]
    assert payload["reading_temperature_unit"] == ["°C"]
    assert payload["preservation_added"] == ["HNO3 to pH < 2"]
    expect(reopened.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    wait_for_local_collection_count(reopened, 0)

    event = FieldCollectionDelivery.objects.get().event
    stored = event.after["field_data"]
    assert [(r["parameter"], r["value"], r["unit"]) for r in stored["readings"]] == [
        ("ph", "7.2500", "pH units"),
        ("temperature", "11.5", "°C"),
        ("conductivity", "450", "µS/cm"),
    ]
    assert stored["readings"][0]["measured_at"] == "2025-01-15T16:05:00+00:00"
    assert stored["preservation"]["preservative"] == "HNO3 to pH < 2"
    assert [w["step"] for w in stored["warnings"]] == ["ph", "preservation"]
    # Field data is not a laboratory result.
    assert Result.objects.count() == results_before
    assert AuditEvent.objects.filter(action="submission.sample_collected").count() == 1


BAD_READINGS = [
    ("conductivity", "-1e-400", "µS/cm", "digits 0-9 only"),
    ("ph", "7.12345678901", "pH units", "decimal places"),
    ("ph", "1e9999999999999999999999999999999999999", "pH units", "digits 0-9 only"),
    ("ph", "0e-999999999999999999999999999999999999", "pH units", "digits 0-9 only"),
    ("ph", "٧.٢٥", "pH units", "digits 0-9 only"),
    ("conductivity", "-1", "µS/cm", "cannot be negative"),
]


def test_readiness_refuses_the_values_the_server_refuses_and_keeps_exact_text(
    page: Page, demo: Lab, planned_sample: SubmissionSample
):
    sample = planned_sample
    open_planned_samples(page, demo)
    page.goto(reverse("field:collect-sample", args=[sample.submission_id, sample.pk]))
    form = page.locator("[data-field-collection] form")
    pick(field(form, "Collection time zone"), "America/Phoenix")
    field(form, "Collected at").fill("2025-01-15T08:45")
    form.get_by_text("Field readings and preservation (optional)", exact=True).click()
    ready = form.get_by_role("button", name="Mark ready to send", exact=True)
    for parameter, text, unit, problem in BAD_READINGS:
        label = next(p.label for p in field_readings.PARAMETERS if p.key == parameter)
        group = form.get_by_role("group", name=label, exact=True)
        field(group, "Value").fill(text)
        if parameter != "ph":
            pick(field(group, "Unit"), unit)
        enter_time(group, "Time measured", "2025-01-15T08:50")
        ready.click()
        expect(group).to_contain_text(problem)
        expect(field(group, "Value")).to_have_attribute("aria-invalid", "true")
        field(group, "Value").fill("")
        field(group, "Time measured").fill("")
        field(group, "Time measured").blur()
    # Ten decimal places are stored exactly, and a trailing-zero spelling is kept as typed.
    group = form.get_by_role("group", name="pH", exact=True)
    field(group, "Value").fill("7.10000000000")
    enter_time(group, "Time measured", "2025-01-15T08:50")
    ready.click()
    expect(page.get_by_text("Ready to send. Saved on this device.", exact=False)).to_be_visible()
    wait_for_local_collection_count(page, 1)
    saved = page.evaluate(
        """() => new Promise((resolve) => {
            const opening = indexedDB.open('vr-field-collections');
            opening.onsuccess = () => {
                const request = opening.result.transaction('drafts').objectStore('drafts').getAll();
                request.onsuccess = () => resolve(request.result[0].fields.reading_ph_value);
            };
        })"""
    )
    assert saved == "7.10000000000"


def test_recovery_splits_large_saved_batches_below_the_request_limit(
    page: Page, demo: Lab, planned_sample: SubmissionSample
):
    open_planned_samples(page, demo)
    page.goto(reverse("field:device"))
    scope = page.evaluate("document.querySelector('[data-field-recovery]').dataset.scope")
    emoji = "\U0001f600"  # four bytes in UTF-8, the widest a character can be

    def entry(index):
        fields = {
            "delivery_id": f"00000000-0000-4000-8000-{index:012d}",
            "expected_revision": "1",
            "time_zone": "America/Chicago",
            "collected_at": "2026-11-01 01:55",
            "collected_at_occurrence": "America/Chicago 2026-11-01T06:55:00+00:00",
            "collector_name": emoji * 160,
            "collection_location": emoji * 200,
            "preservation_filtered_at": "2026-11-01 01:05",
            "preservation_filtered_at_occurrence": "America/Chicago 2026-11-01T07:05:00+00:00",
            "preservation_added_at": "2026-11-01 01:05",
            "preservation_added_at_occurrence": "America/Chicago 2026-11-01T07:05:00+00:00",
            "preservation_added": emoji * 160,
        }
        for parameter in field_readings.PARAMETERS:
            key = f"reading_{parameter.key}"
            fields |= {
                f"{key}_value": "1234.5678",
                f"{key}_unit": parameter.units[0],
                f"{key}_measured_at": "2026-11-01 01:05",
                f"{key}_measured_at_occurrence": "America/Chicago 2026-11-01T07:05:00+00:00",
                f"{key}_instrument": emoji * 120,
            }
        return {
            "scope": scope,
            "submission_id": str(900000 + index),
            "sample_id": str(900000 + index),
            "fields": fields,
            "attempted": True,
            "optionalFields": [],
            "delivery_id": fields["delivery_id"],
            "expected_revision": "1",
            "version": f"seed-{index}",
        }

    rows = [entry(index) for index in range(1, 46)]
    page.evaluate(
        """(rows) => new Promise((resolve, reject) => {
            const opening = indexedDB.open('vr-field-collections');
            opening.onerror = () => reject(opening.error);
            opening.onsuccess = () => {
                const tx = opening.result.transaction('drafts', 'readwrite');
                rows.forEach((row) => tx.objectStore('drafts').put(row));
                tx.oncomplete = () => resolve();
            };
        })""",
        rows,
    )
    requests = []
    page.on(
        "response",
        lambda response: (
            requests.append(response)
            if response.url.endswith(reverse("field:collection-status"))
            else None
        ),
    )
    page.reload()
    expect(page.locator("[data-field-recovery-list] > li")).to_have_count(45, timeout=30_000)
    seen = set()
    assert len(requests) >= 2
    for response in requests:
        body = response.request.post_data_buffer
        assert len(body) <= 128 * 1024, len(body)
        assert response.status == 200
        seen |= {item["delivery_id"] for item in json.loads(body)["entries"]}
    assert {row["delivery_id"] for row in rows} <= seen


def test_the_offline_script_reads_reading_values_like_the_server(
    page: Page, demo: Lab, planned_sample: SubmissionSample
):
    """The table in commercial/tests/reading_value_cases.py is also run by the server tests."""
    open_planned_samples(page, demo)
    page.goto(reverse("field:device"))
    cases = [[text, key] for text, key, _ in READING_VALUE_CASES]
    outcomes = page.evaluate(
        "(cases) => cases.map(([text, key]) => window.vrFieldReadings.valueOutcome(text, key))",
        cases,
    )
    assert [[*case, outcome] for case, outcome in zip(cases, outcomes, strict=True)] == [
        list(row) for row in READING_VALUE_CASES
    ]
    # The preparation step itself: spaces and tabs only.
    typed = [" \t7\t ", "\u00a07\u00a0", "\ufeff", " \n "]
    assert page.evaluate("(texts) => texts.map(window.vrFieldReadings.prepared)", typed) == [
        "7",
        "\u00a07\u00a0",
        "\ufeff",
        "\n",
    ]
    # The server gives the same outcome for every row.
    for text, key, outcome in READING_VALUE_CASES:
        assert field_readings.value_outcome(text, key) == outcome


def type_into(control, text):
    """Enter text the way a sampler's paste or insertion does: one native insertion into the
    focused control, replacing what it held. The browser applies its own rules to it, so a
    control that shortened the text would show here."""
    control.click()
    control.page.keyboard.press("ControlOrMeta+A")
    if text:
        control.page.keyboard.insert_text(text)
    else:
        control.page.keyboard.press("Delete")
    expect(control).to_have_value(text)  # nothing was shortened, trimmed or rewritten


def _saved_row(page: Page):
    return page.evaluate(
        """() => new Promise((resolve, reject) => {
            const opening = indexedDB.open('vr-field-collections');
            opening.onerror = () => reject(opening.error);
            opening.onsuccess = () => {
                const request = opening.result.transaction('drafts').objectStore('drafts').getAll();
                request.onsuccess = () => {
                    const row = request.result[0];
                    resolve(row ? { version: row.version, fields: row.fields } : null);
                };
            };
        })"""
    )


def test_the_offline_form_handles_every_typed_value_as_the_server_form_does(
    page: Page, demo: Lab, planned_sample: SubmissionSample
):
    """Each table row is typed into the real control and the collection is marked ready. The
    outcome is the one the server form gives for the same text: a reading saved with this exact
    text, no reading at all, or the inline error. Line breaks cannot be held by a text control,
    so those rows are covered by the script-level table above."""
    sample = planned_sample
    open_planned_samples(page, demo)
    page.goto(reverse("field:collect-sample", args=[sample.submission_id, sample.pk]))
    form = page.locator("[data-field-collection] form")
    pick(field(form, "Collection time zone"), "America/Phoenix")
    field(form, "Collected at").fill("2025-01-15T08:45")
    form.get_by_text("Field readings and preservation (optional)", exact=True).click()
    ready = form.get_by_role("button", name="Mark ready to send", exact=True)
    chosen_units = set()
    previous = _saved_row(page)
    for typed, key, outcome in READING_VALUE_CASES:
        if "\n" in typed or "\r" in typed:
            continue
        parameter = field_readings.BY_KEY[key]
        group = form.get_by_role("group", name=parameter.label, exact=True)
        if len(parameter.units) > 1 and key not in chosen_units:
            pick(field(group, "Unit"), parameter.units[0])
            chosen_units.add(key)
        value = field(group, "Value")
        type_into(value, typed)
        # A time makes the reading one the sampler meant to record, as in the server table.
        enter_time(group, "Time measured", "" if outcome == "none" else "2025-01-15T08:50")
        ready.click()
        context = f"{typed!r} as {key}"
        if outcome in ("saved", "none"):
            name = f"reading_{key}_value"
            # A save that changes nothing writes nothing, so wait for the saved fields to be the
            # ones this row should leave, not for a new version.
            for _ in range(100):
                row = _saved_row(page)
                if row and row["fields"].get(name) == (
                    expected_text(typed) if outcome == "saved" else None
                ):
                    break
                page.wait_for_timeout(100)
            else:
                raise AssertionError(f"{context} was not saved ready: {row and row['fields']}")
            previous = row
            expect(value).not_to_have_attribute("aria-invalid", "true")
        else:
            problem = field_readings.value_problem(typed.strip(" \t"), key)
            assert problem and problem[0] == outcome
            expect(value, context).to_have_attribute("aria-invalid", "true")
            expect(group, context).to_contain_text(problem[1])
            after = _saved_row(page)
            assert (after or {}).get("version") == (previous or {}).get("version"), context
        # Leave the control empty for the next row.
        value.fill("")
        enter_time(group, "Time measured", "")


def test_a_heavily_padded_value_is_saved_prepared_and_recovered_with_a_small_request(
    page: Page, playwright: Playwright, demo: Lab, planned_sample: SubmissionSample
):
    sample = planned_sample
    collect_url = reverse("field:collect-sample", args=[sample.submission_id, sample.pk])
    status_url = reverse("field:collection-status")

    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    dialog.get_by_text("Field readings and preservation (optional)", exact=True).click()
    group = dialog.get_by_role("group", name="pH", exact=True)
    value = field(group, "Value")
    assert value.get_attribute("maxlength") is None  # a browser must never shorten the text
    enter_time(group, "Time measured", "2025-01-15T08:50")
    delivery_id = dialog.locator('input[name="delivery_id"]').input_value()
    ready = dialog.get_by_role("button", name="Mark ready to send", exact=True)

    # The reviewed case: 77 spaces then 7.25 in one insertion keeps every character in the
    # control, and is the value 7.25 once the padding is removed. Padding of any length is.
    page.context.set_offline(True)
    type_into(value, " " * 77 + "7.25")
    ready.click()
    wait_for_local_collection_count(page, 1)
    assert _saved_row(page)["fields"]["reading_ph_value"] == "7.25"
    expect(value).not_to_have_attribute("aria-invalid", "true")

    # A prepared value one character over its limit is refused, and the saved copy stays as it was.
    type_into(value, " " * 300 + "7." + "0" * 39 + " " * 300)
    ready.click()
    expect(value).to_have_attribute("aria-invalid", "true")
    expect(group).to_contain_text("Value must be at most 40 characters.")
    assert _saved_row(page)["fields"]["reading_ph_value"] == "7.25"

    # Heavy padding around a valid value: the draft, the print and the delivery hold 7.25 alone.
    heavy = " " * 5000 + "7.25" + " " * 5000
    type_into(value, heavy)
    ready.click()
    expect(value).not_to_have_attribute("aria-invalid", "true")
    page.wait_for_timeout(500)
    row = _saved_row(page)
    assert row["fields"]["reading_ph_value"] == "7.25"
    assert len(json.dumps(row["fields"])) < 4096
    page.context.set_offline(False)

    # Delivery whose confirmation is lost: the server records it, the browser never hears.
    server = playwright.request.new_context(storage_state=page.context.storage_state())
    sent = []

    def lose_confirmation(route: Route):
        response = server.fetch(route.request, max_redirects=0)
        sent.append((route.request.post_data, response.status))
        route.abort()

    try:
        page.route(f"**{collect_url}", lose_confirmation, times=1)
        dialog.get_by_role("button", name="Send saved collection", exact=True).click()
        page.wait_for_function("true")
        for _ in range(100):
            if sent:
                break
            page.wait_for_timeout(100)
    finally:
        server.dispose()
    [(payload, status)] = sent
    assert status == 204
    assert parse_qs(payload)["reading_ph_value"] == ["7.25"]  # the delivery carries prepared text
    page.close()

    reopened = page.context.new_page()
    with reopened.expect_response(lambda response: response.url.endswith(status_url)) as check:
        reopened.goto(reverse("field:device"))
    request = check.value.request
    [entry] = request.post_data_json["entries"]
    assert entry["delivery_id"] == delivery_id
    assert entry["fields"]["reading_ph_value"] == "7.25"
    assert len(request.post_data_buffer) < 4096
    assert [item["state"] for item in check.value.json()["entries"]] == ["recorded"]
    wait_for_local_collection_count(reopened, 0)
    stored = FieldCollectionDelivery.objects.get().event.after["field_data"]
    assert stored["readings"][0]["value"] == "7.25"


@pytest.mark.parametrize(
    "padded", [" " * 77 + "7.25", " " * 500 + "7.25" + " " * 500], ids=["reviewed-case", "heavy"]
)
def test_the_connected_dialog_accepts_padding_and_refuses_an_overlong_prepared_value(
    page: Page, demo: Lab, planned_sample: SubmissionSample, padded
):
    """The third path: Record collection posts straight to the server, with the value prepared."""
    sample = planned_sample
    collect_url = reverse("field:collect-sample", args=[sample.submission_id, sample.pk])

    open_planned_samples(page, demo)
    dialog = open_collection(page, sample)
    pick(field(dialog, "Collection time zone"), "America/Phoenix")
    field(dialog, "Collected at").fill("2025-01-15T08:45")
    field(dialog, "Collector").fill("E2E Sampler")
    field(dialog, "Collection location").fill("Synthetic creek outfall 001")
    dialog.get_by_text("Field readings and preservation (optional)", exact=True).click()
    group = dialog.get_by_role("group", name="pH", exact=True)
    value = field(group, "Value")
    enter_time(group, "Time measured", "2025-01-15T08:50")
    record = dialog.get_by_role("button", name="Record collection", exact=True)

    # 41 characters once the padding is gone: refused by the server's rule, nothing recorded.
    type_into(value, " " * 300 + "7." + "0" * 39 + " " * 300)
    record.click()
    expect(group).to_contain_text("at most 40 characters")
    assert not FieldCollectionDelivery.objects.exists()

    # With only padding around a valid value the same dialog records the prepared text.
    type_into(value, padded)
    with page.expect_request(lambda request: request.url.endswith(collect_url)) as sent:
        record.click()
    assert len(sent.value.post_data_buffer) < 8192
    expect(page.get_by_text("Collection recorded.", exact=True)).to_be_visible()
    assert parse_qs(sent.value.post_data)["reading_ph_value"] == ["7.25"]
    stored = FieldCollectionDelivery.objects.get().event.after["field_data"]
    assert stored["readings"][0]["value"] == "7.25"


def _reading_row(value):
    return {
        "parameter": "ph",
        "value": value,
        "unit": "pH units",
        "measured_at": "2025-01-15T15:50:00+00:00",
        "instrument": "",
    }
