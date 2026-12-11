"""Start a draft chain of custody from a packed bottle kit.

A kit lists bottles, not sampling points, so the draft gets one planned sample for each kit line
(each bottle type with the tests it is for), split into several samples when a line holds more
bottles than a sample may hold. Each sample holds one container group with the line's container
type, preservative and volume, and the kit's bottle codes become that sample's planned bottle
codes (`commercial.labels.planned_bottle_groups`). The client then edits the sample details with
the existing tools. A kit has at most one live record: the link is removed only when the draft is
discarded (`submissions.discard_draft`).

One predicate, `startable_kit`, decides whether a person may start from a kit. The page, the form
and the service all use it, and the service runs it again under the locks.
"""

import re
import string
from collections import defaultdict

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from catalog.models import Method, TestDefinition
from core.audit import record_event
from receipt.kit_models import Kit, KitBottle, kit_number
from receipt.models import Client, Project

from . import submissions
from .models import (
    Submission,
    SubmissionBottle,
    SubmissionContainer,
    SubmissionKit,
    SubmissionSample,
)
from .permissions import require_client_user

# The most containers one sample takes (submissions.save_sample).
MAX_SAMPLE_BOTTLES = 20

# A kit number, or one of its bottle codes. The codes are made by receipt.kits.bottle_code: the
# kit number, then a three-digit sequence. ASCII only; case does not matter when typed or scanned.
REFERENCE = re.compile(r"\A(KIT-[0-9]{6,18})(?:-([0-9]{3}))?\Z", re.ASCII | re.IGNORECASE)

UNAVAILABLE = (
    "This kit number or bottle code does not match a kit you can start a custody record from. "
    "Check the number printed on the kit and try again, or contact the laboratory."
)
ALREADY_STARTED = (
    "A custody record was already started from this kit ({number}). "
    "Open it from your submissions. If it is still a draft you can delete it to start again."
)


def parse_reference(text):
    """The kit primary key and bottle code a typed or scanned reference names, or None. Strict:
    surrounding blanks and letter case are ignored, nothing else (so `KIT-0000012` is not a kit)."""
    match = REFERENCE.match((text or "").strip()) if isinstance(text, str) else None
    if match is None:
        return None
    number, sequence = match.group(1).upper(), match.group(2)
    pk = int(number[4:])
    if kit_number(pk) != number:
        return None
    return pk, (f"{number}-{sequence}" if sequence else None)


def _candidate(actor, text):
    """The sealed kit `text` names if it belongs to the actor's own client, without its contents,
    otherwise None. Ownership is part of the first lookup and of the bottle-code check, so an
    unknown reference and another client's kit take the same single query and nothing of the
    other client's kit is read."""
    parsed = parse_reference(text)
    if parsed is None:
        return None
    pk, code = parsed
    kit = (
        Kit.objects.select_related("project__client")
        .filter(pk=pk, sealed=True, project__client_id=actor.client_id)
        .first()
    )
    if kit is None:
        return None
    if code is not None and not KitBottle.objects.filter(kit=kit, code=code).exists():
        return None
    return kit


def _tests_by_id(kit, *, lock):
    """The tests the kit's lines name, with their analytes and methods, as they are now."""
    ids = {test["id"] for line in kit.lines.all() for test in line.tests}
    if lock:
        list(
            Method.objects.select_for_update(no_key=True)
            .filter(pk__in=TestDefinition.objects.filter(pk__in=ids).values("method_id"))
            .order_by("pk")
        )
        queryset = TestDefinition.objects.select_for_update(of=("self",), no_key=True)
    else:
        queryset = TestDefinition.objects
    return {t.pk: t for t in queryset.select_related("analyte", "method").filter(pk__in=ids)}


def _same_values(packed, current):
    return (
        current.analyte.name == packed.get("analyte")
        and current.method.code == packed.get("method_code")
        and current.method.version == packed.get("method_version")
        and current.unit == packed.get("unit")
        and current.matrix == packed.get("matrix")
    )


