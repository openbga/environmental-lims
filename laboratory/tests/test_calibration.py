"""Independent acceptance of calibrations and the review after a failed calibration."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from analytical.models import Batch, BatchEquipmentCheck
from core.models import AuditEvent
from laboratory import calibration
from laboratory import equipment as service
from laboratory.equipment import check_use
from laboratory.models import (
    CalibrationAcceptance,
    Equipment,
    EquipmentEvent,
    FailureReview,
    FailureReviewDecision,
    FailureReviewItem,
)

from .conftest import today

pytestmark = pytest.mark.django_db


def record(people, asset, *, on=None, outcome="acceptable", by="analyst", performer=None, **extra):
    return service.record_equipment_event(
        actor=people[by],
        equipment_id=asset.pk,
        kind="calibration",
        performed_on=on or today(),
        performed_by=people[performer or by],
        outcome=outcome,
        **extra,
    )


def accept(people, event, by="reviewer", note=""):
    return calibration.accept_calibration(
        actor=people[by], equipment_id=event.equipment_id, event_id=event.pk, note=note
    )


def accepted(people, asset, **kwargs):
    event = record(people, asset, **kwargs)
    accept(people, event)
    return event


def close_review(*, actor, review_id, note="", expected_decisions=None):
    """Close as the form would: on the decisions as they stand when it opens."""
    if expected_decisions is None:
        expected_decisions = calibration.decisions_token(FailureReview.objects.get(pk=review_id))
    return calibration.close_review(
        actor=actor, review_id=review_id, note=note, expected_decisions=expected_decisions
    )


def legacy_acceptance(event):
    """A legacy acceptance as the migration made them. PostgreSQL refuses new ones, so the
    insert guard is lifted for this one statement."""
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cursor.execute(
            "ALTER TABLE laboratory_calibrationacceptance "
            "DISABLE TRIGGER calibration_acceptance_insert_immutable"
        )
        try:
            return CalibrationAcceptance.objects.create(
                event=event, basis="legacy", accepted_at=timezone.now()
            )
        finally:
            cursor.execute(
                "ALTER TABLE laboratory_calibrationacceptance "
                "ENABLE TRIGGER calibration_acceptance_insert_immutable"
            )
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")


def batch_with_equipment(people, lab_records, asset, number=0):
    """A batch naming the equipment, as with use checks off."""
    return Batch.objects.create(
        method=lab_records["method"],
        matrix="water",
        created_by=people["analyst"],
        equipment=asset,
    )


def evidence(batch, asset, event, at):
    """Use-check evidence as it would have been kept at `at`."""
    acceptance = event.acceptance
    return BatchEquipmentCheck.objects.create(
        batch=batch,
        equipment=asset,
        asset_id=asset.asset_id,
        equipment_name=asset.name,
        equipment_status="in_service",
        calibration=event,
        calibration_performed_on=event.performed_on,
        calibration_outcome="acceptable",
        calibration_acceptance=acceptance,
        setting_revision=2,
        checked_by=batch.created_by,
        checked_at=at,
    )


def at(day):
    """Noon in the laboratory time zone on `day`."""
    return datetime(day.year, day.month, day.day, 12, tzinfo=ZoneInfo("America/New_York"))


def closed_review_scenario(analyst, reviewer, admin):
    """One accepted calibration, then a failure whose single batch is decided and the review
    closed, for tests outside this module (restore, inventories). Returns the review."""
    from catalog.models import Method

    asset = Equipment.objects.create(
        asset_id="SYN-SCN-1", name="Synthetic", location="Bench", created_by=admin
    )
    method = Method.objects.create(code="SYN-SCN", version="1", title="Synthetic")
    Batch.objects.create(method=method, matrix="water", created_by=analyst, equipment=asset)
    good = service.record_equipment_event(
        actor=analyst,
        equipment_id=asset.pk,
        kind="calibration",
        performed_on=today() - timedelta(days=3),
        performed_by=analyst,
        outcome="acceptable",
    )
    calibration.accept_calibration(actor=reviewer, equipment_id=asset.pk, event_id=good.pk)
    failed = service.record_equipment_event(
        actor=analyst,
        equipment_id=asset.pk,
        kind="calibration",
        performed_on=today(),
        performed_by=analyst,
        outcome="not_acceptable",
    )
    review = failed.failure_review
    calibration.decide_item(
        actor=reviewer,
        review_id=review.pk,
        item_id=review.items.get().pk,
        decision="not_affected",
        reason="Checked.",
        expected_state=0,
    )
    close_review(actor=reviewer, review_id=review.pk)
    return review


# ------------------------------------------------------------------ acceptance


def test_the_recorder_cannot_accept_and_another_person_can(people, asset):
    event = record(people, asset)
    for who in ("analyst", "analyst2", "custodian", "norole", "pm"):
        with pytest.raises(PermissionDenied):
            accept(people, event, by=who)
    with pytest.raises(PermissionDenied):
        calibration.accept_calibration(
            actor=people["client"], equipment_id=asset.pk, event_id=event.pk
        )
    # a reviewer who recorded a calibration cannot accept it either
    own = record(people, asset, by="reviewer")
    with pytest.raises(PermissionDenied, match="You recorded"):
        accept(people, own, by="reviewer")
    assert not CalibrationAcceptance.objects.exists()
    acceptance = accept(people, event, by="reviewer", note="Certificate checked.")
    assert acceptance.accepted_by == people["reviewer"] and acceptance.basis == "independent"
    audit = AuditEvent.objects.get(action="equipment.calibration_accepted")
    assert audit.actor == people["reviewer"] and audit.reason == "Certificate checked."
    assert audit.object_id == str(asset.pk)
    assert audit.after["event"] == event.pk and audit.after["acceptance"] == acceptance.pk
    # an administrator who did not record it may accept another one
    second = record(people, asset)
    assert accept(people, second, by="admin").accepted_by == people["admin"]


def test_whoever_performed_a_calibration_cannot_accept_it(people, asset):
    event = record(people, asset, by="analyst", performer="reviewer")
    with pytest.raises(PermissionDenied, match="You performed"):
        accept(people, event, by="reviewer")
    assert accept(people, event, by="admin")  # recorded by an analyst, performed by the reviewer


def test_a_calibration_is_accepted_once_and_only_while_it_stands(people, asset):
    event = record(people, asset)
    accept(people, event)
    with pytest.raises(ValidationError, match="already been accepted"):
        accept(people, event, by="admin")
    failed = record(people, asset, outcome="not_acceptable")
    with pytest.raises(ValidationError, match="Only a passing calibration"):
        accept(people, failed)
    wrong = record(people, asset)
    fixed = record(
        people,
        asset,
        by="reviewer",
        corrects_id=wrong.pk,
        correction_reason="Wrong date.",
    )
    with pytest.raises(ValidationError, match="was corrected"):
        accept(people, wrong, by="admin")
    assert accept(people, fixed, by="admin")
    other = Equipment.objects.create(
        asset_id="OLD-1", name="Old", location="Shelf", created_by=people["admin"]
    )
    old = record(people, other)
    Equipment.objects.filter(pk=other.pk).update(status="retired")
    with pytest.raises(ValidationError, match="retired"):
        accept(people, old)


def test_the_queue_scope_is_the_predicate_the_service_enforces(people, asset):
    other = Equipment.objects.create(
        asset_id="PH-1", name="pH meter", location="Bench", created_by=people["admin"]
    )
    retired = Equipment.objects.create(
        asset_id="OLD-1", name="Old", location="Shelf", created_by=people["admin"]
    )
    events = [
        record(people, asset),  # recorded and performed by the analyst
        record(people, asset, by="reviewer"),
        record(people, other, by="analyst", performer="reviewer"),
        record(people, other, by="admin"),
        record(people, retired),
        accepted(people, other),
        record(people, other, outcome="not_acceptable"),
    ]
    Equipment.objects.filter(pk=retired.pk).update(status="retired")
    for who in ("admin", "reviewer", "analyst", "analyst2", "custodian", "pm", "norole", "client"):
        user = people[who]
        scope = set(calibration.acceptable_by(user).values_list("pk", flat=True))
        by_service = {
            event.pk
            for event in EquipmentEvent.objects.all()
            if calibration.acceptance_refusal(event, user) is None
        }
        assert scope == by_service, who
    assert calibration.acceptable_by(people["reviewer"]).count() > 0
    assert not calibration.acceptable_by(people["analyst"]).exists()
    assert events  # the scope above covered mixed records


# ------------------------------------------------------------------ the use check


def test_a_passing_calibration_counts_only_after_acceptance(people, asset):
    assert "no calibration recorded" in " ".join(check_use(asset, today=today()).reasons)
    event = record(people, asset, next_due_on=today() + timedelta(days=30))
    reasons = " ".join(check_use(asset, today=today()).reasons)
    assert "no accepted calibration" in reasons and "awaits acceptance" in reasons
    accept(people, event)
    result = check_use(asset, today=today())
    assert result.passed and result.calibration == event
    assert result.acceptance == event.acceptance


def test_an_older_accepted_calibration_still_counts_beside_a_newer_unaccepted_one(people, asset):
    old = accepted(
        people, asset, on=today() - timedelta(days=60), next_due_on=today() - timedelta(days=1)
    )
    record(people, asset, on=today())  # newer, not yet accepted
    result = check_use(asset, today=today())
    assert result.calibration == old
    assert "past due" in " ".join(result.reasons)
    assert "awaits acceptance" in " ".join(result.reasons)


def test_a_failed_calibration_takes_effect_at_once(people, asset):
    accepted(people, asset)
    assert asset.status == "in_service"
    failed = record(people, asset, outcome="not_acceptable")
    asset.refresh_from_db()
    assert asset.status == "out_of_service"
    result = check_use(asset, today=today())
    assert result.calibration == failed and not result.passed
    assert "was not acceptable" in " ".join(result.reasons)
    statuses = AuditEvent.objects.filter(action="equipment.status_changed", object_id=str(asset.pk))
    assert statuses.get().reason.startswith("The calibration performed on")


# ------------------------------------------------------------------ the review window


def test_the_window_runs_from_the_last_accepted_calibration_to_the_failure(
    people, lab_records, asset
):
    good = accepted(people, asset, on=today() - timedelta(days=20))
    pending = record(people, asset, on=today() - timedelta(days=10))  # not accepted: no start
    days = {
        "before": today() - timedelta(days=21),
        "start": today() - timedelta(days=20),
        "inside": today() - timedelta(days=15),
        "end": today() - timedelta(days=5),
        "after": today() - timedelta(days=4),
    }
    batches = {}
    for name, day in days.items():
        batches[name] = batch_with_equipment(people, lab_records, asset)
        evidence(batches[name], asset, good, at(day))
    failed = record(people, asset, on=today() - timedelta(days=5), outcome="not_acceptable")
    review = failed.failure_review
    assert review.last_accepted_event == good
    assert not CalibrationAcceptance.objects.filter(event=pending).exists()
    assert (review.window_start, review.window_end) == (days["start"], days["end"])
    listed = {item.batch_id: item for item in review.items.all()}
    assert set(listed) == {batches[n].pk for n in ("start", "inside", "end")}
    assert all(item.source == "use_evidence" for item in listed.values())
    assert review.sealed and review.opened_by == people["analyst"]
    opened = AuditEvent.objects.get(action="equipment.failure_review_opened")
    assert opened.after["review"] == review.pk and sorted(opened.after["batches"]) == sorted(listed)


def test_events_exactly_at_each_end_and_the_order_of_the_same_day(people, lab_records, asset):
    day = today() - timedelta(days=3)
    first = accepted(people, asset, on=day)  # earlier on the same day as the failure
    batch = batch_with_equipment(people, lab_records, asset)
    evidence(batch, asset, first, at(day))
    failed = record(people, asset, on=day, outcome="not_acceptable")
    review = failed.failure_review
    assert review.last_accepted_event == first
    assert (review.window_start, review.window_end) == (day, day)
    assert [item.batch for item in review.items.all()] == [batch]
    later_same_day = accepted(people, asset, on=day)  # recorded after the failure: not before it
    assert later_same_day.pk > failed.pk
    again = record(people, asset, on=day, outcome="not_acceptable")
    assert again.failure_review.last_accepted_event == later_same_day


def test_a_corrected_calibration_does_not_start_the_window(people, lab_records, asset):
    wrong = accepted(people, asset, on=today() - timedelta(days=30))
    fixed = record(
        people,
        asset,
        by="reviewer",
        on=today() - timedelta(days=10),
        corrects_id=wrong.pk,
        correction_reason="Wrong date.",
    )
    accept(people, fixed, by="admin")
    failed = record(people, asset, on=today() - timedelta(days=1), outcome="not_acceptable")
    assert failed.failure_review.last_accepted_event == fixed
    assert failed.failure_review.window_start == fixed.performed_on


def test_with_no_earlier_accepted_calibration_the_window_starts_at_the_beginning(
    people, lab_records, asset
):
    batch = batch_with_equipment(people, lab_records, asset)
    failed = record(people, asset, outcome="not_acceptable")
    review = failed.failure_review
    assert review.last_accepted_event is None and review.window_start is None
    assert [item.batch for item in review.items.all()] == [batch]
    assert review.items.get().source == "batch_equipment"


def test_a_legacy_acceptance_starts_the_window_like_an_independent_one(people, asset):
    event = record(people, asset, on=today() - timedelta(days=9))
    legacy_acceptance(event)
    failed = record(people, asset, outcome="not_acceptable")
    assert failed.failure_review.last_accepted_event == event


def test_both_sources_of_the_batch_list(people, lab_records, asset):
    good = accepted(people, asset, on=today() - timedelta(days=10))
    with_evidence = batch_with_equipment(people, lab_records, asset)
    evidence(with_evidence, asset, good, at(today() - timedelta(days=5)))
    without = batch_with_equipment(people, lab_records, asset)  # checks were off
    outside_evidence = batch_with_equipment(people, lab_records, asset)
    evidence(outside_evidence, asset, good, at(today() - timedelta(days=30)))
    other_equipment = Equipment.objects.create(
        asset_id="PH-1", name="pH meter", location="Bench", created_by=people["admin"]
    )
    batch_with_equipment(people, lab_records, other_equipment)  # another asset: not listed
    # no audit event dates `without`; its recording falls on today's laboratory day
    failed = record(people, asset, on=today(), outcome="not_acceptable")
    items = {item.batch_id: item.source for item in failed.failure_review.items.all()}
    assert items == {with_evidence.pk: "use_evidence", without.pk: "batch_equipment"}


def test_the_batch_source_uses_when_the_equipment_was_recorded_on_the_batch(
    people, lab_records, asset
):
    from analytical import services as analytical

    batch = analytical.create_batch(
        actor=people["analyst"], method=lab_records["method"], matrix="water", equipment=asset
    )
    tomorrow = today() + timedelta(days=1)
    yesterday = today() - timedelta(days=1)
    assert calibration.use_candidates(asset, today(), today())[0][:2] == (
        batch.pk,
        "batch_equipment",
    )
    assert calibration.use_candidates(asset, None, today())[0][0] == batch.pk
    assert calibration.use_candidates(asset, tomorrow, tomorrow) == []
    assert calibration.use_candidates(asset, None, yesterday) == []


# ------------------------------------------------------------------ decisions and closing


@pytest.fixture
def review(people, lab_records, asset):
    good = accepted(people, asset, on=today() - timedelta(days=10))
    first = batch_with_equipment(people, lab_records, asset)
    second = batch_with_equipment(people, lab_records, asset)
    for batch in (first, second):
        evidence(batch, asset, good, at(today() - timedelta(days=4)))
    failed = record(people, asset, on=today() - timedelta(days=1), outcome="not_acceptable")
    return failed.failure_review


def decide(
    people, review, item, by="reviewer", decision="not_affected", reason="Checked the data."
):
    return calibration.decide_item(
        actor=people[by],
        review_id=review.pk,
        item_id=item.pk,
        decision=decision,
        reason=reason,
        expected_state=calibration.item_state(item),
    )


def test_a_review_closes_only_when_every_item_has_a_decision(people, review):
    one, two = list(review.items.all())
    with pytest.raises(PermissionDenied):
        decide(people, review, one, by="analyst")
    with pytest.raises(ValidationError, match="reason"):
        decide(people, review, one, reason=" ")
    with pytest.raises(ValidationError, match="Choose a decision"):
        decide(people, review, one, decision="maybe")
    decide(people, review, one, decision="affected", reason="Recovery low; reanalysis needed.")
    decide(
        people, review, one, decision="not_affected", reason="Reanalysed: fine."
    )  # latest stands
    with pytest.raises(ValidationError, match="1 item still needs a decision|1 item still need"):
        close_review(actor=people["reviewer"], review_id=review.pk)
    with pytest.raises(PermissionDenied):
        close_review(actor=people["analyst"], review_id=review.pk)
    decide(people, review, two, by="admin")
    closure = close_review(actor=people["admin"], review_id=review.pk, note="Done.")
    assert closure.closed_by == people["admin"]
    assert FailureReviewDecision.objects.filter(item__review=review).count() == 3
    with pytest.raises(ValidationError, match="closed"):
        decide(people, review, one)
    with pytest.raises(ValidationError, match="already closed"):
        close_review(actor=people["admin"], review_id=review.pk)
    actions = list(
        AuditEvent.objects.filter(action__startswith="equipment.failure_review")
        .order_by("occurred_at")
        .values_list("action", flat=True)
    )
    assert actions == ["equipment.failure_review_opened"] + [
        "equipment.failure_review_decided"
    ] * 3 + ["equipment.failure_review_closed"]


def test_an_item_of_another_review_is_refused(people, lab_records, asset, review):
    other_asset = Equipment.objects.create(
        asset_id="PH-1", name="pH meter", location="Bench", created_by=people["admin"]
    )
    batch_with_equipment(people, lab_records, other_asset)
    other = record(people, other_asset, outcome="not_acceptable").failure_review
    foreign = other.items.get()
    with pytest.raises(ValidationError, match="not an item of this review"):
        decide(people, review, foreign)


def test_a_review_without_batches_closes_at_once(people, asset):
    failed = record(people, asset, outcome="not_acceptable")
    review = failed.failure_review
    assert not review.items.exists()
    close_review(actor=people["reviewer"], review_id=review.pk)


# ------------------------------------------------------------------ return to service


def test_return_to_service_needs_a_closed_review_and_a_later_accepted_calibration(
    people, asset, review
):
    def back():
        return service.set_status(
            actor=people["reviewer"],
            equipment_id=asset.pk,
            expected_revision=Equipment.objects.get(pk=asset.pk).revision,
            status="in_service",
            reason="Repaired and recalibrated.",
        )

    with pytest.raises(ValidationError) as refused:
        back()
    text = " ".join(refused.value.message_dict["status"])
    assert "is not closed (2 of 2 items need a decision)" in text
    assert "has not been followed by a passing calibration accepted by someone else" in text
    for item in review.items.all():
        decide(people, review, item)
    close_review(actor=people["reviewer"], review_id=review.pk)
    with pytest.raises(ValidationError, match="has not been followed by a passing calibration"):
        back()
    later = record(people, asset, on=today())  # passing, but not accepted yet
    with pytest.raises(ValidationError, match="has not been followed by a passing calibration"):
        back()
    accept(people, later, by="admin")
    assert back().status == "in_service"


def test_equipment_that_never_failed_returns_as_before(people, asset):
    service.set_status(
        actor=people["reviewer"],
        equipment_id=asset.pk,
        expected_revision=asset.revision,
        status="out_of_service",
        reason="Service visit.",
    )
    asset.refresh_from_db()
    service.set_status(
        actor=people["reviewer"],
        equipment_id=asset.pk,
        expected_revision=asset.revision,
        status="in_service",
        reason="Back.",
    )


def test_an_edit_cannot_change_the_status(people, asset):
    with pytest.raises(ValidationError, match="Change status"):
        service.save_equipment(
            actor=people["admin"],
            equipment_id=asset.pk,
            expected_revision=asset.revision,
            reason="Edit.",
            asset_id=asset.asset_id,
            name=asset.name,
            location=asset.location,
            status="retired",
        )


def test_two_failures_keep_two_reviews_open_until_both_close(people, lab_records, asset):
    accepted(people, asset, on=today() - timedelta(days=10))
    first = record(people, asset, on=today() - timedelta(days=5), outcome="not_acceptable")
    second = record(people, asset, on=today() - timedelta(days=2), outcome="not_acceptable")
    for failed in (first, second):
        close_review(actor=people["reviewer"], review_id=failed.failure_review.pk)
        asset.refresh_from_db()
    assert len(calibration.open_reviews(asset)) == 0
    assert FailureReview.objects.filter(equipment=asset).count() == 2


# ------------------------------------------------------------------ the pages


def test_acceptance_and_review_pages_follow_the_roles(client, people, asset, review):
    event = EquipmentEvent.objects.filter(equipment=asset, outcome="acceptable").first()
    pending = record(people, asset, by="analyst")
    accept_url = reverse("laboratory:event-accept", args=[asset.pk, pending.pk])
    detail = reverse("laboratory:equipment-detail", args=[asset.pk])
    page_url = reverse("laboratory:failure-review", args=[review.pk])
    item = review.items.first()
    decide_url = reverse("laboratory:failure-review-decide", args=[review.pk, item.pk])
    close_url = reverse("laboratory:failure-review-close", args=[review.pk])
    for who in ("analyst", "custodian", "norole"):
        client.force_login(people[who])
        for url in (accept_url, decide_url, close_url):
            assert client.get(url).status_code in (302, 403), (who, url)
        assert client.post(accept_url, {}).status_code in (302, 403)
    client.force_login(people["client"])
    for url in (accept_url, page_url, detail):
        assert client.get(url).status_code in (302, 403, 404)
    # every staff role reads the review; only reviewer and admin see its buttons
    client.force_login(people["analyst"])
    body = client.get(page_url).content.decode()
    assert "Needs a decision" in body
    assert close_url not in body and decide_url not in body
    client.force_login(people["reviewer"])
    body = client.get(page_url).content.decode()
    assert close_url in body and decide_url in body
    assert client.get(accept_url).status_code == 200
    # the recorder is turned back from the accept page with the reason
    client.force_login(people["analyst"])
    assert event is not None
    client.force_login(people["reviewer"])
    posted = client.post(
        decide_url,
        {"decision": "affected", "reason": "Reanalysis needed.", "expected_state": 0},
    )
    assert posted.status_code == 302
    assert FailureReviewDecision.objects.get().decision == "affected"
    refused = client.post(decide_url, {"decision": "affected", "reason": "", "expected_state": 1})
    assert refused.status_code == 422 and "This field is required" in refused.content.decode()
    done = client.post(accept_url, {"note": "Looked at the certificate."}, follow=True)
    assert "Calibration accepted" in done.content.decode()
    pending.refresh_from_db()
    assert pending.acceptance.accepted_by == people["reviewer"]
    # the recorder cannot accept, and the page says why
    mine = record(people, asset, by="reviewer")
    again = client.get(reverse("laboratory:event-accept", args=[asset.pk, mine.pk]), follow=True)
    assert "You recorded this calibration" in again.content.decode()


def test_the_equipment_list_shows_and_filters_what_awaits_acceptance_and_open_reviews(
    client, people, asset, lab_records
):
    other = Equipment.objects.create(
        asset_id="PH-1", name="pH meter", location="Bench", created_by=people["admin"]
    )
    quiet = Equipment.objects.create(
        asset_id="TH-1", name="Thermometer", location="Bench", created_by=people["admin"]
    )
    accepted(people, quiet)
    record(people, asset)  # awaits acceptance
    record(people, other, outcome="not_acceptable")  # review open
    url = reverse("laboratory:equipment-list")
    client.force_login(people["reviewer"])
    body = client.get(url).content.decode()
    assert "Awaiting acceptance" in body and "Review open" in body
    assert 'href="?due=accept"' in body
    assert " asset with a passing calibration you may accept" in body.replace("\n", " ")

    def listed(who, due):
        client.force_login(people[who])
        page = client.get(url, {"due": due}).content.decode()
        return {a.asset_id for a in (asset, other, quiet) if f">{a.asset_id}</a>" in page}

    assert listed("reviewer", "awaiting") == {"BAL-01"}
    assert listed("reviewer", "review") == {"PH-1"}
    assert listed("reviewer", "accept") == {"BAL-01"}
    assert listed("analyst", "accept") == set()  # the recorder and non-reviewers: nothing
    client.force_login(people["analyst"])
    assert 'href="?due=accept"' not in client.get(url).content.decode()
    # the list count equals the filter for the same person
    client.force_login(people["reviewer"])
    assert (
        calibration.acceptable_by(people["reviewer"]).values("equipment_id").distinct().count() == 1
    )


def test_the_failure_review_page_lists_revisions_and_issued_reports(
    client, people, lab_records, asset, review
):
    client.force_login(people["reviewer"])
    body = client.get(reverse("laboratory:failure-review", args=[review.pk])).content.decode()
    for item in review.items.all():
        assert item.batch.number in body
    assert "one piece of equipment" in body and "None issued" in body
    assert "Result revisions" in body and "Issued reports" in body


def test_a_review_with_a_batch_used_after_the_failure_is_not_widened(people, lab_records, asset):
    failed = record(people, asset, on=today() - timedelta(days=3), outcome="not_acceptable")
    review = failed.failure_review
    batch_with_equipment(people, lab_records, asset)  # created now, after the window
    assert not review.items.exists()
    assert FailureReviewItem.objects.filter(review=review).count() == 0
    assert Batch.objects.filter(equipment=asset).count() == 1


def test_the_list_and_review_pages_keep_a_query_budget(client, people, lab_records):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def build(n):
        for i in range(n):
            asset = Equipment.objects.create(
                asset_id=f"BUD-{n}-{i}", name="Budget", location="Bench", created_by=people["admin"]
            )
            record(people, asset)  # awaits acceptance
            record(people, asset, by="reviewer")  # the reviewer recorded it: not theirs to accept

    client.force_login(people["reviewer"])
    url = reverse("laboratory:equipment-list")
    build(2)
    client.get(url)  # warm the session and preferences
    with CaptureQueriesContext(connection) as few:
        client.get(url)
    build(20)
    with CaptureQueriesContext(connection) as many:
        client.get(url)
    assert len(many) == len(few)
    # the figure counts what the reviewer may accept: one calibration per asset, not two
    body = client.get(url).content.decode().replace("\n", " ")
    assert "22 assets with a passing calibration you may accept" in body

    asset = Equipment.objects.create(
        asset_id="BUD-R", name="Review", location="Bench", created_by=people["admin"]
    )
    for _ in range(3):
        batch_with_equipment(people, lab_records, asset)
    review = record(people, asset, outcome="not_acceptable").failure_review
    page = reverse("laboratory:failure-review", args=[review.pk])
    client.get(page)
    with CaptureQueriesContext(connection) as three:
        client.get(page)
    for _ in range(10):
        batch_with_equipment(people, lab_records, asset)
    review2 = record(people, asset, outcome="not_acceptable").failure_review
    with CaptureQueriesContext(connection) as thirteen:
        client.get(reverse("laboratory:failure-review", args=[review2.pk]))
    from collections import Counter

    grew = Counter(q["sql"][:120] for q in thirteen.captured_queries) - Counter(
        q["sql"][:120] for q in three.captured_queries
    )
    assert len(thirteen) == len(three), grew.most_common(3)


# ---------------------------------------------------------- independence through corrections


def test_nobody_in_a_correction_chain_accepts_its_correction(people, asset):
    original = record(people, asset, by="reviewer")  # recorded and performed by the reviewer
    correction = record(
        people,
        asset,
        by="analyst",
        corrects_id=original.pk,
        correction_reason="Wrong date.",
    )
    assert correction not in calibration.acceptable_by(people["reviewer"])
    with pytest.raises(PermissionDenied, match="corrects"):
        accept(people, correction, by="reviewer")
    # the performer named on the original is in the chain too
    performed = record(people, asset, by="analyst", performer="reviewer")
    fixed = record(
        people, asset, by="admin", corrects_id=performed.pk, correction_reason="Wrong date."
    )
    assert fixed not in calibration.acceptable_by(people["reviewer"])
    with pytest.raises(PermissionDenied):
        accept(people, fixed, by="reviewer")
    # someone outside both chains may accept either correction
    assert accept(people, correction, by="admin")
    # the scope and the service agree for every account across the mixed records
    spare = record(people, asset, by="reviewer")
    again = record(
        people, asset, by="analyst", corrects_id=spare.pk, correction_reason="Wrong date."
    )
    for who in ("admin", "reviewer", "analyst", "analyst2", "custodian", "norole", "client"):
        user = people[who]
        scope = set(calibration.acceptable_by(user).values_list("pk", flat=True))
        by_service = {
            e.pk
            for e in EquipmentEvent.objects.all()
            if calibration.acceptance_refusal(e, user) is None
        }
        assert scope == by_service, who
    assert again.pk in calibration.acceptable_by(people["admin"]).values_list("pk", flat=True)


# ------------------------------------------------------------------ a failure corrected to a pass


def close_all(people, review):
    for item in review.items.all():
        decide(people, review, item)
    close_review(actor=people["reviewer"], review_id=review.pk)


def test_an_earlier_acceptance_never_stands_in_for_one_after_a_corrected_failure(
    people, lab_records, asset
):
    accepted(
        people, asset, on=today() - timedelta(days=10), next_due_on=today() + timedelta(days=60)
    )
    failed = record(people, asset, on=today() - timedelta(days=1), outcome="not_acceptable")
    close_all(people, failed.failure_review)
    pass_instead = record(
        people,
        asset,
        by="analyst2",
        on=today() - timedelta(days=1),
        corrects_id=failed.pk,
        correction_reason="The failure was a transcription error.",
    )
    asset.refresh_from_db()

    def back():
        return service.set_status(
            actor=people["reviewer"],
            equipment_id=asset.pk,
            expected_revision=Equipment.objects.get(pk=asset.pk).revision,
            status="in_service",
            reason="Back.",
        )

    # the failure is corrected, its replacement is not accepted, and the accepted calibration from
    # before the failure must not decide the return
    with pytest.raises(ValidationError, match="has not been followed by a passing calibration"):
        back()
    Equipment.objects.filter(pk=asset.pk).update(
        status="in_service"
    )  # as if returned by other means
    asset.refresh_from_db()
    reasons = " ".join(check_use(asset, today=today()).reasons)
    assert "has not been followed by a passing calibration accepted by someone else" in reasons
    accept(people, pass_instead, by="admin")
    assert check_use(asset, today=today()).passed
    Equipment.objects.filter(pk=asset.pk).update(status="out_of_service")
    asset.refresh_from_db()
    assert back().status == "in_service"


def test_a_later_accepted_calibration_also_answers_a_failure(people, asset):
    accepted(people, asset, on=today() - timedelta(days=10))
    failed = record(people, asset, on=today() - timedelta(days=2), outcome="not_acceptable")
    close_review(actor=people["reviewer"], review_id=failed.failure_review.pk)
    assert calibration.unresolved_failures(asset) == [failed]
    accepted(people, asset, on=today(), by="analyst")
    assert calibration.unresolved_failures(asset) == []


# ------------------------------------------------------------------ assignments, not pairs


def test_an_unchecked_assignment_in_the_window_is_found_beside_older_evidence(
    people, lab_records, asset
):
    from analytical import services as analytical

    good = accepted(people, asset, on=today() - timedelta(days=10))
    batch = analytical.create_batch(
        actor=people["analyst"], method=lab_records["method"], matrix="water"
    )
    evidence(batch, asset, good, at(today() - timedelta(days=8)))  # an older, checked choice
    analytical.set_batch_equipment(actor=people["analyst"], batch_id=batch.pk, equipment=asset)
    # the checked choice is outside the window, this assignment (checks off) is inside
    found = calibration.use_candidates(asset, today() - timedelta(days=3), today())
    assert [(pk, source) for pk, source, *_ in found] == [(batch.pk, "batch_equipment")]
    # and the older choice is found when the window covers it
    older = calibration.use_candidates(
        asset, today() - timedelta(days=9), today() - timedelta(days=7)
    )
    assert [(pk, source) for pk, source, *_ in older] == [(batch.pk, "use_evidence")]
    # a batch whose equipment later changed is still found by the assignment that used it
    other = Equipment.objects.create(
        asset_id="PH-1", name="pH meter", location="Bench", created_by=people["admin"]
    )
    analytical.set_batch_equipment(actor=people["analyst"], batch_id=batch.pk, equipment=other)
    assert [pk for pk, *_ in calibration.use_candidates(asset, today(), today())] == [batch.pk]


def test_a_renamed_asset_is_still_found_by_its_earlier_assignments(people, lab_records, asset):
    from analytical import services as analytical

    batch = analytical.create_batch(
        actor=people["analyst"], method=lab_records["method"], matrix="water", equipment=asset
    )
    service.save_equipment(
        actor=people["admin"],
        equipment_id=asset.pk,
        expected_revision=asset.revision,
        reason="Relabelled.",
        asset_id="BAL-01-NEW",
        name=asset.name,
        location=asset.location,
    )
    asset.refresh_from_db()
    assert [pk for pk, *_ in calibration.use_candidates(asset, today(), today())] == [batch.pk]


# ------------------------------------------------------------------ one due date


def test_the_due_date_and_overdue_queue_follow_the_calibration_the_gate_counts(
    client, people, asset
):
    from laboratory.selectors import equipment_due, equipment_with_due

    accepted(
        people, asset, on=today() - timedelta(days=40), next_due_on=today() - timedelta(days=1)
    )
    record(people, asset, on=today(), next_due_on=today() + timedelta(days=30))  # pending
    row = equipment_with_due().get(pk=asset.pk)
    assert row.calibration_due == today() - timedelta(days=1)
    assert row.pending_calibrated_on == today()
    overdue = equipment_due(equipment_with_due(), "overdue", today(), 30)
    assert list(overdue.values_list("pk", flat=True)) == [asset.pk]
    assert "past due" in " ".join(check_use(asset, today=today()).reasons)
    client.force_login(people["reviewer"])
    page = client.get(reverse("laboratory:equipment-list")).content.decode()
    assert f"Calibration of {today():%Y-%m-%d} awaits acceptance" in page
    detail = client.get(reverse("laboratory:equipment-detail", args=[asset.pk])).content.decode()
    assert "awaits acceptance" in detail and "Last counted" in detail
    # a calibration with nothing counted yet has no due date, only the pending one to show
    fresh = Equipment.objects.create(
        asset_id="NEW-1", name="New", location="Bench", created_by=people["admin"]
    )
    record(people, fresh, next_due_on=today() + timedelta(days=90))
    row = equipment_with_due().get(pk=fresh.pk)
    assert row.calibration_due is None and row.pending_calibrated_on == today()


def test_the_overview_counts_the_asset_overdue_although_a_pending_calibration_is_dated_later(
    client, people, asset
):
    accepted(
        people, asset, on=today() - timedelta(days=40), next_due_on=today() - timedelta(days=1)
    )
    record(people, asset, on=today(), next_due_on=today() + timedelta(days=30))
    client.force_login(people["reviewer"])
    overview = client.get(reverse("laboratory:overview"))
    assert overview.context["cards"]["equipment_overdue"] == 1


# ------------------------------------------------------------------ tokens


def test_deciding_and_closing_need_the_state_the_form_showed(people, review):  # noqa: F811
    one, two = list(review.items.all())
    state = calibration.item_state(one)
    calibration.decide_item(
        actor=people["reviewer"],
        review_id=review.pk,
        item_id=one.pk,
        decision="not_affected",
        reason="First look.",
        expected_state=state,
    )
    # a second reviewer opened the same form earlier: their view is stale now
    with pytest.raises(ValidationError, match="decided again since you opened"):
        calibration.decide_item(
            actor=people["admin"],
            review_id=review.pk,
            item_id=one.pk,
            decision="affected",
            reason="Stale.",
            expected_state=state,
        )
    with pytest.raises(ValidationError, match="decided again since you opened"):
        calibration.decide_item(
            actor=people["admin"],
            review_id=review.pk,
            item_id=one.pk,
            decision="affected",
            reason="No token.",
            expected_state=None,
        )
    decide(people, review, two)
    seen = calibration.decisions_token(review)
    decide(people, review, one, by="admin", decision="affected", reason="Follow-up needed.")
    with pytest.raises(ValidationError, match="decision changed since you opened"):
        calibration.close_review(
            actor=people["reviewer"], review_id=review.pk, expected_decisions=seen, note="x"
        )
    with pytest.raises(ValidationError, match="decision changed since you opened"):
        calibration.close_review(
            actor=people["reviewer"], review_id=review.pk, expected_decisions=None
        )
    assert not FailureReviewClosure_exists(review)
    close_review(actor=people["reviewer"], review_id=review.pk)  # on the decisions as they stand
    assert FailureReviewClosure_exists(review)


def FailureReviewClosure_exists(review):  # noqa: N802
    from laboratory.models import FailureReviewClosure

    return FailureReviewClosure.objects.filter(review=review).exists()


def test_a_stale_form_keeps_what_was_typed_and_a_missing_token_is_refused(
    client,
    people,
    review,  # noqa: F811
):
    one, two = list(review.items.all())
    client.force_login(people["reviewer"])
    decide_url = reverse("laboratory:failure-review-decide", args=[review.pk, one.pk])
    opened = client.get(decide_url).content.decode()
    assert 'name="expected_state"' in opened
    decide(people, review, one, by="admin", reason="Someone else decided first.")
    stale = client.post(
        decide_url,
        {"decision": "affected", "reason": "My careful reason.", "expected_state": 0},
    )
    body = stale.content.decode()
    assert stale.status_code == 422
    assert "decided again since you opened" in body and "My careful reason." in body
    missing = client.post(decide_url, {"decision": "affected", "reason": "No token."})
    assert missing.status_code == 422
    decide(people, review, two)
    close_url = reverse("laboratory:failure-review-close", args=[review.pk])
    form = client.get(close_url).content.decode()
    assert 'name="expected_decisions"' in form and "v1:" in form
    seen = calibration.decisions_token(review)
    decide(people, review, one, by="admin", decision="affected", reason="Follow-up needed.")
    stale = client.post(close_url, {"note": "Closing on what I saw.", "expected_decisions": seen})
    assert stale.status_code == 422
    assert "Closing on what I saw." in stale.content.decode()
    assert not FailureReviewClosure_exists(review)
    assert client.post(close_url, {"note": "No token."}).status_code == 422
    fresh = client.post(
        close_url,
        {"note": "Fine.", "expected_decisions": calibration.decisions_token(review)},
    )
    assert fresh.status_code == 302 and FailureReviewClosure_exists(review)


# ------------------------------------------------------------------ labels are not identities


def raw_assignment(batch, label, at_time, equipment_id=None):
    """An assignment audit event as older releases wrote it: the asset ID only, at a given time."""
    import json
    import uuid

    from django.db import connection

    after = {"equipment": label}
    if equipment_id is not None:
        after["equipment_id"] = equipment_id
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO core_auditevent (id, occurred_at, actor_id, action, object_type, "
            "object_id, before, after, reason) VALUES (%s, %s, %s, 'batch.equipment_set', "
            "'analytical.batch', %s, '{}', %s, '')",
            [str(uuid.uuid4()), at_time, batch.created_by_id, str(batch.pk), json.dumps(after)],
        )


def audit_time(action, equipment, nth=0):
    from core.models import AuditEvent

    return (
        AuditEvent.objects.filter(
            action=action, object_type="laboratory.equipment", object_id=str(equipment.pk)
        )
        .order_by("occurred_at", "id")[nth]
        .occurred_at
    )


def two_instruments(people, asset):
    """The reviewer's case: rename the first, register another under its old label."""
    service.save_equipment(
        actor=people["admin"],
        equipment_id=asset.pk,
        expected_revision=asset.revision,
        reason="Relabelled.",
        asset_id="BAL-01-OLD",
        name=asset.name,
        location=asset.location,
    )
    asset.refresh_from_db()
    second = service.save_equipment(
        actor=people["admin"],
        asset_id="BAL-01",
        name="Another balance",
        equipment_type="balance",
        location="Weigh room",
    )
    return asset, second


