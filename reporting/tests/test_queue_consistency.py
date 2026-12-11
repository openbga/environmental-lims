"""The release queue and the delivery schedule stay correct while another transaction commits.

The queue lists only drafts the release gate was run over; external sources are read together;
and a schedule page whose rows are withdrawn between two reads still renders.
"""

from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from catalog.models import Analyte, TestDefinition
from receipt import scheduling
from receipt.corrections import change_requested_tests
from receipt.models import RequestedTest
from reporting import content, queries, services
from reporting.models import Report

from .conftest import approve, make_sample
from .test_subcontract_release import accept, enter, subcontracted_sample


def in_another_connection(fn):
    """Run `fn` in a second database connection, committed before this returns."""

    def run():
        try:
            return fn()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(run).result(timeout=10)


@pytest.mark.django_db(transaction=True)
def test_ready_list_omits_a_draft_committed_after_the_gate_read_its_candidates(
    world, people, monkeypatch
):
    approver = people["approver"]
    held = make_sample(
        world["project_a"], "VR-HOLD-LATE", [world["definition"]], people["custodian"]
    )
    approve(held, people)
    type(held).objects.filter(pk=held.pk).update(disposition="hold")
    late = []
    real_gate = queries.gate_blocked_reports

    def gate(candidates):
        blocked = real_gate(candidates)
        late.append(
            in_another_connection(
                lambda: services.create_report(
                    actor=people["pm"],
                    project=world["project_a"],
                    title="Late held draft",
                    samples=[held],
                )
            )
        )
        assert late[0].pk not in candidates
        return blocked

    monkeypatch.setattr(queries, "gate_blocked_reports", gate)
    listed = set(
        queries.releasable_reports(queries.report_rows(Report.objects.all()), approver).values_list(
            "pk", flat=True
        )
    )
    assert late and late[0].pk not in listed
    assert any(
        "receipt disposition" in reason
        for reason in content.assemble(late[0], actor=approver).blockers
    )


@pytest.mark.django_db
def test_ready_query_count_does_not_grow_with_accepted_external_drafts(world, people):
    approver = people["approver"]
    reports, counts = [], []
    for i in range(6):
        sample, contract = subcontracted_sample(world, people, lab_id=f"VR-EXT-{i}")
        accept(contract, enter(contract, people, "0.070"), people)
        reports.append(
            services.create_report(
                actor=people["pm"],
                project=world["project_a"],
                title=f"External {i}",
                samples=[sample],
            )
        )
        if i not in (0, 5):
            continue
        scope = queries.report_rows(Report.objects.filter(pk__in=[r.pk for r in reports]))
        with CaptureQueriesContext(connection) as captured:
            found = set(queries.releasable_reports(scope, approver).values_list("pk", flat=True))
        assert found == {r.pk for r in reports}
        counts.append(len(captured))
    assert counts[0] == counts[1], counts


def sample_with_second_test(world, people, lab_id):
    other = TestDefinition.objects.create(
        method=world["definition"].method,
        analyte=Analyte.objects.create(name=f"Withdrawn analyte {lab_id}"),
        matrix="water",
        unit="mg/L",
    )
    sample = make_sample(
        world["project_a"], lab_id, [world["definition"], other], people["custodian"]
    )
    return sample, sample.requested_tests.get(definition=other)


def withdrawing_after_the_page_is_selected(monkeypatch, sample, removed, people):
    """Withdraw `removed` from another connection once the schedule has chosen its page."""
    real_shown = scheduling.shown
    calls = []

    def withdraw():
        return change_requested_tests(
            actor=people["custodian"],
            sample_id=sample.pk,
            expected_revision=sample.revision,
            reason="Remove an unused test.",
            remove=[removed.pk],
        )

    def shown(page):
        def rows():
            yield from page
            if not calls:
                in_another_connection(withdraw)
            calls.append(1)

        return real_shown(rows())

    monkeypatch.setattr(scheduling, "shown", shown)
    return calls


@pytest.mark.django_db(transaction=True)
def test_schedule_page_leaves_out_a_test_withdrawn_after_its_rows_were_chosen(
    world, people, client, monkeypatch
):
    sample, removed = sample_with_second_test(world, people, "VR-WITHDRAW")
    withdrawing_after_the_page_is_selected(monkeypatch, sample, removed, people)
    client.force_login(people["custodian"])
    response = client.get(reverse("receipt:schedule"), {"stage": "unbatched", "q": "VR-WITHDRAW"})
    assert response.status_code == 200
    assert not RequestedTest.objects.filter(pk=removed.pk).exists()
    shown = [item.pk for item in response.context["page_obj"]]
    assert shown == [sample.requested_tests.get().pk]


@pytest.mark.django_db(transaction=True)
def test_schedule_page_shows_its_empty_state_when_the_last_row_was_withdrawn(
    world, people, client, monkeypatch
):
    sample, removed = sample_with_second_test(world, people, "VR-WITHDRAW-ONLY")
    withdrawing_after_the_page_is_selected(monkeypatch, sample, removed, people)
    client.force_login(people["custodian"])
    response = client.get(
        reverse("receipt:schedule"),
        {"stage": "unbatched", "q": "Withdrawn analyte VR-WITHDRAW-ONLY"},
    )
    assert response.status_code == 200
    assert list(response.context["page_obj"]) == []
    assert response.context["page_obj"].paginator.count == 0
    assert "No scheduled tests match these filters" in response.content.decode()
