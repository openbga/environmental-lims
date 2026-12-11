"""Independent acceptance of calibrations, and the review after a failed calibration.

A passing calibration counts only once a person other than the one who recorded it (and other than
the one who performed it) has accepted it. Events are append-only, so acceptance is its own row
(`CalibrationAcceptance`). A failed calibration takes effect at once: the equipment goes out of
service, a `FailureReview` opens in the same transaction and lists the batches that used the
equipment between its last accepted passing calibration before the failure and the failure. Each
item takes a recorded decision, the review closes when every item has one, and the equipment
returns to service only when its reviews are closed and a later passing calibration is accepted.

Locks are taken in the order equipment, event, review. Every service rechecks what it depends on
after locking. The design follows OpenBGA QM LIMS (openbga/qm-lims, `laboratory/services.py` and
`laboratory/eligibility.py` at commit dcf1345, AGPL-3.0-only, same copyright notice), without its
PIN signatures; calibrations recorded before acceptance existed count as accepted (migration
`laboratory.0003`).
"""

from dataclasses import dataclass

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from accounts.roles import has_role
from core.audit import record_event
from core.models import AuditEvent

from .common import need_reason
from .models import (
    CalibrationAcceptance,
    Equipment,
    EquipmentEvent,
    FailureReview,
    FailureReviewClosure,
    FailureReviewDecision,
    FailureReviewItem,
)
from .permissions import ACCEPTANCE_ROLES, require_role

CALIBRATION = EquipmentEvent.Kind.CALIBRATION
PASSING = EquipmentEvent.Outcome.ACCEPTABLE
FAILING = EquipmentEvent.Outcome.NOT_ACCEPTABLE


# ------------------------------------------------------------------ what counts


def counted_calibrations(equipment):
    """The calibrations that decide fitness: uncorrected failures, which take effect at once, and
    uncorrected passing calibrations that have been accepted."""
    return EquipmentEvent.objects.filter(
        equipment=equipment, kind=CALIBRATION, corrected_by__isnull=True
    ).filter(Q(outcome=FAILING) | Q(acceptance__isnull=False))


def latest_counted_calibration(equipment):
    return counted_calibrations(equipment).order_by("-performed_on", "-pk").first()


def pending_calibration(equipment):
    """The latest uncorrected passing calibration still waiting for acceptance, or None."""
    return (
        EquipmentEvent.objects.filter(
            equipment=equipment,
            kind=CALIBRATION,
            outcome=PASSING,
            corrected_by__isnull=True,
            acceptance__isnull=True,
        )
        .order_by("-performed_on", "-pk")
        .first()
    )


# ------------------------------------------------------------------ acceptance


def awaiting_acceptance():
    """Passing calibrations of equipment still in the register that nobody has accepted and no
    correction replaced."""
    return EquipmentEvent.objects.filter(
        kind=CALIBRATION,
        outcome=PASSING,
        corrected_by__isnull=True,
        acceptance__isnull=True,
    ).exclude(equipment__status=Equipment.Status.RETIRED)


def chain_blocked(user, event_ids):
    """The ids among `event_ids` that `user` may not accept because they recorded, or are named
    as performing, the event or any event it corrects, back through the whole correction chain.
    The one independence predicate: the queue scope and the locked service both call it, and
    PostgreSQL applies the same rule to every acceptance it takes."""
    roots = {pk: pk for pk in event_ids}  # event id in some chain -> the id asked about
    blocked, frontier = set(), set(roots)
    while frontier:
        rows = EquipmentEvent.objects.filter(pk__in=frontier).values_list(
            "pk", "corrects_id", "recorded_by_id", "performed_by_id"
        )
        frontier = set()
        for pk, corrects_id, recorded_by_id, performed_by_id in rows:
            if user.pk in (recorded_by_id, performed_by_id):
                blocked.add(roots[pk])
            if corrects_id is not None and corrects_id not in roots:
                roots[corrects_id] = roots[pk]
                frontier.add(corrects_id)
    return blocked


