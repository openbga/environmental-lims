"""Reversing analytical.0018 never discards which percent solids result a saved result cited."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from analytical import services as svc
from analytical.models import ResultRevision

from .test_solids_sources import approved_solids, cited, rules  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("analytical", "0017_use_check_names_acceptance")]


def _columns():
    with connection.cursor() as cursor:
        return {
            c.name
            for c in connection.introspection.get_table_description(
                cursor, "analytical_resultrevision"
            )
        }


@pytest.fixture(autouse=True)
def _back_to_the_latest_schema():
    yield
    MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())


def test_reversal_is_refused_once_a_result_cites_a_source(
    soil,
    rules,  # noqa: F811
    analyst,
    reviewer,
):
    source = approved_solids(soil, analyst, reviewer)
    rev = svc.enter_result(actor=analyst, result_id=soil["results"]["Nitrate"].pk, **cited(source))
    with pytest.raises(RuntimeError, match="Reversing analytical.0018 would discard"):
        MigrationExecutor(connection).migrate(BEFORE)
    assert "solids_source_id" in _columns()
    # The later lab assignment column has been removed at this schema version.
    stored = ResultRevision.objects.values_list("solids_source_id", flat=True).get(pk=rev.pk)
    assert stored == source.pk


def test_reversal_with_no_citation_works_and_reapplies():
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        MigrationExecutor(connection).migrate(BEFORE)
        assert "solids_source_id" not in _columns()
    finally:
        MigrationExecutor(connection).migrate(latest)
    assert "solids_source_id" in _columns()
