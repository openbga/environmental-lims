"""Independent acceptance of calibrations and the review after a failed calibration.

Calibrations recorded before acceptance existed count as accepted: this migration gives each
passing one a `legacy` acceptance and an audit entry that says so; PostgreSQL then refuses any
new `legacy` acceptance (the backfill runs before the triggers exist and restores load data
before them). Acceptances and review records are history: PostgreSQL refuses to change or delete
them, refuses a review's items once it is sealed (a flag that only goes from false to true,
checked at commit, the mechanism of packed kits) and refuses decisions after a closure and a
closure while an item lacks one. The trigger intent follows OpenBGA QM LIMS
(openbga/qm-lims at commit dcf1345, AGPL-3.0-only, same copyright notice), without signatures."""

import django.db.models.deletion
from django.conf import settings
from django.db import OperationalError, migrations, models
from django.utils import timezone

LEGACY_ACTION = "equipment.calibration_accepted_legacy"
LEGACY_REASON = "Recorded before independent acceptance existed; counted as accepted."


def backfill_legacy_acceptances(apps, schema_editor):
    alias = schema_editor.connection.alias
    events = apps.get_model("laboratory", "EquipmentEvent")
    acceptances = apps.get_model("laboratory", "CalibrationAcceptance")
    audit = apps.get_model("core", "AuditEvent")
    already = {
        str((after or {}).get("event"))
        for after in audit.objects.using(alias)
        .filter(action=LEGACY_ACTION)
        .values_list("after", flat=True)
    }
    accepted_at = timezone.now()
    pending = (
        events.objects.using(alias)
        .filter(kind="calibration", outcome="acceptable", acceptance__isnull=True)
        .order_by("pk")
        .values_list("pk", "equipment_id", "recorded_by_id")
    )
    for event_id, equipment_id, recorder_id in list(pending):
        acceptance = acceptances.objects.using(alias).create(
            event_id=event_id, basis="legacy", accepted_at=accepted_at
        )
        if str(event_id) in already:
            continue
        audit.objects.using(alias).create(
            actor_id=recorder_id,
            action=LEGACY_ACTION,
            object_type="laboratory.equipment",
            object_id=str(equipment_id),
            after={"event": event_id, "acceptance": acceptance.pk, "basis": "legacy"},
            reason=LEGACY_REASON,
        )


def refuse_reversal_with_history(apps, schema_editor):
    """Reversal would drop acceptances and failure reviews with their decisions while their audit
    events stay, and a reapplied migration would date the legacy acceptances again. Any acceptance
    (those counted as accepted at the upgrade included) or review refuses the reversal. Reversal
    needs the application stopped: the tables are locked with a short timeout and a busy system
    is reported, with no recorded data lost either way."""
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        try:
            cursor.execute(
                "LOCK TABLE laboratory_calibrationacceptance, laboratory_failurereview, "
                "laboratory_failurereviewitem, laboratory_failurereviewdecision, "
                "laboratory_failurereviewclosure IN ACCESS EXCLUSIVE MODE"
            )
        except OperationalError:
            raise RuntimeError(
                "Calibration acceptance or failure review work is in progress. Stop the "
                "application, then reverse again."
            ) from None
    alias = connection.alias
    if (
        apps.get_model("laboratory", "CalibrationAcceptance").objects.using(alias).exists()
        or apps.get_model("laboratory", "FailureReview").objects.using(alias).exists()
    ):
        raise RuntimeError(
            "Keep the calibration acceptance and failure review schema to preserve accepted "
            "calibrations (including those counted as accepted when acceptance was introduced), "
            "reviews and their decisions. Stop the application before reversing any migration."
        )


