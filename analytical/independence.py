"""Who may not review or release a result, in one place.

A result's author and everyone who shaped it may not review or release it: whoever entered or
submitted the revision, and whoever recorded the calibration evidence it relies on. The review
service (`services._review_context`), the release assembly (`reporting.content.assemble`) and the
figures and lists that say "what you may review or release" all read these two forms of the same
rule, so a figure cannot count what the service would refuse.
"""

from django.db.models import Q

from .calibration import calibration_contributors


def revision_conflict(actor_id, revision):
    """Why `actor_id` may not review or release `revision`: "entered" (entered or submitted it),
    "calibration" (recorded calibration evidence it relies on) or "" (independent)."""
    if actor_id in (revision.entered_by_id, revision.submitted_by_id):
        return "entered"
    if actor_id in calibration_contributors(revision):
        return "calibration"
    return ""


def own_work_q(user, prefix=""):
    """A Q on ResultRevision (reached through `prefix`, for example "revisions__") matching the
    revisions `user` may not review or release: the SQL form of revision_conflict."""
    return (
        Q(**{f"{prefix}entered_by": user})
        | Q(**{f"{prefix}submitted_by": user})
        | Q(**{f"{prefix}calibration_evidence__calibration__created_by_id": user.pk})
        | Q(**{f"{prefix}calibration_evidence__verification__entered_by_id": user.pk})
    )
