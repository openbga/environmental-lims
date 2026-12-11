"""Migration laboratory.0003 on a populated database, and the refusal to reverse it."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from core.models import AuditEvent
from laboratory import calibration
from laboratory.models import CalibrationAcceptance, EquipmentEvent

from .conftest import today
from .test_calibration import accept, record

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE_ACCEPTANCE = [("laboratory", "0002_equipment_use_checks")]
BEFORE_ANALYTICAL = [("analytical", "0016_equipment_use_checks")]
TRIGGERS = (
    "calibration_acceptance_insert_immutable",
    "calibration_acceptance_immutable",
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


def event(people, asset, outcome, kind="calibration", **extra):
    return EquipmentEvent.objects.create(
        equipment=asset,
        kind=kind,
        performed_on=today(),
        performed_by=people["analyst"],
        outcome=outcome,
        recorded_by=people["analyst2"],
        **extra,
    )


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
