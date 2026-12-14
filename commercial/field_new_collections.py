"""Choices a registered client sampler can carry offline to start an unplanned collection.

The browser keeps the prepared choices and the saved collection. Nothing here writes a record:
the laboratory receives a new collection only when the sampler sends it.
"""

from receipt.models import Project, Sample


def eligible_projects(actor):
    """The projects the portal offers this account for a new submission."""
    return Project.objects.filter(
        client_id=actor.client_id,
        client__users=actor,
        client__users__is_active=True,
        client__is_active=True,
        is_active=True,
    )


def sources_by_matrix():
    """Which sample sources the portal accepts for each matrix (Sample.source_matches)."""
    return {matrix: list(sources) for matrix, sources in Sample.SOURCES_BY_MATRIX.items()}
