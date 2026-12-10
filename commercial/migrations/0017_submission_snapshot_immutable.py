from django.db import migrations

# A submitted version is what the client declared. Its payload and identity can never change and
# it can never be deleted. Only the laboratory's review decision is written after submission.
DECISION_COLUMNS = "ARRAY['outcome', 'decided_at', 'decided_by_id', 'decision_note']"
SQL = f"""
CREATE FUNCTION protect_submission_snapshot() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'Submitted versions cannot be deleted' USING ERRCODE = 'check_violation';
  END IF;
  IF (to_jsonb(NEW) - {DECISION_COLUMNS}) IS DISTINCT FROM (to_jsonb(OLD) - {DECISION_COLUMNS}) THEN
    RAISE EXCEPTION 'A submitted version cannot be changed' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER submission_snapshot_immutable BEFORE UPDATE OR DELETE ON commercial_submissionsnapshot
FOR EACH ROW EXECUTE FUNCTION protect_submission_snapshot();
"""
# Reversing drops only the protection. No row is touched, so reversal stays allowed.
REVERSE = """
DROP TRIGGER submission_snapshot_immutable ON commercial_submissionsnapshot;
DROP FUNCTION protect_submission_snapshot();
"""


class Migration(migrations.Migration):
    dependencies = [("commercial", "0016_dispatch_photo")]
    operations = [migrations.RunSQL(SQL, REVERSE)]
