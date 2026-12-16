"""Issue client-specific bottle numbers, then bind them once to a field collection."""

import re

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from core.audit import record_event
from receipt.labels import MAX_LABELS, Label
from receipt.models import Client

from .labels import _short
from .models import FieldLabelClaim, FieldLabelSheet
from .permissions import INTAKE_ROLES, require_role


@transaction.atomic
def issue_sheet(*, actor, client, quantity, request_id):
    require_role(actor, *INTAKE_ROLES)
    actor = get_user_model().objects.select_for_update(no_key=True).filter(pk=actor.pk).first()
    if actor is None:
        raise PermissionDenied
    require_role(actor, *INTAKE_ROLES)
    client = (
        Client.objects.select_for_update(no_key=True).filter(pk=client.pk, is_active=True).first()
    )
    if client is None:
        raise ValidationError({"client": "Select an active client."})
    if not 1 <= quantity <= MAX_LABELS:
        raise ValidationError({"quantity": f"Issue between 1 and {MAX_LABELS} labels."})
    sheet, created = FieldLabelSheet.objects.get_or_create(
        request_id=request_id,
        defaults={"issued_by": actor, "client": client, "quantity": quantity},
    )
    if not created:
        if (sheet.client_id, sheet.quantity, sheet.issued_by_id) != (client.pk, quantity, actor.pk):
            raise ValidationError("This form has already issued a sheet. Open a new form.")
        return sheet
    record_event(
        actor=actor,
        action="field_label_sheet.issued",
        obj=sheet,
        after={
            "number": sheet.number,
            "client_id": client.pk,
            "client_name": client.name,
            "quantity": quantity,
            "issued_at": sheet.issued_at.isoformat(),
        },
    )
    return sheet


_FIELD_CODE = re.compile(r"FLD-([0-9]{6,19})-([0-9]{3})", re.ASCII | re.IGNORECASE)


def collection_codes(values, quantity):
    """Accept either a complete physical bottle list or no preprinted labels at all."""
    if values is None:
        return []
    if not 1 <= quantity <= 20 or len(values) != quantity:
        raise ValidationError({"field_labels": "Enter one field label code for every bottle."})
    codes = []
    for position, value in enumerate(values, 1):
        value = value.strip()
        match = _FIELD_CODE.fullmatch(value)
        if (
            not match
            or not 0 < int(match[1]) < 2**63
            or match[1] != f"{int(match[1]):06d}"
            or not 1 <= int(match[2]) <= MAX_LABELS
        ):
            raise ValidationError({"field_labels": f"Bottle {position} needs a complete FLD code."})
        code = value.upper()
        if code in codes:
            raise ValidationError({"field_labels": f"Bottle {position} repeats an earlier code."})
        codes.append(code)
    return codes


def _assign_codes(*, client_id, collection, codes):
    """Under the new delivery's transaction, lock every sheet in the same order."""
    slots = [tuple(map(int, code.split("-")[1:])) for code in codes]
    sheets = {
        sheet.pk: sheet
        for sheet in FieldLabelSheet.objects.select_for_update()
        .filter(client_id=client_id, pk__in={key for key, _ in slots})
        .order_by("pk")
    }
    taken = set(
        FieldLabelClaim.objects.filter(sheet_id__in=sheets).values_list("sheet_id", "sequence")
    )
    claims = []
    for position, (key, sequence) in enumerate(slots, 1):
        if key not in sheets or sequence > sheets[key].quantity or (key, sequence) in taken:
            # Unknown, out-of-range, other-client and assigned codes disclose no other record.
            raise ValidationError(
                {"field_labels": f"Bottle {position} code unavailable. Check with intake."}
            )
        claims.append(
            FieldLabelClaim(
                sheet_id=key, sequence=sequence, collection=collection, position=position
            )
        )
    FieldLabelClaim.objects.bulk_create(claims)


def sheet_bottles(sheet):
    """Show assignments in printed order. A replaced declaration never frees a label."""
    assigned = {
        claim.sequence: claim.collection for claim in sheet.claims.select_related("collection")
    }
    for sequence in range(1, sheet.quantity + 1):
        yield sheet.bottle_code(sequence), assigned.get(sequence)


def unused_labels(sheet):
    labels = [
        Label(
            code=code,
            heading="Field bottle · use once",
            sample_id="",
            detail=_short(sheet.client.name, 40),
            collected="",
            extra=f"Client {sheet.client_id} · Unassigned at printing",
        )
        for code, collection in sheet_bottles(sheet)
        if collection is None
    ]
    if not labels:
        raise ValidationError("Every number on this sheet has already been assigned.")
    return labels
