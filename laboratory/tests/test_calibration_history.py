"""Acceptances and review records are history: PostgreSQL refuses to change or delete them, seals
a review's items, serializes decisions with the closure, and checks independence itself."""

import threading

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, connection, transaction

from laboratory import equipment as service
from laboratory.models import (
    CalibrationAcceptance,
    EquipmentEvent,
    FailureReview,
    FailureReviewClosure,
    FailureReviewDecision,
    FailureReviewItem,
)

from .conftest import today
from .test_calibration import (
    accept,
    at,
    batch_with_equipment,
    close_review,
    decide,
    record,
)
from .test_calibration import review as review  # noqa: F401  (fixture)
from .test_concurrency import Hold, assert_waiting, race, run

pytestmark = pytest.mark.django_db

REFUSED = "Historical records cannot be updated or deleted"


def sql(statement, *params):
    with connection.cursor() as cursor:
        cursor.execute(statement, params)


def refused(statement, *params, match=REFUSED):
    with pytest.raises(DatabaseError, match=match), transaction.atomic():
        sql(statement, *params)


# ------------------------------------------------------------------ history tables


def test_postgresql_refuses_to_change_or_delete_any_calibration_review_record(
    people,
    asset,
    review,  # noqa: F811
):
    event = record(people, asset)
    acceptance = accept(people, event)
    item = review.items.first()
    decision = decide(people, review, item)
    for item_ in review.items.all():
        if item_ != item:
            decide(people, review, item_)
    closure = close_review(actor=people["reviewer"], review_id=review.pk)
    rows = [
        ("laboratory_calibrationacceptance", acceptance.pk, "note = 'x'"),
        ("laboratory_failurereviewitem", item.pk, "source = 'use_evidence'"),
        ("laboratory_failurereviewdecision", decision.pk, "reason = 'x'"),
        ("laboratory_failurereviewclosure", closure.pk, "note = 'x'"),
        ("laboratory_failurereview", review.pk, "window_end = window_end + 1"),
        ("laboratory_failurereview", review.pk, "sealed = false"),
    ]
    for table, pk, change in rows:
        refused(f"UPDATE {table} SET {change} WHERE id = %s", pk)
        refused(f"DELETE FROM {table} WHERE id = %s", pk)
    assert FailureReview.objects.get(pk=review.pk).sealed


def test_an_acceptance_is_independent_in_the_database_too(people, asset):
    event = record(people, asset, by="analyst", performer="analyst2")
    failed = record(people, asset, outcome="not_acceptable")
    base = "(event_id, basis, accepted_by_id, accepted_at, note)"
    for who in ("analyst", "analyst2"):  # recorder, performer
        refused(
            f"INSERT INTO laboratory_calibrationacceptance {base} "
            "VALUES (%s, 'independent', %s, now(), '')",
            event.pk,
            people[who].pk,
            match="someone other than who recorded or performed",
        )
    refused(
        f"INSERT INTO laboratory_calibrationacceptance {base} "
        "VALUES (%s, 'independent', %s, now(), '')",
        failed.pk,
        people["reviewer"].pk,
        match="Only a passing calibration",
    )


def test_items_cannot_be_added_to_a_sealed_review_or_a_missing_one(
    people, lab_records, asset, review
):  # noqa: F811
    batch = batch_with_equipment(people, lab_records, asset)
    with pytest.raises(DatabaseError, match="only in the transaction that opens it"):
        with transaction.atomic():
            FailureReviewItem.objects.create(
                review=review, batch=batch, source="batch_equipment", used_at=at(today())
            )


def test_decisions_and_closure_are_checked_by_the_database(people, review):  # noqa: F811
    one, two = list(review.items.all())
    base = "(item_id, decision, reason, decided_by_id, decided_at)"
    with pytest.raises(DatabaseError, match="Every item needs a decision"):
        with transaction.atomic():
            FailureReviewClosure.objects.create(review=review, closed_by=people["reviewer"])
    decide(people, review, one)
    decide(people, review, two)
    close_review(actor=people["reviewer"], review_id=review.pk)
    with pytest.raises(DatabaseError, match="closed failure review takes no more decisions"):
        with transaction.atomic():
            sql(
                f"INSERT INTO laboratory_failurereviewdecision {base} "
                "VALUES (%s, 'affected', 'late', %s, now())",
                one.pk,
                people["reviewer"].pk,
            )


