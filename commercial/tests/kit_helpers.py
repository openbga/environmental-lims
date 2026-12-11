"""Helpers for the tests of custody records started from packed kits."""

from decimal import Decimal

from catalog.models import BottleType
from catalog.services import save_bottle_type
from commercial import kit_custody
from commercial.labels import planned_bottle_groups
from receipt.kits import pack_kit, save_kit_template


def bottle(lab, code, tests, *, volume="1", unit="L", preservative="None"):
    instance = BottleType.objects.create(
        code=code,
        name=f"Synthetic {code}",
        container_type="Amber glass",
        preservative=preservative,
        nominal_volume=Decimal(volume),
        volume_unit=unit,
    )
    save_bottle_type(actor=lab["admin"], instance=instance, reason="Synthetic", tests=tests)
    return instance


def pack(lab, key, lines, *, name="Quarterly"):
    template, _ = save_kit_template(
        actor=lab["pm"], project=lab[key]["project"], name=name, lines=lines
    )
    return pack_kit(actor=lab["pm"], template=template)


def start(lab, kit, key="a", reference=None, **kwargs):
    return kit_custody.start_custody_record(
        actor=lab[key]["user"], reference=reference or kit.number, **kwargs
    )


def codes(sample):
    return [code for _, group in planned_bottle_groups(sample) for _, code in group]
