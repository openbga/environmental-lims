from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser, Group
from django.core.exceptions import PermissionDenied, ValidationError

from accounts.models import User
from commercial import field_devices
from commercial.models import FieldDevice
from core.models import AuditEvent
from receipt.models import Client

from .test_concurrency import race

pytestmark = pytest.mark.django_db


@pytest.fixture
def sampler():
    client = Client.objects.create(name="Example Utilities")
    return User.objects.create_user("sampler", "sampler@example.invalid", client=client)


def staff(role):
    actor = User.objects.create_user(role, f"{role}@example.invalid")
    actor.groups.add(Group.objects.get_or_create(name=role)[0])
    return actor


def register(sampler, browser_id=None, name="Field tablet"):
    return field_devices.register_device(actor=sampler, browser_id=browser_id or uuid4(), name=name)


def test_registration_retries_keep_original_name_and_audit(sampler):
    browser_id = uuid4()
    device = register(sampler, browser_id, " Field tablet ")
    retry = register(sampler, str(browser_id))

    assert retry.pk == device.pk
    assert field_devices.current_device(sampler, str(browser_id)) == device
    with pytest.raises(ValidationError, match="different name"):
        register(sampler, browser_id, "Field phone")
    device.refresh_from_db()
    assert device.name == "Field tablet"

    event = AuditEvent.objects.get(action="field_device.registered")
    assert event.actor_id == sampler.pk
    assert event.object_type == "commercial.fielddevice"
    assert event.object_id == str(device.pk)
    assert event.after == {
        "owner": sampler.pk,
        "client": sampler.client_id,
        "name": "Field tablet",
        "registered_at": device.registered_at.isoformat(),
        "revoked_at": None,
        "revoked_by": None,
    }


def test_browser_identifier_does_not_cross_users_or_clients(sampler):
    browser_id = uuid4()
    enrolled = register(sampler, browser_id)
    coworker = User.objects.create_user(
        "coworker", "coworker@example.invalid", client=sampler.client
    )
    assert field_devices.current_device(coworker, browser_id) is None
    coworker_device = register(coworker, browser_id)
    assert coworker_device.pk != enrolled.pk
    assert field_devices.current_device(coworker, browser_id) == coworker_device

    other_client = Client.objects.create(name="Sample Works LLC")
    User.objects.filter(pk=sampler.pk).update(client=other_client)
    # A request may have already loaded the original account before the reassignment.
    assert field_devices.current_device(sampler, browser_id) is None
    with pytest.raises(PermissionDenied):
        register(sampler, browser_id)

    sampler.refresh_from_db()
    assert field_devices.current_device(sampler, browser_id) is None
    new_device = register(sampler, browser_id)
    enrolled.refresh_from_db()
    assert new_device.pk != enrolled.pk
    assert new_device.client_id == other_client.pk
    assert enrolled.client_id == coworker.client_id


def test_registration_requires_an_active_client_account(sampler):
    browser_id = uuid4()
    admin = staff("admin")
    for actor in [AnonymousUser(), admin]:
        with pytest.raises(PermissionDenied):
            register(actor, browser_id)
        assert field_devices.current_device(actor, browser_id) is None

    register(sampler, browser_id)
    User.objects.filter(pk=sampler.pk).update(is_active=False)
    assert field_devices.current_device(sampler, browser_id) is None
    with pytest.raises(PermissionDenied):
        register(sampler, browser_id)


@pytest.mark.parametrize(
    ("browser_id", "name", "field"),
    [
        ("", "Field tablet", "browser_id"),
        ("malformed", "Field tablet", "browser_id"),
        (uuid4(), "   ", "name"),
        (uuid4(), "x" * 81, "name"),
        (uuid4(), "Tablet\x00", "name"),
    ],
)
def test_registration_rejects_invalid_inputs(sampler, browser_id, name, field):
    with pytest.raises(ValidationError) as error:
        field_devices.register_device(actor=sampler, browser_id=browser_id, name=name)
    assert field in error.value.message_dict
    assert not FieldDevice.objects.exists()
    assert not AuditEvent.objects.filter(object_type="commercial.fielddevice").exists()