@pytest.mark.django_db(transaction=True)
def test_a_review_left_unsealed_cannot_commit(people, asset):
    failing = EquipmentEvent.objects.create(
        equipment=asset,
        kind="calibration",
        performed_on=today(),
        performed_by=people["analyst"],
        outcome="not_acceptable",
        recorded_by=people["analyst"],
    )
    with pytest.raises(DatabaseError, match="must be sealed before its transaction commits"):
        with transaction.atomic():
            FailureReview.objects.create(
                equipment=asset,
                failed_event=failing,
                window_end=today(),
                opened_by=people["analyst"],
            )
    assert not FailureReview.objects.exists()


# ------------------------------------------------------------------ races in the database


@pytest.mark.django_db(transaction=True)
def test_a_decision_waits_for_an_uncommitted_closure_and_is_then_refused(people, review):  # noqa: F811
    one, two = list(review.items.all())
    decide(people, review, one)
    decide(people, review, two)
    closing_inserted, release = threading.Event(), threading.Event()
    base = "(item_id, decision, reason, decided_by_id, decided_at)"

    def closing():
        with transaction.atomic():
            FailureReviewClosure.objects.create(review=review, closed_by=people["reviewer"])
            closing_inserted.set()
            assert release.wait(20)

    def late_decision():
        with transaction.atomic():
            sql(
                f"INSERT INTO laboratory_failurereviewdecision {base} "
                "VALUES (%s, 'affected', 'late', %s, now())",
                one.pk,
                people["reviewer"].pk,
            )

    outcomes, pids = {}, {}
    first = run("first", closing, outcomes, pids)
    assert closing_inserted.wait(15), outcomes
    second = run("second", late_decision, outcomes, pids)
    try:
        assert_waiting(pids, "second")
    finally:
        release.set()
        first.join(30)
        second.join(30)
    assert outcomes["first"] is None
    assert isinstance(outcomes["second"], DatabaseError), outcomes["second"]
    assert "no more decisions" in str(outcomes["second"])
    assert FailureReviewDecision.objects.count() == 2


@pytest.mark.django_db(transaction=True)
def test_a_closure_waits_for_a_decision_in_flight(people, review):  # noqa: F811
    one, two = list(review.items.all())
    decide(people, review, one)
    inserted, release = threading.Event(), threading.Event()
    base = "(item_id, decision, reason, decided_by_id, decided_at)"

    def deciding():
        with transaction.atomic():
            sql(
                f"INSERT INTO laboratory_failurereviewdecision {base} "
                "VALUES (%s, 'not_affected', 'ok', %s, now())",
                two.pk,
                people["reviewer"].pk,
            )
            inserted.set()
            assert release.wait(20)

    def closing():
        with transaction.atomic():
            FailureReviewClosure.objects.create(review=review, closed_by=people["reviewer"])

    outcomes, pids = {}, {}
    first = run("first", deciding, outcomes, pids)
    assert inserted.wait(15), outcomes
    second = run("second", closing, outcomes, pids)
    try:
        assert_waiting(pids, "second")
    finally:
        release.set()
        first.join(30)
        second.join(30)
    assert outcomes["first"] is None and outcomes["second"] is None, outcomes
    assert FailureReviewClosure.objects.filter(review=review).exists()


# ------------------------------------------------------------------ races through the services


@pytest.mark.django_db(transaction=True)
def test_two_acceptances_of_one_calibration_accept_it_once(monkeypatch, people, asset):
    event = record(people, asset)
    from laboratory import calibration as module

    first, second = race(
        Hold(monkeypatch, module),
        lambda: accept(people, event, by="reviewer"),
        lambda: accept(people, event, by="admin"),
    )
    assert isinstance(first, CalibrationAcceptance), first
    assert isinstance(second, ValidationError) and "already been accepted" in str(second), second
    assert CalibrationAcceptance.objects.filter(event=event).count() == 1