def _changed_since_packing(kit, tests):
    """Whether the audit trail records any change, after the kit was packed, to a test
    definition, analyte or method a kit packed without durable identifiers names. Every catalog
    edit goes through an audited service, so no recorded change means the same row still has the
    meaning it had."""
    from core.models import AuditEvent

    definitions = {str(test.pk) for test in tests.values()}
    analytes = {str(test.analyte_id) for test in tests.values()}
    methods = {str(test.method_id) for test in tests.values()}
    return (
        AuditEvent.objects.filter(occurred_at__gte=kit.packed_at)
        .filter(
            Q(object_type="catalog.testdefinition", object_id__in=definitions)
            | Q(object_type="catalog.analyte", object_id__in=analytes)
            | Q(object_type="catalog.method", object_id__in=methods)
        )
        .exists()
    )


def _packed_meaning(kit, packed, current, legacy_changed):
    """Whether the test as it is now is the one the kit packed, with the meaning it had.

    A kit packs the analyte and method version rows as well as their names, unit and matrix, and
    all of them must still match: a renamed analyte, or another analyte given the old name and
    repointed onto the same test, is not the packed test. A kit packed before those identifiers
    were recorded (no `analyte_id`/`method_id`) can be checked only against the audit trail: its
    names must match and nothing about its test, analyte or method may have been changed since
    it was packed. Where that cannot be shown the kit is unusable."""
    if not _same_values(packed, current):
        return False
    if "analyte_id" in packed and "method_id" in packed:
        return (
            current.analyte_id == packed["analyte_id"] and current.method_id == packed["method_id"]
        )
    return not legacy_changed


def _line_matrix(kit, line, tests, legacy_changed):
    """The matrix the kit packed for a line, or None when any packed test is gone, retired, no
    longer the packed test, or the packed tests do not share one matrix. The packed snapshot is
    authoritative: the catalog is consulted only to check that the same test can still be
    requested in its original meaning."""
    if not line.tests:
        return None
    for packed in line.tests:
        current = tests.get(packed["id"])
        if (
            current is None
            or not current.is_available
            or not _packed_meaning(kit, packed, current, legacy_changed)
        ):
            return None
    matrices = {packed["matrix"] for packed in line.tests}
    return matrices.pop() if len(matrices) == 1 else None


def line_matrices(kit, tests):
    """{line: matrix or None} for a kit, reading the audit trail only if it holds a legacy line."""
    legacy = any(
        "analyte_id" not in packed or "method_id" not in packed
        for line in kit.lines.all()
        for packed in line.tests
    )
    changed = _changed_since_packing(kit, tests) if legacy else False
    return {line: _line_matrix(kit, line, tests, changed) for line in kit.lines.all()}


def _usable(actor, kit, tests):
    """Whether `actor` may start from `kit` given the current client, project and tests."""
    project = kit.project
    return (
        project.client_id == actor.client_id
        and project.is_active
        and project.client.is_active
        and all(matrix is not None for matrix in line_matrices(kit, tests).values())
    )


def startable_kit(actor, text):
    """The packed kit `text` names when `actor`, a client user, may start a custody record from
    it, otherwise None. Another client's kit, an unknown reference, an inactive project or client
    and a kit whose tests are no longer offered, no longer mean what was packed or do not share a
    matrix all give None, so callers cannot tell them apart. A kit that already has a record is
    still startable here: only its own client can learn that, from `start_custody_record`."""
    if not actor.is_authenticated or not actor.is_active or actor.client_id is None:
        return None
    candidate = _candidate(actor, text)
    if candidate is None:
        return None
    # Only the requesting client's own kit has its contents read.
    kit = (
        Kit.objects.select_related("project__client")
        .prefetch_related("lines__bottles")
        .get(pk=candidate.pk)
    )
    return kit if _usable(actor, kit, _tests_by_id(kit, lock=False)) else None