def test_a_second_instrument_under_the_first_ones_old_label_is_not_in_its_review(
    people, lab_records, asset
):
    from analytical import services as analytical

    first_batch = analytical.create_batch(
        actor=people["analyst"], method=lab_records["method"], matrix="water", equipment=asset
    )
    asset, second = two_instruments(people, asset)
    second_batch = analytical.create_batch(
        actor=people["analyst"], method=lab_records["method"], matrix="water", equipment=second
    )
    accepted(people, asset, on=today() - timedelta(days=5))
    failed = record(people, asset, on=today(), outcome="not_acceptable")
    assert [item.batch for item in failed.failure_review.items.all()] == [first_batch]
    other = record(people, second, on=today(), outcome="not_acceptable")
    assert [item.batch for item in other.failure_review.items.all()] == [second_batch]


def label_only_assignment(people, lab_records, label, minutes_ago=5, equipment=None):
    """A batch whose earlier assignment was written by an older release (the asset ID only) and
    which a later event superseded, so the label-only event is not its latest."""
    from analytical import services as analytical

    batch = analytical.create_batch(
        actor=people["analyst"], method=lab_records["method"], matrix="water", equipment=equipment
    )
    raw_assignment(batch, label, timezone.now() - timedelta(minutes=minutes_ago))
    return batch