TRIGGERS = """
-- Independence of an acceptance: nobody who recorded, or is named as performing, the event or
-- any event it corrects (back through the whole correction chain) accepts it. The correction link
-- is a deferred foreign key, so a chain can be incomplete when an acceptance is inserted: that is
-- refused at insert, and the same rule runs again at commit in a deferred constraint trigger,
-- when every event of the transaction exists.
CREATE FUNCTION calibration_acceptance_chain_problem(event_id bigint, person_id bigint)
RETURNS text AS $$
DECLARE
  problem text;
BEGIN
  WITH RECURSIVE chain(id, recorded_by_id, performed_by_id, corrects_id) AS (
    SELECT e.id, e.recorded_by_id, e.performed_by_id, e.corrects_id
    FROM laboratory_equipmentevent e WHERE e.id = event_id
    UNION ALL
    SELECT p.id, p.recorded_by_id, p.performed_by_id, p.corrects_id
    FROM laboratory_equipmentevent p JOIN chain c ON p.id = c.corrects_id
  )
  SELECT CASE
    WHEN EXISTS (
      SELECT 1 FROM chain c
      WHERE c.corrects_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM laboratory_equipmentevent p WHERE p.id = c.corrects_id)
    ) THEN 'incomplete'
    WHEN EXISTS (
      SELECT 1 FROM chain c WHERE c.recorded_by_id = person_id OR c.performed_by_id = person_id
    ) THEN 'not independent'
  END INTO problem;
  RETURN problem;
END;
$$ LANGUAGE plpgsql STABLE;
CREATE FUNCTION check_calibration_acceptance() RETURNS trigger AS $$
DECLARE
  problem text;
BEGIN
  IF TG_OP = 'INSERT' AND TG_WHEN = 'BEFORE' THEN
    IF NEW.basis = 'legacy' THEN
      RAISE EXCEPTION 'Legacy acceptances were created by the migration for calibrations recorded before it; nothing recorded since can have one'
        USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (
      SELECT 1 FROM laboratory_equipmentevent e
      WHERE e.id = NEW.event_id AND e.kind = 'calibration' AND e.outcome = 'acceptable'
    ) THEN
      RAISE EXCEPTION 'Only a passing calibration is accepted' USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  IF NEW.basis = 'independent' THEN
    problem := calibration_acceptance_chain_problem(NEW.event_id, NEW.accepted_by_id);
    IF problem = 'incomplete' AND TG_WHEN = 'BEFORE' THEN
      RAISE EXCEPTION 'A calibration is accepted only once the calibration it corrects exists'
        USING ERRCODE = 'check_violation';
    ELSIF problem = 'not independent' OR problem = 'incomplete' THEN
      RAISE EXCEPTION 'A calibration is accepted by someone other than who recorded or performed it or an event it corrects'
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER calibration_acceptance_insert_immutable BEFORE INSERT
ON laboratory_calibrationacceptance FOR EACH ROW EXECUTE FUNCTION check_calibration_acceptance();
CREATE CONSTRAINT TRIGGER calibration_acceptance_chain_immutable AFTER INSERT
ON laboratory_calibrationacceptance DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION check_calibration_acceptance();
CREATE TRIGGER calibration_acceptance_immutable BEFORE UPDATE OR DELETE
ON laboratory_calibrationacceptance FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation();

-- A review is open from the INSERT that creates it until the service seals it, in the same
-- transaction. Items may be inserted only into a visible, unsealed review; the deferred
-- constraint trigger refuses to commit a review left unsealed; the only update a review accepts
-- is `sealed` from false to true.
CREATE FUNCTION protect_failure_review() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND OLD.sealed = false AND NEW.sealed = true
     AND (to_jsonb(NEW) - 'sealed') = (to_jsonb(OLD) - 'sealed') THEN
    RETURN NEW;
  END IF;
  RAISE EXCEPTION 'Historical records cannot be updated or deleted';
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER failure_review_immutable BEFORE UPDATE OR DELETE ON laboratory_failurereview
FOR EACH ROW EXECUTE FUNCTION protect_failure_review();
CREATE FUNCTION require_sealed_failure_review() RETURNS trigger AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM laboratory_failurereview WHERE id = NEW.id AND sealed) THEN
    RAISE EXCEPTION 'A failure review must be sealed before its transaction commits'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NULL;
END;
$$ LANGUAGE plpgsql;
CREATE CONSTRAINT TRIGGER failure_review_sealed_immutable AFTER INSERT
ON laboratory_failurereview DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION require_sealed_failure_review();
CREATE FUNCTION protect_sealed_failure_review() RETURNS trigger AS $$
DECLARE
  review_sealed boolean;
BEGIN
  SELECT sealed INTO review_sealed FROM laboratory_failurereview WHERE id = NEW.review_id;
  IF NOT FOUND OR review_sealed THEN
    RAISE EXCEPTION 'A failure review takes items only in the transaction that opens it'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER failure_review_item_insert_immutable BEFORE INSERT
ON laboratory_failurereviewitem FOR EACH ROW EXECUTE FUNCTION protect_sealed_failure_review();
CREATE TRIGGER failure_review_item_immutable BEFORE UPDATE OR DELETE
ON laboratory_failurereviewitem FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation();

-- Decisions go only to the items of a sealed, unclosed review. A decision takes a shared lock
-- on its review and a closure an exclusive one before they look, so a decision and a closure
-- running at the same moment wait for each other: a decision cannot commit after a closure, and
-- a closure cannot commit while an item's first decision is still in flight.
CREATE FUNCTION check_failure_review_decision() RETURNS trigger AS $$
DECLARE
  review_id_found bigint;
  review_sealed boolean;
BEGIN
  SELECT r.id, r.sealed INTO review_id_found, review_sealed
  FROM laboratory_failurereviewitem i
  JOIN laboratory_failurereview r ON r.id = i.review_id
  WHERE i.id = NEW.item_id
  FOR SHARE OF r;
  IF NOT FOUND OR NOT review_sealed THEN
    RAISE EXCEPTION 'A decision belongs to an item of a sealed failure review'
      USING ERRCODE = 'check_violation';
  END IF;
  IF EXISTS (SELECT 1 FROM laboratory_failurereviewclosure c WHERE c.review_id = review_id_found) THEN
    RAISE EXCEPTION 'A closed failure review takes no more decisions'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER failure_review_decision_insert_immutable BEFORE INSERT
ON laboratory_failurereviewdecision FOR EACH ROW EXECUTE FUNCTION check_failure_review_decision();
CREATE TRIGGER failure_review_decision_immutable BEFORE UPDATE OR DELETE
ON laboratory_failurereviewdecision FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation();

-- A review closes only when every item has a decision, and only once.
CREATE FUNCTION check_failure_review_closure() RETURNS trigger AS $$
BEGIN
  PERFORM 1 FROM laboratory_failurereview WHERE id = NEW.review_id AND sealed FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'Only a sealed failure review is closed' USING ERRCODE = 'check_violation';
  END IF;
  IF EXISTS (
    SELECT 1 FROM laboratory_failurereviewitem i
    WHERE i.review_id = NEW.review_id AND NOT EXISTS (
      SELECT 1 FROM laboratory_failurereviewdecision d WHERE d.item_id = i.id
    )
  ) THEN
    RAISE EXCEPTION 'Every item needs a decision before the failure review is closed'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER failure_review_closure_insert_immutable BEFORE INSERT
ON laboratory_failurereviewclosure FOR EACH ROW EXECUTE FUNCTION check_failure_review_closure();
CREATE TRIGGER failure_review_closure_immutable BEFORE UPDATE OR DELETE
ON laboratory_failurereviewclosure FOR EACH ROW EXECUTE FUNCTION prevent_record_mutation();
"""