def acceptable_by(user):
    """The calibrations this person may accept: the one scope behind the queues and the action.
    It applies the predicate `acceptance_refusal` applies to one event. Nothing for an account
    without the role, and never what the person recorded or performed, nor a correction of
    something they recorded or performed."""
    if not getattr(user, "is_authenticated", False) or not has_role(user, *ACCEPTANCE_ROLES):
        return EquipmentEvent.objects.none()
    waiting = awaiting_acceptance()
    blocked = chain_blocked(user, list(waiting.values_list("pk", flat=True)))
    return waiting.exclude(pk__in=blocked).select_related(
        "equipment", "recorded_by", "performed_by"
    )


@dataclass(frozen=True)
class Refusal:
    error: type
    message: str

    def raise_(self):
        raise self.error(self.message)


def acceptance_refusal(event, user):
    """Why `user` may not accept `event` now, or None. Read the event under lock to be certain."""
    if not has_role(user, *ACCEPTANCE_ROLES):
        return Refusal(PermissionDenied, "Your role does not permit this action.")
    if event.kind != CALIBRATION or event.outcome != PASSING:
        return Refusal(ValidationError, "Only a passing calibration is accepted.")
    if EquipmentEvent.objects.filter(corrects=event).exists():
        return Refusal(
            ValidationError, "This calibration was corrected. Accept the correction instead."
        )
    if CalibrationAcceptance.objects.filter(event=event).exists():
        return Refusal(ValidationError, "This calibration has already been accepted.")
    if event.equipment.status == Equipment.Status.RETIRED:
        return Refusal(
            ValidationError, "This equipment is retired. Return it to service to accept events."
        )
    if event.pk in chain_blocked(user, [event.pk]):
        if event.recorded_by_id == user.pk:
            message = "You recorded this calibration. Another person accepts it."
        elif event.performed_by_id == user.pk:
            message = "You performed this calibration. Another person accepts it."
        else:
            message = (
                "You recorded or performed the calibration this one corrects. Another person "
                "accepts it."
            )
        return Refusal(PermissionDenied, message)
    return None


@transaction.atomic
def accept_calibration(*, actor, equipment_id, event_id, note=""):
    """Accept a passing calibration. Locks the equipment, then the event, and rechecks."""
    require_role(actor, *ACCEPTANCE_ROLES)
    equipment = Equipment.objects.select_for_update(no_key=True).get(pk=equipment_id)
    event = (
        EquipmentEvent.objects.select_for_update(no_key=True)
        .select_related("equipment")
        .filter(pk=event_id, equipment=equipment)
        .first()
    )
    if event is None:
        raise ValidationError("This calibration does not belong to this equipment.")
    refusal = acceptance_refusal(event, actor)
    if refusal:
        refusal.raise_()
    acceptance = CalibrationAcceptance.objects.create(
        event=event,
        basis=CalibrationAcceptance.Basis.INDEPENDENT,
        accepted_by=actor,
        accepted_at=timezone.now(),
        note=(note or "").strip(),
    )
    record_event(
        actor=actor,
        action="equipment.calibration_accepted",
        obj=equipment,
        before={},
        after={
            "event": event.pk,
            "acceptance": acceptance.pk,
            "performed_on": event.performed_on.isoformat(),
            "recorded_by": event.recorded_by_id,
        },
        reason=acceptance.note,
    )
    return acceptance


# ------------------------------------------------------------------ the window and its batches


def last_accepted_before(equipment, failed_event):
    """The latest accepted passing calibration before the failure (by date performed, then
    order recorded), or None. Corrected events do not count; legacy acceptances do."""
    return (
        EquipmentEvent.objects.filter(
            equipment=equipment,
            kind=CALIBRATION,
            outcome=PASSING,
            corrected_by__isnull=True,
            acceptance__isnull=False,
        )
        .filter(
            Q(performed_on__lt=failed_event.performed_on)
            | Q(performed_on=failed_event.performed_on, pk__lt=failed_event.pk)
        )
        .order_by("-performed_on", "-pk")
        .first()
    )


