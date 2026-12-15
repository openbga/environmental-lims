"""Synthetic register thermometers with calibrations, for receipt correction tests."""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Group
from django.utils import timezone

from accounts.models import User
from laboratory import calibration, equipment
from laboratory.models import Equipment


def _person(name, role):
    user, created = User.objects.get_or_create(
        username=name, defaults={"email": f"{name}@example.invalid"}
    )
    if created:
        user.set_password("test-password-729!")
        user.save()
        user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def recorder():
    return _person("thermometer-analyst", "analyst")


def acceptor():
    return _person("thermometer-reviewer", "reviewer")


def calibrate(asset, correction="0.4", *, accept=True, outcome="acceptable", days_ago=0):
    """Record (and by default accept) a calibration of `asset` with `correction` in °C."""
    event = equipment.record_equipment_event(
        actor=recorder(),
        equipment_id=asset.pk,
        kind="calibration",
        performed_on=timezone.localdate() - timedelta(days=days_ago),
        performed_by=recorder(),
        outcome=outcome,
        reference=f"SYN-CAL-{asset.asset_id}",
        temperature_correction=None if correction is None else Decimal(correction),
    )
    if accept and outcome == "acceptable":
        calibration.accept_calibration(actor=acceptor(), equipment_id=asset.pk, event_id=event.pk)
    return event


def thermometer(asset_id="SYN-TH-01", correction="0.4", *, equipment_type="thermometer", **kw):
    """An in-service register thermometer with one calibration (accepted unless accept=False)."""
    asset = Equipment.objects.create(
        asset_id=asset_id,
        name="Synthetic receipt thermometer",
        equipment_type=equipment_type,
        location="Sample receiving",
        created_by=acceptor(),
    )
    if correction is not False:
        calibrate(asset, correction, **kw)
    return asset