@pytest.mark.django_db(transaction=True)
def test_a_correction_recorded_first_refuses_the_acceptance_that_waits(monkeypatch, people, asset):
    wrong = record(people, asset)
    first, second = race(
        Hold(monkeypatch, service),
        lambda: record(
            people, asset, by="reviewer", corrects_id=wrong.pk, correction_reason="Wrong date."
        ),
        lambda: accept(people, wrong, by="admin"),
    )
    assert isinstance(first, EquipmentEvent), first
    assert isinstance(second, ValidationError) and "was corrected" in str(second), second
    assert not CalibrationAcceptance.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_an_acceptance_made_first_stands_when_a_correction_follows(monkeypatch, people, asset):
    wrong = record(people, asset)
    from laboratory import calibration as module

    first, second = race(
        Hold(monkeypatch, module),
        lambda: accept(people, wrong, by="admin"),
        lambda: record(
            people, asset, by="reviewer", corrects_id=wrong.pk, correction_reason="Wrong date."
        ),
    )
    assert isinstance(first, CalibrationAcceptance), first
    assert isinstance(second, EquipmentEvent), (
        second
    )  # the correction needs an acceptance of its own
    assert not CalibrationAcceptance.objects.filter(event=second).exists()


@pytest.mark.django_db(transaction=True)
def test_a_decision_and_a_closing_in_the_same_moment_do_not_lose_the_decision(
    monkeypatch,
    people,
    review,  # noqa: F811
):
    one, two = list(review.items.all())
    decide(people, review, one)
    from laboratory import calibration as module

    first, second = race(
        Hold(monkeypatch, module),
        lambda: decide(people, review, two, decision="affected", reason="Needs reanalysis."),
        lambda: close_review(actor=people["admin"], review_id=review.pk),
    )
    assert isinstance(first, FailureReviewDecision), first
    # the closing was prepared on the decisions it saw, which the decision has since changed:
    # it waited, found the state different and was refused, so the decision is not lost
    assert isinstance(second, ValidationError), second
    assert "decision changed since you opened" in str(second)
    assert FailureReviewDecision.objects.filter(item=two).count() == 1
    assert isinstance(
        close_review(actor=people["admin"], review_id=review.pk), FailureReviewClosure
    )


@pytest.mark.django_db(transaction=True)
def test_a_closing_first_refuses_the_decision_that_waits(monkeypatch, people, review):  # noqa: F811
    for item in review.items.all():
        decide(people, review, item)
    from laboratory import calibration as module

    first, second = race(
        Hold(monkeypatch, module),
        lambda: close_review(actor=people["reviewer"], review_id=review.pk),
        lambda: decide(people, review, review.items.first(), reason="Changed my mind."),
    )
    assert isinstance(first, FailureReviewClosure), first
    assert isinstance(second, ValidationError) and "closed" in str(second), second
    assert FailureReviewDecision.objects.count() == 2


@pytest.mark.django_db(transaction=True)
def test_a_return_to_service_waits_for_a_closing_in_flight(monkeypatch, people, asset, review):  # noqa: F811
    for item in review.items.all():
        decide(people, review, item)
    later = record(people, asset, on=today())
    accept(people, later, by="admin")
    from laboratory import calibration as module

    asset.refresh_from_db()
    first, second = race(
        Hold(monkeypatch, module),
        lambda: close_review(actor=people["reviewer"], review_id=review.pk),
        lambda: service.set_status(
            actor=people["reviewer"],
            equipment_id=asset.pk,
            expected_revision=asset.revision,
            status="in_service",
            reason="Back after review.",
        ),
    )
    assert isinstance(first, FailureReviewClosure), first
    assert getattr(second, "status", None) == "in_service", second


