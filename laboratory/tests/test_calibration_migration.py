"""Migration laboratory.0003 on a populated database, and the refusal to reverse it."""

from datetime import timedelta

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from core.models import AuditEvent
from laboratory import calibration
from laboratory.models import CalibrationAcceptance, Equipment, EquipmentEvent

from .conftest import today
from .test_calibration import accept, record

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE_ACCEPTANCE = [("laboratory", "0002_equipment_use_checks")]
BEFORE_ANALYTICAL = [("analytical", "0016_equipment_use_checks")]
TRIGGERS = (
    "calibration_acceptance_insert_immutable",
    "calibration_acceptance_immutable",
    "calibration_acceptance_chain_immutable",
    "failure_review_immutable",
    "failure_review_sealed_immutable",
    "failure_review_item_insert_immutable",
    "failure_review_item_immutable",
    "failure_review_decision_insert_immutable",
    "failure_review_decision_immutable",
    "failure_review_closure_insert_immutable",
    "failure_review_closure_immutable",
)
LEGACY = "equipment.calibration_accepted_legacy"


def trigger_count():
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM pg_trigger WHERE tgname = ANY(%s)", [list(TRIGGERS)])
        return cursor.fetchone()[0]


def latest():
    return MigrationExecutor(connection).loader.graph.leaf_nodes()


def event(people, asset, outcome, kind="calibration", performed_on=None, corrects=None, **extra):
    """Insert an event while the database is at the schema before 0003, through the model as it
    was then: the current model has columns added later (0004's temperature correction). Returns
    a current model instance holding only its key, to read after migrating forward."""
    state = MigrationExecutor(connection).loader.project_state(BEFORE_ACCEPTANCE)
    row = state.apps.get_model("laboratory", "EquipmentEvent").objects.create(
        equipment_id=asset.pk,
        kind=kind,
        performed_on=performed_on or today(),
        performed_by_id=people["analyst"].pk,
        outcome=outcome,
        recorded_by_id=people["analyst2"].pk,
        corrects_id=corrects.pk if corrects else None,
        **extra,
    )
    return EquipmentEvent(pk=row.pk)


def test_calibrations_recorded_before_acceptance_count_as_accepted_with_an_audit_entry(
    people, asset
):
    MigrationExecutor(connection).migrate(BEFORE_ACCEPTANCE)
    passing = event(people, asset, "acceptable")
    wrong = event(people, asset, "acceptable")
    fixed = event(people, asset, "acceptable", corrects=wrong, correction_reason="Wrong date.")
    failed = event(people, asset, "not_acceptable")
    maintenance = event(people, asset, "completed", kind="maintenance")
    MigrationExecutor(connection).migrate(latest())
    accepted = set(CalibrationAcceptance.objects.values_list("event_id", flat=True))
    assert accepted == {passing.pk, wrong.pk, fixed.pk}
    assert failed.pk not in accepted and maintenance.pk not in accepted
    for row in CalibrationAcceptance.objects.all():
        assert row.basis == "legacy" and row.accepted_by_id is None
    audits = AuditEvent.objects.filter(action=LEGACY)
    assert audits.count() == 3
    entry = audits.get(after__event=passing.pk)
    assert entry.actor == people["analyst2"]  # attributed to who recorded the calibration
    assert entry.object_id == str(asset.pk)
    assert entry.after["basis"] == "legacy"
    assert "counted as accepted" in entry.reason
    # the use check counts them
    from laboratory.equipment import check_use

    asset.refresh_from_db()
    assert "no calibration recorded" not in " ".join(check_use(asset, today=today()).reasons)
    assert calibration.latest_counted_calibration(asset) == failed
    # reversing would drop the legacy acceptances and date them again on reapply: refused
    with pytest.raises(RuntimeError, match="counted as accepted when acceptance was introduced"):
        MigrationExecutor(connection).migrate(BEFORE_ACCEPTANCE)
    # Later migrations (laboratory.0004, receipt.0017) were reversed before the refusal.
    MigrationExecutor(connection).migrate(latest())
    assert CalibrationAcceptance.objects.count() == 3
    assert AuditEvent.objects.filter(action=LEGACY).count() == 3
    assert trigger_count() == len(TRIGGERS)