def _label_timeline():
    """label -> [(start, end or None, equipment id)]: when each asset ID belonged to which
    equipment, from the audit trail of registrations and renames. An asset ID can be reused
    after its equipment was renamed, by a different instrument."""
    from collections import defaultdict

    current = {}  # equipment id -> (label, since)
    spans = defaultdict(list)
    events = AuditEvent.objects.filter(
        object_type="laboratory.equipment",
        action__in=("equipment.registered", "equipment.updated"),
    ).order_by("occurred_at", "id")
    for event in events:
        label = (event.after or {}).get("asset_id")
        if not label:
            continue
        equipment_id = int(event.object_id)
        held = current.get(equipment_id)
        if held and held[0] == label:
            continue
        if held:
            spans[held[0]].append((held[1], event.occurred_at, equipment_id))
        current[equipment_id] = (label, event.occurred_at)
    for equipment_id, (label, since) in current.items():
        spans[label].append((since, None, equipment_id))
    return spans


def assigned_equipment_id(event, spans, owners):
    """The one equipment an assignment audit event recorded on a batch, or None. Newer events
    carry the equipment id. An older one carries only the asset ID the equipment had then: it
    belongs to the equipment that held that label at the time of the event (`spans`), and where
    the audit trail has no history for the label, to the one equipment that carries it now
    (`owners`), when there is exactly one. Never to two."""
    after = event.after or {}
    if after.get("equipment_id") is not None:
        return after["equipment_id"]
    label = after.get("equipment")
    if not label:
        return None
    held = [
        equipment_id
        for start, end, equipment_id in spans.get(label, ())
        if start <= event.occurred_at and (end is None or event.occurred_at < end)
    ]
    if held:
        return held[0] if len(set(held)) == 1 else None
    if label in spans:
        return None  # the label has a history and none of it covers this moment
    pks = owners.get(label, ())
    return pks[0] if len(pks) == 1 else None


def use_candidates(equipment, start, end):
    """(batch id, source, instant of use) of the batches that used the equipment on a laboratory
    day from `start` to `end`, both inclusive (`start` None: from the beginning).

    Resolved per assignment of the equipment to a batch, not per batch: where use checks were on,
    each passing choice kept evidence that says when it was made, and an in-window piece of
    evidence puts the batch in. A choice made while checks were off has no evidence; it is read
    from the audit event that recorded the equipment on the batch, and an in-window one puts the
    batch in even when older evidence exists for an earlier choice. A batch that names the
    equipment but has neither an assignment event nor evidence is dated by its creation."""
    from analytical.models import Batch, BatchEquipmentCheck

    def inside(instant):
        day = timezone.localdate(instant)
        return (start is None or day >= start) and day <= end

    found, evidenced = {}, set()
    checks = BatchEquipmentCheck.objects.filter(equipment=equipment).order_by("checked_at", "pk")
    for batch_id, checked_at in checks.values_list("batch_id", "checked_at"):
        evidenced.add(batch_id)
        if inside(checked_at):
            found.setdefault(batch_id, (FailureReviewItem.Source.USE_EVIDENCE, checked_at))
    spans = _label_timeline()
    names = {label for label, held in spans.items() if any(eid == equipment.pk for *_, eid in held)}
    names.add(equipment.asset_id)
    owners = {}
    for pk, label in Equipment.objects.values_list("pk", "asset_id"):
        owners.setdefault(label, []).append(pk)
    assigned = set()
    assignments = AuditEvent.objects.filter(
        object_type="analytical.batch", action__in=("batch.created", "batch.equipment_set")
    ).order_by("occurred_at", "id")
    for event in assignments.filter(
        Q(after__equipment_id=equipment.pk)
        | (Q(after__equipment_id__isnull=True) & Q(after__equipment__in=names))
    ):
        if assigned_equipment_id(event, spans, owners) != equipment.pk:
            continue
        batch_id = int(event.object_id)
        assigned.add(batch_id)
        if "equipment_check" in (event.after or {}):
            continue  # a checked choice: its evidence row speaks for it
        if inside(event.occurred_at):
            found.setdefault(
                batch_id, (FailureReviewItem.Source.BATCH_EQUIPMENT, event.occurred_at)
            )
    undated = Batch.objects.filter(equipment=equipment).exclude(pk__in=assigned | evidenced)
    for batch in undated.only("pk", "created_at"):
        if inside(batch.created_at):
            found.setdefault(batch.pk, (FailureReviewItem.Source.BATCH_EQUIPMENT, batch.created_at))
    return sorted(
        ((pk, source, instant) for pk, (source, instant) in found.items()),
        key=lambda row: (row[2], row[0]),
    )