def test_the_role_check_is_made_by_the_service(people, review):  # noqa: F811
    item = review.items.first()
    with pytest.raises(PermissionDenied):
        decide(people, review, item, by="analyst")


def test_a_new_legacy_acceptance_is_refused_by_the_database(people, asset):
    """Legacy acceptances exist only for calibrations recorded before the migration."""
    event = record(people, asset)  # a passing calibration, unaccepted: the use check refuses it
    assert "awaits acceptance" in " ".join(service.check_use(asset, today=today()).reasons)
    refused(
        "INSERT INTO laboratory_calibrationacceptance "
        "(event_id, basis, accepted_by_id, accepted_at, note) "
        "VALUES (%s, 'legacy', NULL, now(), '')",
        event.pk,
        match="Legacy acceptances were created by the migration",
    )
    assert not CalibrationAcceptance.objects.exists()
    assert not service.check_use(asset, today=today()).passed


def test_independence_through_the_correction_chain_is_checked_by_the_database(people, asset):
    original = record(people, asset, by="analyst", performer="reviewer")
    correction = record(
        people, asset, by="admin", corrects_id=original.pk, correction_reason="Wrong date."
    )
    base = "(event_id, basis, accepted_by_id, accepted_at, note)"
    for who in (
        "analyst",
        "reviewer",
        "admin",
    ):  # recorded or performed the original or the correction
        refused(
            f"INSERT INTO laboratory_calibrationacceptance {base} "
            "VALUES (%s, 'independent', %s, now(), '')",
            correction.pk,
            people[who].pk,
            match="someone other than who recorded or performed",
        )
    # a person outside the chain is accepted
    sql(
        f"INSERT INTO laboratory_calibrationacceptance {base} "
        "VALUES (%s, 'independent', %s, now(), '')",
        correction.pk,
        people["pm"].pk,
    )
    assert CalibrationAcceptance.objects.get().accepted_by == people["pm"]


def _parent_after_the_correction(people, asset, parent_pk):
    """The reviewer's schedule: a correction naming a parent that does not exist yet."""
    from laboratory.models import EquipmentEvent

    return EquipmentEvent.objects.create(
        equipment=asset,
        kind="calibration",
        performed_on=today(),
        performed_by=people["analyst2"],
        outcome="acceptable",
        recorded_by=people["analyst2"],
        corrects_id=parent_pk,
        correction_reason="Wrong date.",
    )


def _supply_parent(people, asset, parent_pk):
    from laboratory.models import EquipmentEvent

    return EquipmentEvent.objects.create(
        pk=parent_pk,
        equipment=asset,
        kind="calibration",
        performed_on=today(),
        performed_by=people["reviewer"],
        outcome="acceptable",
        recorded_by=people["reviewer"],
    )


@pytest.mark.django_db(transaction=True)
def test_an_acceptance_of_a_correction_whose_parent_is_missing_is_refused_at_once(people, asset):
    parent_pk = 900_001
    with pytest.raises(DatabaseError, match="only once the calibration it corrects exists"):
        with transaction.atomic():
            correction = _parent_after_the_correction(people, asset, parent_pk)
            sql(
                "INSERT INTO laboratory_calibrationacceptance "
                "(event_id, basis, accepted_by_id, accepted_at, note) "
                "VALUES (%s, 'independent', %s, now(), '')",
                correction.pk,
                people["reviewer"].pk,
            )
            _supply_parent(people, asset, parent_pk)
    assert not CalibrationAcceptance.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_independence_is_checked_again_at_commit_when_the_whole_chain_exists(people, asset):
    """With the insert-time guard out of the way, the deferred trigger still refuses the schedule:
    correction, acceptance by the parent's recorder, then the parent, then commit."""
    parent_pk = 900_002
    with connection.cursor() as cursor:
        cursor.execute(
            "ALTER TABLE laboratory_calibrationacceptance "
            "DISABLE TRIGGER calibration_acceptance_insert_immutable"
        )
    try:
        with pytest.raises(DatabaseError, match="someone other than who recorded or performed"):
            with transaction.atomic():
                correction = _parent_after_the_correction(people, asset, parent_pk)
                sql(
                    "INSERT INTO laboratory_calibrationacceptance "
                    "(event_id, basis, accepted_by_id, accepted_at, note) "
                    "VALUES (%s, 'independent', %s, now(), '')",
                    correction.pk,
                    people["reviewer"].pk,
                )
                _supply_parent(people, asset, parent_pk)
    finally:
        with connection.cursor() as cursor:
            cursor.execute(
                "ALTER TABLE laboratory_calibrationacceptance "
                "ENABLE TRIGGER calibration_acceptance_insert_immutable"
            )
    assert not CalibrationAcceptance.objects.exists()