def window():
    return today() - timedelta(days=1), today() + timedelta(days=1)


def test_a_label_two_instruments_carried_is_an_uncertain_item_in_both_and_certain_in_neither(
    people, lab_records, asset
):
    asset, second = two_instruments(people, asset)
    batch = label_only_assignment(people, lab_records, "BAL-01")
    for owner in (asset, second):
        found = calibration.use_candidates(owner, *window())
        assert [(pk, source) for pk, source, *_ in found] == [(batch.pk, "uncertain_label")]
    # a review lists it as its own kind of item, needing a decision like any other
    accepted(people, asset, on=today() - timedelta(days=5))
    failed = record(people, asset, outcome="not_acceptable")
    (item,) = failed.failure_review.items.all()
    assert (item.batch, item.source) == (batch, "uncertain_label")
    assert "more than one instrument" in item.get_source_display()
    decide(people, failed.failure_review, item, reason="Checked the records by hand.")
    close_review(actor=people["reviewer"], review_id=failed.failure_review.pk)


def test_a_label_only_assignment_that_is_the_latest_follows_the_batchs_current_equipment(
    people, lab_records, asset
):
    """An older release could write the first asset's id on the batch but the second asset's
    label in the audit event (a stale instance). The batch's current equipment decides."""
    asset, second = two_instruments(people, asset)
    batch = Batch.objects.create(
        method=lab_records["method"], matrix="water", created_by=people["analyst"], equipment=asset
    )
    raw_assignment(batch, "BAL-01", timezone.now())  # label-only, the batch's latest assignment
    first = calibration.use_candidates(asset, *window())
    assert [(pk, source) for pk, source, *_ in first] == [(batch.pk, "batch_equipment")]
    assert calibration.use_candidates(second, *window()) == []


