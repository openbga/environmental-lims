"""The accepted declaration and subsequent signed-in actions visible to both sides."""

from datetime import UTC
from hashlib import sha256

from django.db.models import Q

from . import custody_pdf, direct_handover, field_dispatch, sampler_transfers
from .models import FieldCustodyFile, SubmissionSnapshot
from .selectors import history

TITLES = {
    **sampler_transfers.TITLES,
    field_dispatch.DISPATCH_ACTION: "Handed to carrier",
    direct_handover.DIRECT_HANDOVER_ACTION: "Handed to laboratory intake",
}
INTEGRITY_FAILED = "This field custody record failed its integrity check. Contact the laboratory."


def _actions(snapshot):
    """Use one database snapshot and project only the portal's public handover fields."""
    condition = Q(action__in=TITLES, after__snapshot_id=str(snapshot.pk)) | Q(
        action=direct_handover.RECEIPT_ACTION,
        after__snapshot=snapshot.number,
        after__has_key="direct_handover",
    )
    events = list(
        history(snapshot.submission)
        .filter(condition)
        .order_by("occurred_at", "id")
        .only("id", "action", "after", "occurred_at", "reason")
        .select_related(None)[: custody_pdf.MAX_MANIFEST_ITEMS + 1]
    )
    if len(events) > custody_pdf.MAX_MANIFEST_ITEMS:
        raise custody_pdf.CustodySheetTooLarge
    # Claims and their resolutions share a reference even if the recorded times coincide.
    statuses = {}
    for row in sampler_transfers.transfers(snapshot.submission, snapshot.pk, events=events):
        statuses[str(row.offer.pk)] = (
            "Confirmed"
            if row.receipt
            else "Withdrawn"
            if row.withdrawal
            else "Awaiting confirmation"
        )
    direct_ids = {
        str(event.pk) for event in events if event.action == direct_handover.DIRECT_HANDOVER_ACTION
    }
    for event in events:
        data = event.after
        action = {
            "id": str(event.pk),
            "recorded": event.occurred_at.astimezone(UTC).isoformat(" ", "milliseconds"),
        }
        if event.action == direct_handover.RECEIPT_ACTION:
            receipt = data["direct_handover"]
            if receipt["handover_id"] not in direct_ids:
                continue
            yield {
                **action,
                "title": "Laboratory confirmed direct handover",
                "sampler_name": receipt["receiver_name"],
                "handover_id": receipt["handover_id"],
                "received_at": receipt["received_at"],
                "seal_condition": receipt["seal_condition"],
                "containers": [
                    (code, bottle["lab_label"], bottle["condition"])
                    for code, bottle in receipt["bottles"].items()
                ],
            }
            continue
        yield {
            **action,
            "title": TITLES[event.action],
            "status": statuses.get(str(event.pk)),
            "withdrawal": event.reason if event.action == sampler_transfers.WITHDRAWN else "",
            **{
                key: data[key]
                for key in (
                    "sampler_name",
                    "field_device_name",
                    "sender_name",
                    "receiver_name",
                    "transfer_id",
                    "bottle_codes",
                    "condition",
                    "seal_numbers",
                    "carrier",
                    "tracking",
                    "handed_over_at",
                    "offset_minutes",
                )
                if key in data
            },
        }


def _checked(copy):
    content = bytes(copy.content)
    if sha256(content).hexdigest() != copy.sha256:
        raise custody_pdf.CustodySheetIntegrityError(INTEGRITY_FAILED)
    return content


def record_bytes(snapshot, *, persist, copy_id=None):
    """Read an authorized saved copy, or take a new cut of the append-only history."""
    if snapshot.outcome != SubmissionSnapshot.Outcome.ACCEPTED:
        raise FieldCustodyFile.DoesNotExist
    copies = snapshot.field_custody_files
    if copy_id is not None:
        return _checked(copies.get(pk=copy_id))
    actions = list(_actions(snapshot))
    if not actions:
        raise FieldCustodyFile.DoesNotExist
    ids = [action["id"] for action in actions]
    try:
        copy = copies.get(action_count=len(actions))
    except FieldCustodyFile.DoesNotExist:
        content = custody_pdf.render_field_record(snapshot, actions)
        if not persist:
            return content
        # Render before inserting. Concurrent requests for this history keep the first bytes.
        copy, _ = copies.get_or_create(
            action_count=len(actions),
            defaults={"content": content, "sha256": sha256(content).hexdigest(), "event_ids": ids},
        )
    if copy.event_ids != ids:
        raise custody_pdf.CustodySheetIntegrityError(INTEGRITY_FAILED)
    return _checked(copy)