@pytest.mark.parametrize("role", ["custodian", "project_manager", "admin"])
def test_revocation_preserves_the_first_actor_reason_and_time(sampler, role):
    device = register(sampler)
    actor = staff(role)
    with pytest.raises(ValidationError, match="Enter a reason"):
        field_devices.revoke_device(actor=actor, pk=device.pk, reason="   ")

    revoked = field_devices.revoke_device(actor=actor, pk=device.pk, reason=" Tablet lost ")
    retry = field_devices.revoke_device(actor=actor, pk=device.pk, reason="Retried action")
    assert retry.revoked_at == revoked.revoked_at
    assert retry.revoked_by_id == actor.pk
    assert retry.revocation_reason == "Tablet lost"
    assert field_devices.current_device(sampler, device.browser_id).revoked_at == revoked.revoked_at

    with pytest.raises(ValidationError, match="revoked"):
        register(sampler, device.browser_id)
    event = AuditEvent.objects.get(action="field_device.revoked")
    assert event.actor_id == actor.pk
    assert event.object_id == str(device.pk)
    assert event.reason == "Tablet lost"
    assert event.before["revoked_at"] is None
    assert event.after["revoked_at"] == revoked.revoked_at.isoformat()
    assert "browser_id" not in event.before and "browser_id" not in event.after


def test_revocation_requires_current_intake_role(sampler):
    device = register(sampler)
    analyst = staff("analyst")
    custodian = staff("custodian")
    custodian.groups.clear()
    admin = staff("admin")
    User.objects.filter(pk=admin.pk).update(is_active=False)
    for actor in [AnonymousUser(), sampler, analyst, custodian, admin]:
        with pytest.raises(PermissionDenied):
            field_devices.revoke_device(actor=actor, pk=device.pk, reason="Tablet lost")
    device.refresh_from_db()
    assert device.revoked_at is None
    assert not AuditEvent.objects.filter(action="field_device.revoked").exists()


def test_audit_failure_rolls_back_registration_and_revocation(sampler, monkeypatch):
    browser_id = uuid4()
    actor = staff("custodian")
    real_record_event = field_devices.record_event

    def fail_after_audit_write(**kwargs):
        real_record_event(**kwargs)
        raise RuntimeError("audit write failed")

    with monkeypatch.context() as patch:
        patch.setattr(field_devices, "record_event", fail_after_audit_write)
        with pytest.raises(RuntimeError, match="audit write failed"):
            register(sampler, browser_id)
    assert not FieldDevice.objects.exists()
    assert not AuditEvent.objects.filter(action="field_device.registered").exists()

    device = register(sampler, browser_id)
    monkeypatch.setattr(field_devices, "record_event", fail_after_audit_write)
    with pytest.raises(RuntimeError, match="audit write failed"):
        field_devices.revoke_device(actor=actor, pk=device.pk, reason="Tablet lost")
    device.refresh_from_db()
    assert device.revoked_at is None
    assert device.revoked_by_id is None
    assert device.revocation_reason == ""
    assert not AuditEvent.objects.filter(action="field_device.revoked").exists()


@pytest.mark.django_db(transaction=True)
def test_duplicate_registration_race_records_one_device_and_event(sampler):
    browser_id = uuid4()

    def enroll():
        return register(sampler, browser_id)

    first, second = race(enroll, enroll)
    assert first.pk == second.pk
    assert FieldDevice.objects.count() == 1
    assert AuditEvent.objects.filter(action="field_device.registered").count() == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_revocations_keep_one_outcome_and_event(sampler):
    device = register(sampler)
    custodian = staff("custodian")
    manager = staff("project_manager")

    first, second = race(
        lambda: field_devices.revoke_device(actor=custodian, pk=device.pk, reason="Tablet lost"),
        lambda: field_devices.revoke_device(actor=manager, pk=device.pk, reason="Tablet replaced"),
    )
    device.refresh_from_db()
    assert first.revoked_at == second.revoked_at == device.revoked_at
    assert first.revoked_by_id == second.revoked_by_id == device.revoked_by_id
    assert first.revocation_reason == second.revocation_reason == device.revocation_reason
    event = AuditEvent.objects.get(action="field_device.revoked")
    assert event.actor_id == device.revoked_by_id
    assert event.reason == device.revocation_reason