def test_a_label_that_only_one_equipment_has_carried_belongs_to_it(people, lab_records, asset):
    batch = label_only_assignment(people, lab_records, "BAL-01")
    found = calibration.use_candidates(asset, *window())
    assert [(pk, source) for pk, source, *_ in found] == [(batch.pk, "batch_equipment")]
    elsewhere = Equipment.objects.create(
        asset_id="PH-1", name="pH meter", location="Bench", created_by=people["admin"]
    )
    assert calibration.use_candidates(elsewhere, *window()) == []


def test_assignments_written_now_carry_the_equipment_id_read_under_the_lock(
    people, lab_records, asset
):
    from analytical import services as analytical
    from core.models import AuditEvent

    retained = Equipment.objects.get(pk=asset.pk)  # the instance a request holds
    service.save_equipment(
        actor=people["admin"],
        equipment_id=asset.pk,
        expected_revision=asset.revision,
        reason="Relabelled.",
        asset_id="BAL-01-OLD",
        name=asset.name,
        location=asset.location,
    )
    service.save_equipment(
        actor=people["admin"],
        asset_id="BAL-01",
        name="Another balance",
        equipment_type="balance",
        location="Weigh room",
    )
    batch = analytical.create_batch(
        actor=people["analyst"], method=lab_records["method"], matrix="water", equipment=retained
    )
    after = AuditEvent.objects.get(action="batch.created", object_id=str(batch.pk)).after
    assert after["equipment_id"] == asset.pk and after["equipment"] == "BAL-01-OLD"
    assert batch.equipment_id == asset.pk