TRIGGERS_REVERSE = """
DROP TRIGGER failure_review_closure_immutable ON laboratory_failurereviewclosure;
DROP TRIGGER failure_review_closure_insert_immutable ON laboratory_failurereviewclosure;
DROP FUNCTION check_failure_review_closure();
DROP TRIGGER failure_review_decision_immutable ON laboratory_failurereviewdecision;
DROP TRIGGER failure_review_decision_insert_immutable ON laboratory_failurereviewdecision;
DROP FUNCTION check_failure_review_decision();
DROP TRIGGER failure_review_item_immutable ON laboratory_failurereviewitem;
DROP TRIGGER failure_review_item_insert_immutable ON laboratory_failurereviewitem;
DROP FUNCTION protect_sealed_failure_review();
DROP TRIGGER failure_review_sealed_immutable ON laboratory_failurereview;
DROP FUNCTION require_sealed_failure_review();
DROP TRIGGER failure_review_immutable ON laboratory_failurereview;
DROP FUNCTION protect_failure_review();
DROP TRIGGER calibration_acceptance_immutable ON laboratory_calibrationacceptance;
DROP TRIGGER calibration_acceptance_chain_immutable ON laboratory_calibrationacceptance;
DROP TRIGGER calibration_acceptance_insert_immutable ON laboratory_calibrationacceptance;
DROP FUNCTION check_calibration_acceptance();
DROP FUNCTION calibration_acceptance_chain_problem(bigint, bigint);
"""