def open_failure_review(*, actor, equipment, failed_event):
    """Open the review of a failed calibration, in the caller's transaction, with the equipment
    row locked. The items are written first and the review is then sealed: the database refuses
    items for a sealed review and a review left unsealed at commit."""
    good = last_accepted_before(equipment, failed_event)
    start = good.performed_on if good else None
    end = failed_event.performed_on
    candidates = use_candidates(equipment, start, end)
    review = FailureReview.objects.create(
        equipment=equipment,
        failed_event=failed_event,
        last_accepted_event=good,
        window_start=start,
        window_end=end,
        opened_by=actor,
    )
    FailureReviewItem.objects.bulk_create(
        FailureReviewItem(review=review, batch_id=batch_id, source=source, used_at=instant)
        for batch_id, source, instant in candidates
    )
    FailureReview.objects.filter(pk=review.pk).update(sealed=True)
    review.sealed = True
    record_event(
        actor=actor,
        action="equipment.failure_review_opened",
        obj=equipment,
        before={},
        after={
            "review": review.pk,
            "failed_event": failed_event.pk,
            "last_accepted_event": good.pk if good else None,
            "window_start": start.isoformat() if start else None,
            "window_end": end.isoformat(),
            "batches": [batch_id for batch_id, _, _ in candidates],
        },
        reason="",
    )
    return review


# ------------------------------------------------------------------ decisions and closing


def _lock(review_id):
    """Equipment first, then the review, as every service does. Both with NO KEY UPDATE, which
    conflicts with itself and with `FOR UPDATE` but not with the key-share locks that foreign
    keys take, so concurrent inserts under them do not deadlock."""
    review = FailureReview.objects.select_related("equipment").get(pk=review_id)
    equipment = Equipment.objects.select_for_update(no_key=True).get(pk=review.equipment_id)
    review = (
        FailureReview.objects.select_for_update(no_key=True)
        .select_related("failed_event")
        .get(pk=review_id)
    )
    review.equipment = equipment
    return equipment, review


STALE_DECISION = (
    "This batch was decided again since you opened the form. Your input is kept: reload the "
    "review, read the latest decision and record yours again."
)
STALE_CLOSE = (
    "A decision changed since you opened the form. Your note is kept: reload the review, read "
    "the decisions as they stand and close it again."
)


def item_state(item):
    """What a person sees of an item when a decision form opens: the id of its latest decision,
    or 0 before any. A decision form carries it, and the service rechecks it under the lock."""
    latest = FailureReviewDecision.objects.filter(item=item).order_by("-pk").first()
    return latest.pk if latest else 0


def decisions_token(review):
    """What a person sees of a review when the closing form opens: the latest decision id of
    every item, as text. The closing carries it and the service rechecks it under the lock."""
    latest = {}
    for item_id, decision_id in FailureReviewDecision.objects.filter(
        item__review=review
    ).values_list("item_id", "pk"):
        latest[item_id] = max(decision_id, latest.get(item_id, 0))
    return "v1:" + ",".join(f"{item_id}:{latest[item_id]}" for item_id in sorted(latest))