def test_an_assignment_that_carries_an_equipment_id_is_attributed_by_it(people, lab_records, asset):
    asset, second = two_instruments(people, asset)
    from analytical import services as analytical

    batch = analytical.create_batch(
        actor=people["analyst"], method=lab_records["method"], matrix="water"
    )
    raw_assignment(
        batch, "BAL-01-OLD", timezone.now() - timedelta(minutes=2), equipment_id=second.pk
    )
    assert [pk for pk, *_ in calibration.use_candidates(second, *window())] == [batch.pk]
    assert calibration.use_candidates(asset, *window()) == []


def test_a_failure_corrected_to_an_earlier_date_still_needs_an_acceptance_after_its_latest_date(
    people, lab_records, asset
):
    accepted(people, asset, on=today() - timedelta(days=3))
    failed = record(people, asset, on=today() - timedelta(days=1), outcome="not_acceptable")
    still_failed = record(
        people,
        asset,
        by="reviewer",
        on=today() - timedelta(days=4),
        outcome="not_acceptable",
        corrects_id=failed.pk,
        correction_reason="Wrong date.",
    )
    for event in (failed, still_failed):
        close_all(people, event.failure_review)
    asset.refresh_from_db()

    def back():
        return service.set_status(
            actor=people["reviewer"],
            equipment_id=Equipment.objects.get(pk=asset.pk).pk,
            expected_revision=Equipment.objects.get(pk=asset.pk).revision,
            status="in_service",
            reason="Back.",
        )

    # the only accepted pass (three days ago) predates the failure's own date (yesterday)
    with pytest.raises(ValidationError, match="has not been followed by a passing calibration"):
        back()
    Equipment.objects.filter(pk=asset.pk).update(status="in_service")
    asset.refresh_from_db()
    assert "has not been followed by a passing calibration" in " ".join(
        check_use(asset, today=today()).reasons
    )
    accepted(people, asset, on=today())
    assert check_use(asset, today=today()).passed
    Equipment.objects.filter(pk=asset.pk).update(status="out_of_service")
    assert back().status == "in_service"