def _chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _container_text(line):
    """The container description of the draft: the full packed container type, exactly as
    packed. The packed volume and unit are not part of the text; they are carried whole in the
    declaration's bottle facts (`commercial.labels.sample_bottle_facts`) and every display puts
    them in front of the type (`commercial.labels.container_display`)."""
    return line.container_type


@transaction.atomic
def start_custody_record(*, actor, reference, token=None):
    """Create the draft chain of custody for the kit `reference` names and return it.

    Locks follow the existing services: the client, then the project, then the kit (the point two
    simultaneous starts queue on), then the catalog rows the tests depend on. The link, the draft,
    its samples and the audit events are written together."""
    require_client_user(actor)
    kit = startable_kit(actor, reference)
    if kit is None:
        raise ValidationError(UNAVAILABLE)
    project_id = kit.project_id
    # Lock in the established order, then read everything the decision uses afresh.
    Client.objects.select_for_update(no_key=True).get(pk=actor.client_id)
    project = Project.objects.select_for_update(no_key=True).get(pk=project_id)
    kit = (
        Kit.objects.select_for_update(no_key=True, of=("self",))
        .select_related("project__client")
        .prefetch_related("lines__bottles")
        .get(pk=kit.pk)
    )
    tests = _tests_by_id(kit, lock=True)
    if not _usable(actor, kit, tests):
        raise ValidationError(UNAVAILABLE)

    existing = SubmissionKit.objects.select_related("submission").filter(kit=kit).first()
    if existing is not None:
        replay = (
            token is not None
            and existing.submission.token == token
            and existing.submission.client_id == actor.client_id
        )
        if replay:
            return existing.submission  # the same request, sent twice
        raise ValidationError(ALREADY_STARTED.format(number=existing.submission.number))
    if token is not None and Submission.objects.filter(token=token).exists():
        raise ValidationError(UNAVAILABLE)  # a token already used for something else

    matrices = line_matrices(kit, tests)
    submission = submissions.create_submission(
        actor=actor, token=token, project=project, coc_reference=kit.number
    )
    SubmissionKit.objects.create(submission=submission, kit=kit, started_by=actor)

    created = []
    for line in sorted(kit.lines.all(), key=lambda line: line.position):
        bottles = sorted(line.bottles.all(), key=lambda bottle: bottle.sequence)
        matrix = matrices[line]
        parts = list(_chunks(bottles, MAX_SAMPLE_BOTTLES))
        for index, chunk in enumerate(parts):
            suffix = string.ascii_uppercase[index] if len(parts) > 1 else ""
            sample = SubmissionSample.objects.create(
                submission=submission,
                position=len(created) + 1,
                client_sample_id=f"{kit.number}-L{line.position}{suffix}",
                matrix=matrix,
                collector_name="",
                collection_location="",
            )
            sample.tests.set([tests[test["id"]] for test in line.tests])
            SubmissionContainer.objects.create(
                sample=sample,
                description=_container_text(line),
                preservation=line.preservative,
                quantity=len(chunk),
            )
            SubmissionBottle.objects.bulk_create(
                SubmissionBottle(sample=sample, kit_bottle=bottle, position=position)
                for position, bottle in enumerate(chunk, 1)
            )
            created.append(sample)
            record_event(
                actor=actor,
                action="submission.sample_saved",
                obj=submission,
                before={},
                after=submissions._sample_state(sample),
            )
    submissions._bump(submission)
    codes = defaultdict(list)
    for sample in created:
        codes[sample.client_sample_id] = [b.kit_bottle.code for b in sample.kit_bottles.all()]
    record_event(
        actor=actor,
        action="submission.kit_started",
        obj=submission,
        after={"kit": kit.number, "kit_id": kit.pk, "bottle_codes": dict(codes)},
    )
    record_event(
        actor=actor,
        action="receipt.kit.custody_started",
        obj=kit,
        after={
            "submission": submission.number,
            "submission_id": submission.pk,
            "client_user": actor.pk,
        },
    )
    return submission