# ------------------------------------------------- a reassignment while a review opens


def _label_only_batch(people, lab_records, asset):
    """A batch naming the asset whose only assignment record is an older, label-only one."""
    import json
    import uuid

    from analytical.models import Batch

    batch = Batch.objects.create(
        method=lab_records["method"], matrix="water", created_by=people["analyst"], equipment=asset
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO core_auditevent (id, occurred_at, actor_id, action, object_type, "
            "object_id, before, after, reason) VALUES (%s, now() - interval '5 minutes', %s, "
            "'batch.equipment_set', 'analytical.batch', %s, '{}', %s, '')",
            [
                str(uuid.uuid4()),
                people["analyst"].pk,
                str(batch.pk),
                json.dumps({"equipment": asset.asset_id}),
            ],
        )
    return batch


def _failing(people, asset):
    return lambda: record(people, asset, outcome="not_acceptable")


@pytest.mark.django_db(transaction=True)
def test_a_reassignment_in_flight_waits_for_the_review_that_is_opening(
    monkeypatch, people, lab_records, asset
):
    """The review is held open after it took the equipment: the reassignment away waits for it
    and lands after the review was sealed, which lists the batch (rule 3: the latest record is
    label-only, so the batch's equipment at that moment decides)."""
    from analytical import services as analytical
    from laboratory.models import Equipment

    batch = _label_only_batch(people, lab_records, asset)
    elsewhere = Equipment.objects.create(
        asset_id="PH-1", name="pH meter", location="Bench", created_by=people["admin"]
    )
    first, second = race(
        Hold(monkeypatch, service),
        _failing(people, asset),
        lambda: analytical.set_batch_equipment(
            actor=people["analyst"], batch_id=batch.pk, equipment=elsewhere
        ),
    )
    assert isinstance(first, EquipmentEvent), first
    assert not isinstance(second, Exception), second  # no deadlock, the reassignment landed
    review = first.failure_review
    assert [i.batch_id for i in review.items.all()] == [batch.pk]
    batch.refresh_from_db()
    assert batch.equipment_id == elsewhere.pk


@pytest.mark.django_db(transaction=True)
def test_a_review_waits_for_a_reassignment_in_flight_and_still_lists_the_batch(
    monkeypatch, people, lab_records, asset
):
    """The reassignment away is held open after it took the equipment rows: the review waits, the
    reassignment commits first, and the review lists the batch by rule 4 (the label-only record
    is no longer the latest, and only this asset ever carried the label)."""
    from analytical import services as analytical
    from laboratory.models import Equipment

    batch = _label_only_batch(people, lab_records, asset)
    elsewhere = Equipment.objects.create(
        asset_id="PH-1", name="pH meter", location="Bench", created_by=people["admin"]
    )
    first, second = race(
        Hold(monkeypatch, analytical),
        lambda: analytical.set_batch_equipment(
            actor=people["analyst"], batch_id=batch.pk, equipment=elsewhere
        ),
        _failing(people, asset),
    )
    assert not isinstance(first, Exception), first
    assert isinstance(second, EquipmentEvent), second  # no deadlock
    assert [i.batch_id for i in second.failure_review.items.all()] == [batch.pk]
    batch.refresh_from_db()
    assert batch.equipment_id == elsewhere.pk