@transaction.atomic
def decide_item(*, actor, review_id, item_id, decision, reason, expected_state):
    """Record a decision on one item. Several may be recorded before the review closes, but
    only by someone who saw the item as it stands: `expected_state` is `item_state` as the form
    showed it, required, and checked under the lock."""
    require_role(actor, *ACCEPTANCE_ROLES)
    equipment, review = _lock(review_id)
    if FailureReviewClosure.objects.filter(review=review).exists():
        raise ValidationError("This review is closed. It takes no more decisions.")
    item = FailureReviewItem.objects.filter(pk=item_id, review=review).first()
    if item is None:
        raise ValidationError("This batch is not an item of this review.")
    if expected_state is None or item_state(item) != expected_state:
        raise ValidationError(STALE_DECISION)
    if decision not in FailureReviewDecision.Decision.values:
        raise ValidationError({"decision": "Choose a decision."})
    reason = need_reason(reason)
    row = FailureReviewDecision.objects.create(
        item=item, decision=decision, reason=reason, decided_by=actor
    )
    record_event(
        actor=actor,
        action="equipment.failure_review_decided",
        obj=equipment,
        before={},
        after={"review": review.pk, "item": item.pk, "batch": item.batch_id, "decision": decision},
        reason=reason,
    )
    return row


def items_without_decision(review):
    return review.items.filter(decisions__isnull=True)


@transaction.atomic
def close_review(*, actor, review_id, expected_decisions, note=""):
    """Close a review once every item has a decision, and only on the decisions the closer saw:
    `expected_decisions` is `decisions_token` as the form showed it, required, and checked
    under the lock."""
    require_role(actor, *ACCEPTANCE_ROLES)
    equipment, review = _lock(review_id)
    if FailureReviewClosure.objects.filter(review=review).exists():
        raise ValidationError("This review is already closed.")
    if expected_decisions is None or decisions_token(review) != expected_decisions:
        raise ValidationError(STALE_CLOSE)
    undecided = items_without_decision(review).count()
    if undecided:
        raise ValidationError(
            f"{undecided} item{'s' if undecided != 1 else ''} still need a decision. Decide "
            "every item before closing the review."
        )
    closure = FailureReviewClosure.objects.create(
        review=review, closed_by=actor, note=(note or "").strip()
    )
    record_event(
        actor=actor,
        action="equipment.failure_review_closed",
        obj=equipment,
        before={},
        after={"review": review.pk, "failed_event": review.failed_event_id},
        reason=closure.note,
    )
    return closure


# ------------------------------------------------------------------ return to service


def open_reviews(equipment):
    return FailureReview.objects.filter(equipment=equipment, closure__isnull=True)


def _key_after(day, pk):
    return Q(performed_on__gt=day) | Q(performed_on=day, pk__gt=pk)


def failure_tail(event):
    """The current version of an event: follow its corrections to the last one."""
    while True:
        correction = EquipmentEvent.objects.filter(corrects=event).first()
        if correction is None:
            return event
        event = correction


def failure_resolved(failed):
    """Whether a failed calibration has been followed by an accepted passing calibration, judged
    against the failure and its whole correction chain. The current version of the failure, if a
    correction made it a pass, counts once it is accepted itself; otherwise an accepted passing
    calibration performed after both the failure and its last correction is needed. An
    acceptance from before the failure never stands in. It is judged on the failed calibration
    itself, so a failure recorded before reviews existed, which has none, is held to it too."""
    tail = failure_tail(failed)
    if (
        tail.pk != failed.pk
        and tail.outcome == PASSING
        and CalibrationAcceptance.objects.filter(event=tail).exists()
    ):
        return True
    later = EquipmentEvent.objects.filter(
        equipment=failed.equipment_id,
        kind=CALIBRATION,
        outcome=PASSING,
        corrected_by__isnull=True,
        acceptance__isnull=False,
    )
    return (
        later.filter(_key_after(failed.performed_on, failed.pk))
        .filter(_key_after(tail.performed_on, tail.pk))
        .exists()
    )


