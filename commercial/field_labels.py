"""Issue client-specific bottle numbers without creating a sample or starting custody."""

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from core.audit import record_event
from receipt.labels import MAX_LABELS, Label
from receipt.models import Client

from .labels import _short
from .models import FieldLabelSheet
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