@pytest.mark.parametrize(
    "target", [BEFORE_ACCEPTANCE, BEFORE_ANALYTICAL], ids=["lab", "analytical"]
)
@pytest.mark.parametrize("history", ["acceptance", "review", "legacy"])
def test_a_refused_reversal_keeps_acceptances_reviews_and_triggers(people, asset, target, history):
    if history == "acceptance":
        accept(people, record(people, asset))
    elif history == "review":
        record(people, asset, outcome="not_acceptable")
    else:  # counted as accepted by the upgrade, no person involved
        MigrationExecutor(connection).migrate(BEFORE_ACCEPTANCE)
        event(people, asset, "acceptable")
        MigrationExecutor(connection).migrate(latest())
    with pytest.raises(RuntimeError, match="Reversing analytical.0017 would discard"):
        MigrationExecutor(connection).migrate(target)
    # Later migrations (laboratory.0004, receipt.0017) were reversed before the refusal.
    MigrationExecutor(connection).migrate(latest())
    assert trigger_count() == len(TRIGGERS)
    assert "laboratory_failurereview" in connection.introspection.table_names()
    assert CalibrationAcceptance.objects.count() == (1 if history != "review" else 0)
    # work continues
    later = record(people, asset, by="reviewer")
    assert accept(people, later, by="admin")


def test_reversal_with_nothing_recorded_works_and_reapplies(people, asset):
    MigrationExecutor(connection).migrate(BEFORE_ACCEPTANCE)
    assert trigger_count() == 0
    assert "laboratory_failurereview" not in connection.introspection.table_names()
    MigrationExecutor(connection).migrate(latest())
    assert trigger_count() == len(TRIGGERS)


def test_a_failure_recorded_before_the_upgrade_is_held_to_the_same_rule_without_a_review(
    people, asset
):
    """A pre-upgrade failure has no review, by design. After upgrading, a passing correction of
    it that nobody accepted must not let the equipment return on a legacy acceptance from before
    the failure."""
    from django.core.exceptions import ValidationError

    from laboratory import equipment as service
    from laboratory.equipment import check_use
    from laboratory.models import FailureReview

    MigrationExecutor(connection).migrate(BEFORE_ACCEPTANCE)
    before = event(people, asset, "acceptable", performed_on=today() - timedelta(days=10))
    failed = event(people, asset, "not_acceptable", performed_on=today() - timedelta(days=3))
    MigrationExecutor(connection).migrate(latest())
    assert before.acceptance.basis == "legacy" and not FailureReview.objects.exists()
    asset.refresh_from_db()
    service.set_status(
        actor=people["reviewer"],
        equipment_id=asset.pk,
        expected_revision=asset.revision,
        status="out_of_service",
        reason="The old failure.",
    )
    pass_instead = record(
        people,
        asset,
        by="analyst2",
        on=today() - timedelta(days=3),
        corrects_id=failed.pk,
        correction_reason="The failure was a transcription error.",
    )
    assert not FailureReview.objects.exists()  # no retrospective reviews
    asset.refresh_from_db()
    with pytest.raises(ValidationError, match="has not been followed by a passing calibration"):
        service.set_status(
            actor=people["reviewer"],
            equipment_id=asset.pk,
            expected_revision=asset.revision,
            status="in_service",
            reason="Back.",
        )
    asset.refresh_from_db()
    Equipment.objects.filter(pk=asset.pk).update(status="in_service")
    asset.refresh_from_db()
    reasons = " ".join(check_use(asset, today=today()).reasons)
    assert "failed on" in reasons and "has not been followed by a passing calibration" in reasons
    accept(people, pass_instead, by="admin")
    assert check_use(asset, today=today()).passed