def unresolved_failures(equipment):
    """The failed calibrations of the equipment that no accepted passing calibration has
    answered (`failure_resolved`), whether or not a review exists and whether or not a
    correction replaced them. One per chain: a failure corrected by another failure is judged
    as that last one."""
    unresolved = []
    failures = EquipmentEvent.objects.filter(
        equipment=equipment, kind=CALIBRATION, outcome=FAILING
    ).order_by("performed_on", "pk")
    for failed in failures:
        tail = failure_tail(failed)
        if tail.pk != failed.pk and tail.outcome == FAILING:
            continue
        if not failure_resolved(failed):
            unresolved.append(failed)
    return unresolved


def return_blockers(equipment):
    """What stops the equipment returning to service after a failed calibration. Read with the
    equipment row locked. Empty for equipment that never failed."""
    blockers = []
    for review in open_reviews(equipment).select_related("failed_event"):
        undecided = items_without_decision(review).count()
        blockers.append(
            f"The review of the calibration that failed on "
            f"{review.failed_event.performed_on:%Y-%m-%d} is not closed"
            + (
                f" ({undecided} of {review.items.count()} items need a decision)."
                if undecided
                else "."
            )
        )
    covered = set()
    for failed in unresolved_failures(equipment):
        covered.add(failure_tail(failed).pk)
        blockers.append(
            f"The calibration that failed on {failed.performed_on:%Y-%m-%d} has not been "
            "followed by a passing calibration accepted by someone else."
        )
    latest = latest_counted_calibration(equipment)
    if latest is not None and latest.outcome == FAILING and latest.pk not in covered:
        blockers.append(
            f"The latest calibration failed on {latest.performed_on:%Y-%m-%d}. A passing "
            "calibration after it must be recorded and accepted by someone else first."
        )
    return blockers


def review_summary(equipment_ids=None):
    """Counts the lists show: open reviews and their undecided items."""
    reviews = FailureReview.objects.filter(closure__isnull=True)
    if equipment_ids is not None:
        reviews = reviews.filter(equipment_id__in=equipment_ids)
    return reviews.aggregate(open=Count("pk"))


# ------------------------------------------------------------------ what the pages show


def review_rows(review):
    """The items of a review with their latest decision, the result revisions of the batch and
    the issued report versions that contain them. Four queries, whatever the number of items."""
    from analytical.models import ResultRevision
    from reporting.models import ReportVersion

    items = list(
        review.items.select_related("batch__method").prefetch_related("decisions__decided_by")
    )
    batch_ids = [item.batch_id for item in items]
    revisions = dict(
        ResultRevision.objects.filter(batch_id__in=batch_ids)
        .values("batch_id")
        .annotate(n=Count("pk"))
        .values_list("batch_id", "n")
    )
    reports = {}
    versions = (
        ReportVersion.objects.filter(result_revisions__batch_id__in=batch_ids)
        .values_list("result_revisions__batch_id", "pk", "report_id", "number")
        .distinct()
        .order_by("report_id", "number")
    )
    for batch_id, version_id, report_id, number in versions:
        reports.setdefault(batch_id, []).append(
            {"pk": version_id, "report_id": report_id, "label": f"RPT-{report_id:06d} v{number}"}
        )
    for item in items:
        decisions = list(item.decisions.all())  # newest first
        item.latest_decision = decisions[0] if decisions else None
        item.decision_count = len(decisions)
        item.revision_count = revisions.get(item.batch_id, 0)
        item.report_versions = reports.get(item.batch_id, [])
    return items


def review_state(review):
    """'closed', or 'open' with how many items still need a decision."""
    if FailureReviewClosure.objects.filter(review=review).exists():
        return "closed", 0
    return "open", items_without_decision(review).count()
