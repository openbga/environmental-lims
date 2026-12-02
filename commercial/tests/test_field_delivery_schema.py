"""A field retry must keep identifying its original collection across a code rollback."""

import importlib
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.apps import apps
from django.db import DatabaseError, connection, transaction

from commercial import field_devices
from commercial.models import FieldCollectionDelivery
from commercial.tests import test_field_collection as fixtures

planned = fixtures.planned


@pytest.mark.django_db
def test_first_delivery_protects_its_receipt_and_the_migration(planned):
    migration = importlib.import_module("commercial.migrations.0014_field_collection_delivery")
    schema = SimpleNamespace(connection=connection)
    migration.preserve_deliveries(apps, schema)
    delivery_id = uuid4()
    field_devices.deliver_collection(delivery_id=delivery_id, **fixtures.collection_values(planned))
    receipts = FieldCollectionDelivery.objects.filter(delivery_id=delivery_id)
    with pytest.raises(DatabaseError, match="Historical records"), transaction.atomic():
        receipts.update(delivery_id=uuid4())
    with pytest.raises(DatabaseError, match="Historical records"), transaction.atomic():
        receipts.delete()
    with pytest.raises(RuntimeError, match="Keep the field collection delivery schema"):
        migration.preserve_deliveries(apps, schema)