class Migration(migrations.Migration):
    dependencies = [
        ("analytical", "0016_equipment_use_checks"),
        ("laboratory", "0002_equipment_use_checks"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="FailureReview",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("window_start", models.DateField(blank=True, null=True)),
                ("window_end", models.DateField()),
                ("opened_at", models.DateTimeField(auto_now_add=True)),
                ("sealed", models.BooleanField(default=False)),
                (
                    "equipment",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="failure_reviews",
                        to="laboratory.equipment",
                    ),
                ),
                (
                    "failed_event",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="failure_review",
                        to="laboratory.equipmentevent",
                    ),
                ),
                (
                    "last_accepted_event",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="laboratory.equipmentevent",
                    ),
                ),
                (
                    "opened_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ["-opened_at", "-pk"],
            },
        ),
        migrations.CreateModel(
            name="FailureReviewClosure",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("closed_at", models.DateTimeField(auto_now_add=True)),
                ("note", models.TextField(blank=True)),
                (
                    "closed_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "review",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="closure",
                        to="laboratory.failurereview",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="FailureReviewItem",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "source",
                    models.CharField(
                        choices=[
                            ("use_evidence", "Use check evidence"),
                            ("batch_equipment", "Equipment recorded on the batch"),
                            (
                                "uncertain_label",
                                "Recorded under an asset ID that more than one instrument has carried",
                            ),
                        ],
                        max_length=15,
                    ),
                ),
                ("used_at", models.DateTimeField()),
                ("assignment", models.CharField(max_length=60)),
                (
                    "batch",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="failure_review_items",
                        to="analytical.batch",
                    ),
                ),
                (
                    "review",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="items",
                        to="laboratory.failurereview",
                    ),
                ),
            ],
            options={
                "ordering": ["used_at", "pk"],
            },
        ),
        migrations.CreateModel(
            name="FailureReviewDecision",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "decision",
                    models.CharField(
                        choices=[
                            ("not_affected", "Results not affected"),
                            ("affected", "Results affected: follow-up needed"),
                        ],
                        max_length=12,
                    ),
                ),
                ("reason", models.TextField()),
                ("decided_at", models.DateTimeField(auto_now_add=True)),
                (
                    "decided_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "item",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="decisions",
                        to="laboratory.failurereviewitem",
                    ),
                ),
            ],
            options={
                "ordering": ["-pk"],
            },
        ),
        migrations.CreateModel(
            name="CalibrationAcceptance",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "basis",
                    models.CharField(
                        choices=[
                            ("independent", "Accepted by a second person"),
                            ("legacy", "Recorded before acceptance existed"),
                        ],
                        max_length=11,
                    ),
                ),
                ("accepted_at", models.DateTimeField()),
                ("note", models.TextField(blank=True)),
                (
                    "accepted_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "event",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="acceptance",
                        to="laboratory.equipmentevent",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("accepted_by__isnull", True), ("basis", "legacy")),
                            models.Q(("accepted_by__isnull", False), ("basis", "independent")),
                            _connector="OR",
                        ),
                        name="lab_calibration_acceptance_basis",
                    )
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="failurereview",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("window_start__isnull", True),
                    ("window_start__lte", models.F("window_end")),
                    _connector="OR",
                ),
                name="lab_failure_review_window",
            ),
        ),
        migrations.AddConstraint(
            model_name="failurereviewitem",
            constraint=models.UniqueConstraint(
                fields=("review", "assignment"), name="lab_failure_review_item_once"
            ),
        ),
        migrations.AddConstraint(
            model_name="failurereviewdecision",
            constraint=models.CheckConstraint(
                condition=models.Q(("reason__regex", "^\\s*$"), _negated=True),
                name="lab_failure_review_decision_reason",
            ),
        ),
        migrations.RunPython(backfill_legacy_acceptances, migrations.RunPython.noop),
        migrations.RunSQL(TRIGGERS, TRIGGERS_REVERSE),
        # Last, so that reversing runs this guard before it drops anything.
        migrations.RunPython(migrations.RunPython.noop, refuse_reversal_with_history),
    ]