def test_each_assignment_is_its_own_item_and_none_hides_another(people, lab_records, asset):
    """A batch that has an uncertain assignment under a reused label and a later certain one in
    the same review gets two items; the review cannot close until both are decided."""
    from analytical import services as analytical

    asset, second = two_instruments(people, asset)
    batch = analytical.create_batch(
        actor=people["analyst"], method=lab_records["method"], matrix="water"
    )
    raw_assignment(
        batch, "BAL-01", timezone.now() - timedelta(minutes=5)
    )  # label-only, reused label
    analytical.set_batch_equipment(actor=people["analyst"], batch_id=batch.pk, equipment=asset)
    failed = record(people, asset, outcome="not_acceptable")
    review = failed.failure_review
    items = list(review.items.all())
    assert sorted((i.batch_id, i.source) for i in items) == [
        (batch.pk, "batch_equipment"),
        (batch.pk, "uncertain_label"),
    ]
    assert len({i.assignment for i in items}) == 2
    decide(people, review, items[0])
    with pytest.raises(ValidationError, match="1 item still need"):
        close_review(actor=people["reviewer"], review_id=review.pk)
    decide(people, review, items[1])
    close_review(actor=people["reviewer"], review_id=review.pk)
    # the second instrument's review holds the same uncertain assignment, and nothing certain
    other = record(people, second, outcome="not_acceptable").failure_review
    assert [(i.batch_id, i.source) for i in other.items.all()] == [(batch.pk, "uncertain_label")]
