"""Laboratory performance: the arithmetic of each figure at its boundaries, that every number
equals the list it opens, who may open the page, and the month grammar.

Times are set with the application clock moved (as the dashboard tests do) and report versions are
created directly with the release time a case needs, so no PDF is rendered.
"""

from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from analytical import services as svc
from analytical.models import (
    Batch,
    PreservationRule,
    QCCorrectiveAction,
    ResultRevision,
)
from core import performance
from core.months import Month, last_complete
from receipt import services as receipt
from receipt.models import Order, Sample
from receipt.services import receive_sample
from reporting.models import Report, ReportVersion

pytestmark = pytest.mark.django_db

LAB = timezone.get_default_timezone()
MONTH = Month(2026, 5)  # a complete month well before the test's clock
PREVIOUS = Month(2026, 4)
NEXT = Month(2026, 6)


@pytest.fixture(autouse=True)
def plain_static_storage(settings):
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }


def local(year, month, day, hour=12, minute=0, second=0):
    return timezone.make_aware(datetime(year, month, day, hour, minute, second), LAB)


class Lab:
    """Builds delivered work with exact times."""

    def __init__(self, staff, receipt_data, monkeypatch):
        self.data = receipt_data
        self.monkeypatch = monkeypatch
        self.custodian = staff("pf-custodian", "custodian")
        self.analyst = staff("pf-analyst", "analyst")
        self.reviewer = staff("pf-reviewer", "reviewer")
        self.releaser = staff("pf-releaser", "approver")
        self.admin = staff("pf-admin", "admin")
        self.n = 0
        PreservationRule.objects.get_or_create(
            definition=receipt_data["tests"][0],
            defaults={"temperature_mode": "not_required", "basis": "SYNTHETIC TEST."},
        )

    def sign_in(self, client):
        """Sign the administrator in with the clock after every month used, so the session does not
        expire when the clock is later set back."""
        self.at(local(2026, 12, 1, 12))
        client.force_login(self.admin)

    def at(self, moment):
        self.monkeypatch.setattr(timezone, "now", lambda: moment)

    def sample(self, received, *, due="keep", priority="standard", **options):
        self.n += 1
        self.at(received + timedelta(minutes=1))
        sample = receive_sample(
            actor=self.custodian,
            **{
                **self.data,
                "coc_reference": f"COC-PF-{self.n}",
                "client_sample_id": f"PF-{self.n}",
                "received_at": received,
                "collected_at": received - timedelta(hours=1),
                **options,
            },
        )
        updates = {"priority": priority}
        if due != "keep":
            updates["due_at"] = due
        Order.objects.filter(pk=sample.order_id).update(**updates)
        return sample

    def approve(self, sample, when, *, text="0.0120", qualifiers=(), test=None):
        """Enter, submit and approve the sample's result, the review at `when`."""
        test = test or sample.requested_tests.get()
        definition = test.definition
        self.at(when - timedelta(minutes=5))
        matrix = Sample.objects.values_list("matrix", flat=True).get(pk=test.sample_id)
        batch = svc.create_batch(actor=self.analyst, method=definition.method, matrix=matrix)
        svc.add_tests_to_batch(actor=self.analyst, batch_id=batch.pk, requested_test_ids=[test.pk])
        revision = svc.enter_result(
            actor=self.analyst,
            result_id=test.result.pk,
            supplied_text=text,
            reporting_limit_applied="0.0050",
            dilution_factor="1",
            analysis_started_at=sample.received_at + timedelta(seconds=30),
            qualifier_codes=qualifiers,
        )
        svc.submit_result(actor=self.analyst, revision_id=revision.pk)
        self.at(when)
        svc.approve_result(actor=self.reviewer, revision_id=revision.pk, note="Synthetic.")
        return ResultRevision.objects.get(pk=revision.pk), batch

    def add_sample(self, sample, received, ident, **options):
        """Receive another sample on `sample`'s order, at `received`."""
        order = Order.objects.get(pk=sample.order_id)
        data = {
            key: value
            for key, value in self.data.items()
            if key
            not in ("project", "coc_reference", "container_description", "container_condition")
        }
        self.at(received + timedelta(minutes=1))
        return receipt.receive_order_sample(
            actor=self.custodian,
            order_id=order.pk,
            expected_revision=order.revision,
            containers=[{"description": "Bottle", "condition": "Intact"}],
            **{
                **data,
                "client_sample_id": ident,
                "received_at": received,
                "collected_at": received - timedelta(hours=1),
                **options,
            },
        )

    def definition(self, name, matrix="water"):
        """Another test of the same method (water unless told), with the preservation rule that
        approval needs."""
        from catalog.models import Analyte, TestDefinition

        first = self.data["tests"][0]
        extra = TestDefinition.objects.create(
            method=first.method,
            analyte=Analyte.objects.create(name=name),
            matrix=matrix,
            unit="mg/L",
        )
        PreservationRule.objects.create(
            definition=extra, temperature_mode="not_required", basis="SYNTHETIC TEST."
        )
        return extra

    def change_tests(self, sample, when, **changes):
        """Add or withdraw requested tests on a received sample at `when`."""
        from receipt.corrections import change_requested_tests

        self.at(when)
        sample.refresh_from_db()
        return change_requested_tests(
            actor=self.custodian,
            sample_id=sample.pk,
            expected_revision=sample.revision,
            reason="Synthetic change.",
            **changes,
        )

    def correct_matrix(self, sample, when, matrix, tests):
        """Correct a sample's matrix, replacing its requested tests, at `when`."""
        from receipt.corrections import correct_sample_matrix

        self.at(when)
        sample.refresh_from_db()
        return correct_sample_matrix(
            actor=self.custodian,
            sample_id=sample.pk,
            expected_revision=sample.revision,
            matrix=matrix,
            tests=tests,
            reason="Synthetic matrix correction.",
        )

    def release_revisions(self, version, revisions, when, reason="Synthetic."):
        """Issue the next version of `version`'s report citing exactly these revisions."""
        new = ReportVersion.objects.create(
            report=version.report,
            number=version.number + 1,
            amends=version,
            amendment_reason=reason,
            content_sha256="0" * 64,
            pdf_sha256="0" * 64,
            pdf_size=1,
            released_by=self.releaser,
            released_at=when,
        )
        new.result_revisions.add(*revisions)
        return new

    def release(self, samples, when, *, amends=None, reason=""):
        """Issue a report version of `samples` at `when` citing their current approved revisions."""
        samples = list(samples)
        report = amends.report if amends else None
        if report is None:
            report = Report.objects.create(
                project=self.data["project"], title="Synthetic", created_by=self.releaser
            )
            report.samples.set(samples)
        number = (amends.number + 1) if amends else 1
        version = ReportVersion.objects.create(
            report=report,
            number=number,
            amends=amends,
            amendment_reason=reason,
            content_sha256="0" * 64,
            pdf_sha256="0" * 64,
            pdf_size=1,
            released_by=self.releaser,
            released_at=when,
        )
        for sample in samples:
            revision = ResultRevision.objects.filter(
                result__requested_test__sample=sample, status="approved"
            ).latest("number")
            version.result_revisions.add(revision)
        return version

    def deliver(self, received, released, **options):
        """A one-sample order received and delivered at the given moments."""
        sample = self.sample(received, **options)
        self.approve(sample, released - timedelta(hours=1))
        return sample, self.release([sample], released)


@pytest.fixture
def lab(staff, receipt_data, monkeypatch):
    return Lab(staff, receipt_data, monkeypatch)


def cell(figure_cells, month=MONTH):
    return figure_cells.get(month.key, performance.Cell())


# ---------------------------------------------------------------------------- month grammar


@pytest.mark.parametrize(
    "text",
    ["2026-1", "26-11", "2026-13", "2026-00", " 2026-11", "2026-11\n", "２０２６-11", "2026/11"],
)
def test_months_are_strict_ascii_year_and_month(text):
    with pytest.raises(ValueError):
        Month.parse(text)


def test_month_edges_are_midnight_in_laboratory_time():
    assert MONTH.start == local(2026, 5, 1, 0)
    assert MONTH.end == local(2026, 6, 1, 0)
    assert MONTH.shifted(-5) == Month(2025, 12) and Month(2025, 12).shifted(1) == Month(2026, 1)
    assert MONTH.trailing(3) == [Month(2026, 3), Month(2026, 4), Month(2026, 5)]
    assert last_complete(local(2026, 1, 1, 0)) == Month(2025, 12)


# --------------------------------------------------------------------- on-time delivery


def test_delivery_is_decided_at_the_month_edges_and_the_target_in_effect(lab):
    received = local(2026, 5, 4, 8)
    lab.deliver(received, local(2026, 5, 6, 8), due=local(2026, 5, 7, 8))  # on time
    lab.deliver(received, local(2026, 5, 8, 8), due=local(2026, 5, 8, 8))  # exactly at the target
    lab.deliver(received, local(2026, 5, 9, 8, 0, 1), due=local(2026, 5, 9, 8))  # a second late
    lab.deliver(received, local(2026, 5, 10, 8), due=None, priority="rush")  # no target
    # Rescheduled after delivery: judged against the target at delivery, so still late.
    sample_e, _ = lab.deliver(received, local(2026, 5, 11, 8), due=local(2026, 5, 10, 8))
    current = Order.objects.get(pk=sample_e.order_id)
    lab.at(local(2026, 5, 20, 9))
    receipt.reschedule_order(
        actor=lab.custodian,
        order_id=current.pk,
        expected_revision=current.revision,
        due_at=local(2026, 6, 30, 9),
        reason="Synthetic: the client asked for later.",
    )
    # Rescheduled before delivery: judged against the later target, so on time.
    sample_f = lab.sample(received, due=local(2026, 5, 5, 8))
    lab.approve(sample_f, local(2026, 5, 11, 12))
    current = Order.objects.get(pk=sample_f.order_id)
    lab.at(local(2026, 5, 11, 13))
    receipt.reschedule_order(
        actor=lab.custodian,
        order_id=current.pk,
        expected_revision=current.revision,
        due_at=local(2026, 5, 13, 8),
        reason="Synthetic: moved before delivery.",
    )
    lab.release([sample_f], local(2026, 5, 12, 8))
    # The month's own edges: 00:00:00 on 1 June is June, 23:59:59 on 30 April is April and
    # 00:00:00 on 1 May is May.
    lab.deliver(local(2026, 4, 20, 8), local(2026, 6, 1, 0), due=local(2026, 6, 2, 0))
    lab.deliver(local(2026, 4, 20, 8), local(2026, 4, 30, 23, 59, 59), due=local(2026, 5, 2, 0))
    lab.deliver(local(2026, 4, 28, 8), local(2026, 5, 1, 0), due=local(2026, 4, 1, 0))
    # Received but not delivered: no report cites its test.
    lab.sample(received, due=local(2026, 5, 5, 8))

    cells = performance.delivery_months([PREVIOUS, MONTH, NEXT])
    may = cells[MONTH.key]
    # On time: the first two and the one moved before delivery; late: a second late, the one moved
    # after delivery and the 1 May delivery; one delivered with no target (and rush).
    assert (may.numerator, may.denominator) == (3, 6)
    assert may.extra["delivered"] == 7
    assert may.extra["late"] == 3 and may.extra["no_target"] == 1
    assert may.extra["priorities"]["rush"].denominator == 0  # the rush order had no target
    assert may.extra["priorities"]["standard"].denominator == 6
    assert cells[PREVIOUS.key].extra["delivered"] == 1
    assert cells[NEXT.key].extra["delivered"] == 1


def test_turnaround_is_the_median_and_ninetieth_percentile_in_days_to_one_decimal(lab):
    # Five orders with a target delivered 1.0, 2.0, 3.0, 4.0 and 5.0 days after first receipt, and
    # an order with no target (not in the figures).
    for days in (1, 2, 3, 4, 5):
        received = local(2026, 5, 2, 12)
        lab.deliver(received, received + timedelta(days=days), due=received + timedelta(days=30))
    lab.deliver(local(2026, 5, 2, 12), local(2026, 5, 20, 12), due=None)
    extra = performance.delivery_months([MONTH])[MONTH.key].extra
    assert extra["turnaround_orders"] == 5
    assert extra["median_days"] == Decimal("3.0")
    assert extra["p90_days"] == Decimal("4.6")  # between the fourth and fifth by interpolation
    # One order: both are its own turnaround.
    one = performance.percentile([90_000_000_000], Fraction(1, 2))
    assert one == Decimal("1.0")


def test_a_month_with_no_work_has_no_figures_not_zero_percent(lab, client):
    cells = performance.delivery_months([MONTH])
    assert cells[MONTH.key].share is None and cells[MONTH.key].extra["median_days"] is None
    client.force_login(lab.admin)
    page = client.get(reverse("laboratory-performance"), {"month": "2026-05"})
    assert page.status_code == 200
    assert b"No records" in page.content and b"No orders" in page.content


def test_orders_with_a_rejected_sample_are_judged_on_their_other_samples(lab):
    first, version = lab.deliver(
        local(2026, 5, 4, 8), local(2026, 5, 6, 8), due=local(2026, 5, 7, 8)
    )
    order = Order.objects.get(pk=first.order_id)
    lab.at(local(2026, 5, 4, 9))
    data = {
        key: value
        for key, value in lab.data.items()
        if key not in ("project", "coc_reference", "container_description", "container_condition")
    }
    second = receipt.receive_order_sample(
        actor=lab.custodian,
        order_id=order.pk,
        expected_revision=order.revision,
        containers=[{"description": "Bottle", "condition": "Intact"}],
        **{
            **data,
            "client_sample_id": "PF-REJECTED",
            "received_at": local(2026, 5, 4, 8, 30),
            "collected_at": local(2026, 5, 4, 7),
            "disposition": "reject",
            "disposition_note": "Synthetic.",
        },
    )
    assert second.disposition == "reject"
    result = performance.delivery_months([MONTH])[MONTH.key]
    assert (result.numerator, result.denominator) == (1, 1) and version


# --------------------------------------------------------------------- other figures


def test_holding_and_review_figures_count_first_approvals_and_reviews_once(lab):
    from analytical.models import HoldingTimeRule, Qualifier
    from catalog.models import Analyte, TestDefinition

    definition = lab.data["tests"][0]
    other = TestDefinition.objects.create(
        method=definition.method,
        analyte=Analyte.objects.create(name="Unruled analyte"),
        matrix="water",
        unit="mg/L",
    )
    Qualifier.objects.create(code="H", description="Holding time", indicates_holding_time=True)
    PreservationRule.objects.create(
        definition=other, temperature_mode="not_required", basis="SYNTHETIC TEST."
    )
    HoldingTimeRule.objects.create(
        method=definition.method,
        matrix="water",
        analyte=definition.analyte,
        name="Synthetic one hour",
        start_event="collection",
        end_event="analysis",
        duration=timedelta(hours=1),
        warning_window=timedelta(minutes=10),
    )
    received = local(2026, 5, 3, 8)
    exceeded = lab.sample(received, collected_at=received - timedelta(hours=3))
    met = lab.sample(received, collected_at=received - timedelta(minutes=10))
    unruled = lab.sample(received, tests=[other])
    first = lab.approve(exceeded, local(2026, 5, 10, 12), qualifiers=("H",))[0]
    lab.approve(met, local(2026, 5, 10, 12))
    lab.approve(unruled, local(2026, 5, 10, 12))
    assert first.holding_status == "exceeded"
    # A correction of the first, approved again in the month, is not a first approval.
    lab.at(local(2026, 5, 12, 9))
    corrected = svc.enter_result(
        actor=lab.analyst,
        result_id=first.result_id,
        supplied_text="0.0130",
        reporting_limit_applied="0.0050",
        dilution_factor="1",
        analysis_started_at=exceeded.received_at + timedelta(seconds=30),
        reason="Synthetic correction.",
        qualifier_codes=("H",),
    )
    svc.submit_result(actor=lab.analyst, revision_id=corrected.pk)
    lab.at(local(2026, 5, 12, 10))
    svc.approve_result(actor=lab.reviewer, revision_id=corrected.pk, note="Synthetic.")
    # A returned revision in the month.
    returned = lab.sample(local(2026, 5, 3, 8), collected_at=local(2026, 5, 3, 7, 50))
    definition = returned.requested_tests.get().definition
    lab.at(local(2026, 5, 13, 8))
    batch = svc.create_batch(actor=lab.analyst, method=definition.method, matrix="water")
    test = returned.requested_tests.get()
    svc.add_tests_to_batch(actor=lab.analyst, batch_id=batch.pk, requested_test_ids=[test.pk])
    revision = svc.enter_result(
        actor=lab.analyst,
        result_id=test.result.pk,
        supplied_text="0.0100",
        reporting_limit_applied="0.0050",
        dilution_factor="1",
        analysis_started_at=returned.received_at + timedelta(seconds=30),
    )
    svc.submit_result(actor=lab.analyst, revision_id=revision.pk)
    lab.at(local(2026, 5, 13, 9))
    svc.return_result(actor=lab.reviewer, revision_id=revision.pk, reason="Synthetic.")

    holding, _, _ = performance.holding_months([MONTH])
    share_ = holding[MONTH.key]
    assert (share_.numerator, share_.denominator) == (1, 2)  # one of two evaluated exceeded
    assert share_.extra["not_evaluated"] == 1 and share_.extra["approved"] == 3
    reviewed, _, _ = performance.returned_months([MONTH])
    assert (reviewed[MONTH.key].numerator, reviewed[MONTH.key].denominator) == (1, 5)


def test_batches_needing_rework_use_the_latest_disposition_per_target(lab):
    method = lab.data["tests"][0].method

    def closed(day, *dispositions):
        sample = lab.sample(local(2026, 5, day, 7))
        lab.at(local(2026, 5, day, 8))
        batch = svc.create_batch(actor=lab.analyst, method=method, matrix="water")
        test = sample.requested_tests.get()
        svc.add_tests_to_batch(actor=lab.analyst, batch_id=batch.pk, requested_test_ids=[test.pk])
        for key, disposition in dispositions:
            QCCorrectiveAction.objects.create(
                batch=batch,
                target_key=key,
                qc_type="lcs",
                disposition=disposition,
                note="Synthetic.",
                recorded_by=lab.analyst,
            )
        lab.at(local(2026, 5, day, 12))
        svc.close_batch(actor=lab.analyst, batch_id=batch.pk)
        return batch

    closed(2, ("a", "reanalyze"))  # counts
    closed(3, ("a", "reanalyze"), ("a", "accept_qualified"))  # superseded by an acceptance
    closed(4, ("a", "accept_qualified"), ("a", "reject_data"))  # a later rejection counts
    closed(5)  # no action
    closed(6, ("a", "reanalyze"), ("b", "accept_qualified"))  # one target still needs rework
    cells, _, _ = performance.rework_months([MONTH])
    assert (cells[MONTH.key].numerator, cells[MONTH.key].denominator) == (3, 5)
    open_batch = svc.create_batch(actor=lab.analyst, method=method, matrix="water")
    assert open_batch.status == Batch.Status.OPEN  # an open batch is never counted
    assert performance.rework_months([MONTH])[0][MONTH.key].denominator == 5


def test_receipt_exceptions_read_the_receipt_event_not_the_current_disposition(lab):
    lab.sample(local(2026, 5, 2, 9))  # plain
    held = lab.sample(local(2026, 5, 2, 10), disposition="hold", disposition_note="Synthetic.")
    lab.sample(
        local(2026, 5, 2, 11),
        discrepancy="Synthetic: label differs.",
        disposition_note="Synthetic: noted.",
    )
    lab.sample(local(2026, 5, 2, 12), disposition="qualify", disposition_note="Synthetic.")
    lab.sample(local(2026, 5, 31, 23, 59, 59))
    lab.sample(local(2026, 6, 1, 0))  # June
    Sample.objects.filter(pk=held.pk).update(disposition="proceed")  # released later: still counts
    cells = performance.receipt_months([MONTH, NEXT])
    may = cells[MONTH.key]
    assert (may.numerator, may.denominator) == (3, 5)
    assert may.extra["hold"] == 1 and may.extra["qualify"] == 1 and may.extra["discrepancy"] == 1
    assert cells[NEXT.key].denominator == 1


def test_report_amendments_are_the_share_of_versions_released_that_amend(lab):
    sample_a, v1 = lab.deliver(local(2026, 5, 2, 8), local(2026, 5, 4, 8), due=None)
    sample_b, _ = lab.deliver(local(2026, 5, 2, 8), local(2026, 5, 5, 8), due=None)
    lab.release([sample_a], local(2026, 5, 31, 23, 59, 59), amends=v1, reason="Synthetic one.")
    v2 = v1.report.versions.get(number=2)
    lab.release([sample_a], local(2026, 6, 1, 0), amends=v2, reason="Synthetic two.")
    cells = performance.amendment_months([MONTH, NEXT])
    assert (cells[MONTH.key].numerator, cells[MONTH.key].denominator) == (1, 3)
    assert (cells[NEXT.key].numerator, cells[NEXT.key].denominator) == (1, 1)
    assert [v.amendment_reason for v in performance.latest_amendments(MONTH)] == ["Synthetic one."]
    assert sample_b


# ---------------------------------------------------- the page, its lists and who may open it


def number_of(response):
    return response.context["page_obj"].paginator.count


def test_every_number_on_the_page_equals_the_list_it_opens(lab, client):
    sample, _ = lab.deliver(local(2026, 5, 4, 8), local(2026, 5, 6, 8), due=local(2026, 5, 7, 8))
    lab.deliver(local(2026, 5, 4, 8), local(2026, 5, 9, 8), due=local(2026, 5, 8, 8))
    lab.deliver(local(2026, 5, 4, 8), local(2026, 5, 9, 9), due=None)
    lab.sample(local(2026, 5, 3, 8), disposition="hold", disposition_note="Synthetic.")
    from analytical.models import HoldingTimeRule, Qualifier

    Qualifier.objects.create(code="H", description="Holding time", indicates_holding_time=True)
    definition = lab.data["tests"][0]
    HoldingTimeRule.objects.create(
        method=definition.method,
        matrix="water",
        name="Synthetic one hour",
        start_event="collection",
        end_event="analysis",
        duration=timedelta(hours=1),
        warning_window=timedelta(minutes=10),
    )
    ready = lab.sample(local(2026, 5, 3, 9), collected_at=local(2026, 5, 3, 5))
    revision, batch = lab.approve(ready, local(2026, 5, 10, 12), qualifiers=("H",))
    assert revision.holding_status == "exceeded"
    lab.release([ready], local(2026, 5, 12, 8))
    lab.release(
        [ready], local(2026, 5, 20, 8), amends=ReportVersion.objects.latest("pk"), reason="Why."
    )
    lab.at(local(2026, 5, 15, 12))
    svc.close_batch(actor=lab.analyst, batch_id=batch.pk)
    QCCorrectiveAction.objects.create(
        batch=batch,
        target_key="k",
        qc_type="lcs",
        disposition="reanalyze",
        note="Synthetic.",
        recorded_by=lab.analyst,
    )
    assert sample
    client.force_login(lab.admin)
    page = client.get(reverse("laboratory-performance"), {"month": "2026-05"})
    assert page.status_code == 200
    urls = 0
    for row in page.context["summary"]:
        for key in ("current", "previous"):
            item = row[key]
            for count, url in (
                (item["numerator"], item["numerator_url"]),
                (item["denominator"], item["denominator_url"]),
            ):
                if row.get("turnaround"):
                    count = item["denominator"]  # both open the orders delivered with a target
                listing = client.get(url)
                assert listing.status_code == 200, url
                assert number_of(listing) == count, (row["title"], key, url)
                urls += 1
    assert urls >= 20
    # The trend table links for every month are the same lists.
    for row in page.context["trend"]:
        for figure, item in row["cells"].items():
            assert number_of(client.get(item["numerator_url"])) == item["numerator"], figure
    for url in (
        reverse("receipt:order-list") + "?delivered=2026-05&delivery=late",
        reverse("receipt:order-list") + "?delivered=2026-05&delivery=no_target",
        reverse("receipt:sample-list") + "?received_month=2026-05&at_receipt=hold",
    ):
        assert client.get(url).status_code == 200


def test_lists_refuse_a_malformed_month_with_the_invalid_filter_state(lab, client):
    client.force_login(lab.admin)
    for url in (
        reverse("receipt:order-list") + "?delivered=2026-13",
        reverse("receipt:order-list") + "?delivery=late",  # a delivery with no month
        reverse("receipt:sample-list") + "?received_month=banana",
        reverse("receipt:sample-list") + "?at_receipt=hold",
        reverse("analytical:batch-list") + "?closed=2026-1",
        reverse("analytical:reviewed-list") + "?reviewed=26-05",
        reverse("reporting:version-list") + "?released=2999-01",  # a month not yet begun
    ):
        response = client.get(url)
        assert response.status_code == 200, url
        assert response.context["filter_form"].errors, url
        assert response.context["page_obj"].paginator.count == 0, url


def test_the_performance_page_is_for_administrators_only(lab, client, staff):
    url = reverse("laboratory-performance")
    for role in ("analyst", "reviewer", "approver", "project_manager", "custodian"):
        client.force_login(staff(f"pf-no-{role}", role))
        assert client.get(url).status_code == 403, role
    client.force_login(lab.admin)
    assert client.get(url).status_code == 200
    assert (
        b"Laboratory performance"
        in client.get(reverse("dashboard-page", args=["laboratory"])).content
    )
    client.logout()
    assert client.get(url).status_code == 302  # signed out: to the sign-in page


def test_a_client_account_cannot_open_the_page_or_the_lists_that_back_it(lab, client, staff):
    from accounts.models import User

    user = User.objects.create_user("pf-client", "pf-client@example.invalid", "test-password-729!")
    user.client = lab.data["project"].client
    user.save()
    client.force_login(user)
    for url in (
        reverse("laboratory-performance"),
        reverse("analytical:reviewed-list"),
        reverse("reporting:version-list"),
        reverse("receipt:order-list") + "?delivered=2026-05",
        reverse("receipt:sample-list") + "?received_month=2026-05",
    ):
        assert client.get(url).status_code == 403, url


def test_the_month_choice_is_validated_and_defaults_to_the_last_complete_month(lab, client):
    client.force_login(lab.admin)
    url = reverse("laboratory-performance")
    default = client.get(url)
    assert default.context["month"] == last_complete()
    for bad in ("2026-13", "2999-01", "nonsense", "2026-5", "２０２６-05"):
        response = client.get(url, {"month": bad})
        assert response.status_code == 200 and "report" not in response.context, bad
        assert b"That month cannot be shown" in response.content


def test_the_page_calculates_in_a_fixed_number_of_queries_whatever_the_work(lab, client):
    client.force_login(lab.admin)
    url = reverse("laboratory-performance")
    client.get(url, {"month": "2026-05"})
    with CaptureQueriesContext(connection) as empty:
        client.get(url, {"month": "2026-05"})
    for day in range(2, 9):
        lab.deliver(local(2026, 5, day, 8), local(2026, 5, day + 1, 8), due=local(2026, 5, 20, 8))
    client.get(url, {"month": "2026-05"})
    with CaptureQueriesContext(connection) as filled:
        response = client.get(url, {"month": "2026-05"})
    reads = [q for q in filled if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))]
    assert response.status_code == 200
    assert len(reads) <= 40
    assert len(reads) - len(empty) <= 6  # the delivery and receipt reads appear only with work
    for day in range(10, 17):  # seven more orders: the number of queries does not move
        lab.deliver(local(2026, 5, day, 8), local(2026, 5, day + 1, 8), due=local(2026, 5, 25, 8))
    client.get(url, {"month": "2026-05"})
    with CaptureQueriesContext(connection) as more:
        client.get(url, {"month": "2026-05"})
    assert len(more) == len(filled)


# ------------------------------------------------------------------------------------- corrections


def may_orders(client, month="2026-05", **params):
    response = client.get(reverse("receipt:order-list"), {"delivered": month, **params})
    return response.context["page_obj"].paginator.count


def test_a_closed_month_does_not_move_when_a_report_draft_or_amendment_changes_scope(lab, client):
    """Delivery is read from the citations frozen on released versions, never from the
    editable scope of a report draft."""
    sample_a, version = lab.deliver(
        local(2026, 5, 4, 8), local(2026, 5, 6, 8), due=local(2026, 5, 7, 8)
    )
    other = lab.sample(local(2026, 6, 2, 8), due=local(2026, 6, 20, 8))
    lab.approve(other, local(2026, 6, 4, 8))
    client.force_login(lab.admin)
    before = performance.delivery_months([MONTH, NEXT])
    assert (before[MONTH.key].numerator, before[MONTH.key].denominator) == (1, 1)
    assert may_orders(client, delivery="on_time") == 1

    # An unreleased scope edit (the report's draft samples replaced by another order's sample).
    version.report.samples.set([other])
    edited = performance.delivery_months([MONTH, NEXT])
    assert edited[MONTH.key].numerator == 1 and edited[MONTH.key].denominator == 1
    assert may_orders(client, delivery="on_time") == 1
    assert edited[NEXT.key].extra["delivered"] == 0

    # An issued amendment with the new scope: May stays, June is the amendment's own delivery.
    lab.release([other], local(2026, 6, 5, 8), amends=version, reason="Synthetic scope change.")
    after = performance.delivery_months([MONTH, NEXT])
    assert (after[MONTH.key].numerator, after[MONTH.key].denominator) == (1, 1)
    assert after[NEXT.key].extra["delivered"] == 1
    assert may_orders(client, delivery="on_time") == 1
    assert may_orders(client, "2026-06") == 1
    assert sample_a


@pytest.mark.parametrize("month", ["0000-05", "1999-12", "3000-01", "9999-12", "0001-01"])
def test_months_outside_the_calendar_range_are_invalid_filters_on_all_five_lists(
    lab, client, month
):
    """A year no date can hold gives the invalid-filter state, never a server error."""
    with pytest.raises(ValueError):
        Month.parse(month)
    client.force_login(lab.admin)
    for url in (
        reverse("receipt:order-list") + f"?delivered={month}",
        reverse("receipt:sample-list") + f"?received_month={month}",
        reverse("analytical:batch-list") + f"?closed={month}",
        reverse("analytical:reviewed-list") + f"?reviewed={month}",
        reverse("reporting:version-list") + f"?released={month}",
    ):
        response = client.get(url)
        assert response.status_code == 200, url
        assert response.context["filter_form"].errors, url
        assert response.context["page_obj"].paginator.count == 0, url


def test_every_breakdown_count_opens_the_rows_behind_it(lab, client):
    """The priority and by-method counts, and the other counts shown beside the shares,
    link to a list whose count they equal; the breakdowns the page must show are required."""
    from analytical.models import HoldingTimeRule, Qualifier

    Qualifier.objects.create(code="H", description="Holding time", indicates_holding_time=True)
    definition = lab.data["tests"][0]
    HoldingTimeRule.objects.create(
        method=definition.method,
        matrix="water",
        name="Synthetic three hours",
        start_event="collection",
        end_event="analysis",
        duration=timedelta(hours=3),
        warning_window=timedelta(minutes=10),
    )
    received = local(2026, 5, 4, 8)
    lab.deliver(received, local(2026, 5, 6, 8), due=local(2026, 5, 7, 8))  # standard, on time
    lab.deliver(received, local(2026, 5, 9, 8), due=local(2026, 5, 8, 8), priority="rush")  # late
    lab.deliver(received, local(2026, 5, 9, 9), due=None)
    exceeded = lab.sample(local(2026, 5, 3, 9), collected_at=local(2026, 5, 3, 3))
    revision, batch = lab.approve(exceeded, local(2026, 5, 10, 12), qualifiers=("H",))
    lab.release([exceeded], local(2026, 5, 12, 8))
    lab.at(local(2026, 5, 15, 12))
    svc.close_batch(actor=lab.analyst, batch_id=batch.pk)
    QCCorrectiveAction.objects.create(
        batch=batch,
        target_key="k",
        qc_type="lcs",
        disposition="reanalyze",
        note="Synthetic.",
        recorded_by=lab.analyst,
    )
    returned = lab.sample(local(2026, 5, 3, 8), collected_at=local(2026, 5, 3, 7, 50))
    definition = returned.requested_tests.get().definition
    lab.at(local(2026, 5, 13, 8))
    batch2 = svc.create_batch(actor=lab.analyst, method=definition.method, matrix="water")
    test = returned.requested_tests.get()
    svc.add_tests_to_batch(actor=lab.analyst, batch_id=batch2.pk, requested_test_ids=[test.pk])
    revision2 = svc.enter_result(
        actor=lab.analyst,
        result_id=test.result.pk,
        supplied_text="0.0100",
        reporting_limit_applied="0.0050",
        dilution_factor="1",
        analysis_started_at=returned.received_at + timedelta(seconds=30),
    )
    svc.submit_result(actor=lab.analyst, revision_id=revision2.pk)
    lab.at(local(2026, 5, 13, 9))
    svc.return_result(actor=lab.reviewer, revision_id=revision2.pk, reason="Synthetic.")

    client.force_login(lab.admin)
    page = client.get(reverse("laboratory-performance"), {"month": "2026-05"})
    details = page.context["details"]
    checked = 0

    def opens(url, count):
        nonlocal checked
        listing = client.get(url)
        assert listing.status_code == 200, url
        assert listing.context["page_obj"].paginator.count == count, (url, count)
        checked += 1

    priorities = {item["label"]: item for item in details["on_time"]["priorities"]}
    assert priorities["Standard"]["cell"].denominator == 1  # the delivery with no target is not in
    assert priorities["Rush"]["cell"].denominator == 1
    for item in priorities.values():
        opens(item["numerator_url"], item["cell"].numerator)
        opens(item["denominator_url"], item["cell"].denominator)
    for figure in ("holding", "rework", "returned"):
        rows = details[figure]["methods"]
        assert rows, f"the page must break {figure} down by method"
        for row in rows:
            opens(row["numerator_url"], row["numerator"])
            opens(row["denominator_url"], row["denominator"])
    assert details["holding"]["approved"] >= 1
    opens(details["holding"]["approved_url"], details["holding"]["approved"])
    opens(details["holding"]["not_evaluated_url"], details["holding"]["not_evaluated"])
    opens(details["on_time"]["delivered_url"], details["on_time"]["delivered"])
    opens(details["on_time"]["late_url"], details["on_time"]["late"])
    opens(details["on_time"]["no_target_url"], details["on_time"]["no_target"])
    for split in details["receipt"]["splits"]:
        opens(split["url"], split["count"])
    assert checked >= 18


def test_the_standard_and_rush_split_is_labelled_current_priority_and_filters_on_it(lab, client):
    """The split reads the order's priority now; the page says so and the links filter on
    the same basis, so after a later change the page and its lists still agree."""
    sample, _ = lab.deliver(local(2026, 5, 4, 8), local(2026, 5, 6, 8), due=local(2026, 5, 7, 8))
    client.force_login(lab.admin)
    url = reverse("laboratory-performance")
    page = client.get(url, {"month": "2026-05"})
    assert b"by current priority" in page.content
    Order.objects.filter(pk=sample.order_id).update(priority="rush")  # changed after delivery
    page = client.get(url, {"month": "2026-05"})
    priorities = {i["label"]: i for i in page.context["details"]["on_time"]["priorities"]}
    assert (
        priorities["Rush"]["cell"].numerator == 1 and priorities["Standard"]["cell"].numerator == 0
    )
    assert may_orders(client, delivery="on_time", priority="rush") == 1
    assert may_orders(client, delivery="on_time", priority="standard") == 0
    assert "current priority" in open("docs/pages/core/laboratory-performance.json").read()


def test_turnaround_is_built_from_integer_microseconds_and_rounds_half_to_even(lab, client):
    """Elapsed times of 7200.000002 s and 18719.999998 s have the exact median 0.15 days,
    which rounds half to even to 0.2; a float conversion reports 0.1."""
    received = local(2026, 5, 4, 8)
    lab.deliver(
        received, received + timedelta(seconds=7200, microseconds=2), due=received + timedelta(30)
    )
    lab.deliver(
        received,
        received + timedelta(seconds=18719, microseconds=999998),
        due=received + timedelta(30),
    )
    extra = performance.delivery_months([MONTH])[MONTH.key].extra
    assert extra["median_days"] == Decimal("0.2")
    client.force_login(lab.admin)
    page = client.get(reverse("laboratory-performance"), {"month": "2026-05"})
    assert b"0.2 days" in page.content
    day = 86_400_000_000
    for tenths, expected in ((25, "0.2"), (35, "0.4"), (15, "0.2"), (5, "0.0"), (45, "0.4")):
        micro = day * tenths // 100  # 0.25, 0.35, ... days exactly
        assert performance.percentile([micro], Fraction(1, 2)) == Decimal(expected), tenths
    assert performance.percentile([0, day], Fraction(9, 10)) == Decimal("0.9")


def test_opening_the_report_does_not_change_the_remembered_role_page(lab, client):
    """The report link is not a role page: it is shown on every page an administrator holds,
    does not set the remembered page, and role pages still need their role."""
    from core import preferences

    client.force_login(lab.admin)
    client.get(reverse("dashboard-page", args=["receipt"]))
    page = client.get(reverse("laboratory-performance"))
    labels = [tab["label"] for tab in page.context["page_tabs"]]
    assert labels[-1] == "Laboratory performance"
    assert [t["current"] for t in page.context["page_tabs"]].count(True) == 1
    chosen = preferences.for_request(page.wsgi_request)
    assert chosen.get(preferences.DASHBOARD_KEY) == "receipt"
    other = client.get(reverse("dashboard-page", args=["bench"]))
    assert other.context["page_tabs"][-1]["label"] == "Laboratory performance"
    assert not other.context["page_tabs"][-1]["current"]
    # A non-administrator never gets the link, and still cannot open a role page it does not hold.
    analyst = lab.analyst
    client.force_login(analyst)
    tabs = client.get(reverse("dashboard-page", args=["bench"])).context["page_tabs"]
    assert "Laboratory performance" not in [tab["label"] for tab in tabs]
    assert client.get(reverse("dashboard-page", args=["laboratory"])).status_code == 403


def test_every_dashboard_help_describes_the_administrator_report_link():
    """Wherever the link appears its help says what it is and that it sets no default."""
    import glob
    import json

    files = glob.glob("docs/pages/core/dashboard-*.json")
    assert len(files) == 7
    for path in files:
        text = json.dumps(json.load(open(path)))
        assert "Laboratory performance" in text, path
        assert "does not change the" in text and "remembered" in text, path


# ------------------------------------------------- what was requested when (delivery scope)


def delivered(month):
    return {
        r.order_id: r.delivered_at for r in performance.delivery_records(month.start, month.end)
    }


def test_a_test_added_after_delivery_does_not_reopen_or_move_the_order(lab, client):
    """New work requested after an order was delivered is not part of that delivery: the order
    stays in its month before and after the added test is released, and is not counted again in
    the later month."""
    sample, v1 = lab.deliver(local(2026, 5, 4, 8), local(2026, 5, 6, 8), due=local(2026, 5, 7, 8))
    lab.sign_in(client)
    extra = lab.definition("Added analyte")
    lab.change_tests(sample, local(2026, 6, 2, 9), add=[extra])
    added = sample.requested_tests.get(definition=extra)
    assert sample.order_id in delivered(MONTH)
    cell = performance.delivery_months([MONTH, NEXT])
    assert (cell[MONTH.key].numerator, cell[MONTH.key].denominator) == (1, 1)
    assert may_orders(client, delivery="on_time") == 1
    # The added test is itself approved and released in June.
    revision, _ = lab.approve(sample, local(2026, 6, 4, 8), test=added)
    lab.release_revisions(v1, [revision], local(2026, 6, 5, 8))
    again = performance.delivery_months([MONTH, NEXT])
    assert (again[MONTH.key].numerator, again[MONTH.key].denominator) == (1, 1)
    assert again[NEXT.key].extra["delivered"] == 0
    assert may_orders(client, delivery="on_time") == 1
    assert may_orders(client, "2026-06") == 0


def test_an_order_with_a_partial_first_issue_is_delivered_when_the_rest_is(lab, client):
    other = lab.definition("Second analyte")
    sample = lab.sample(
        local(2026, 5, 4, 8), due=local(2026, 6, 30, 8), tests=[*lab.data["tests"], other]
    )
    first = sample.requested_tests.get(definition=lab.data["tests"][0])
    second = sample.requested_tests.get(definition=other)
    one, _ = lab.approve(sample, local(2026, 5, 10, 8), test=first)
    two, _ = lab.approve(sample, local(2026, 6, 3, 8), test=second)
    v1 = lab.release([sample], local(2026, 5, 11, 8))
    assert v1.result_revisions.count() == 1  # the first issue cites one of the two tests
    assert delivered(MONTH) == {}
    lab.release_revisions(v1, [two], local(2026, 6, 4, 8))
    lab.sign_in(client)
    assert delivered(NEXT) == {sample.order_id: local(2026, 6, 4, 8)}
    assert may_orders(client, "2026-05") == 0
    assert may_orders(client, "2026-06") == 1
    assert one and may_orders(client, "2026-06", delivery="with_target") == 1


def test_a_test_added_before_delivery_holds_the_order_open(lab):
    sample, v1 = lab.deliver(local(2026, 5, 4, 8), local(2026, 5, 10, 8), due=local(2026, 5, 30, 8))
    # The same shape but the second test is requested on 5 May, before the release on 10 May.
    other_sample = lab.sample(local(2026, 5, 4, 8), due=local(2026, 5, 30, 8))
    extra = lab.definition("Early analyte")
    lab.change_tests(other_sample, local(2026, 5, 5, 8), add=[extra])
    added = other_sample.requested_tests.get(definition=extra)
    original = other_sample.requested_tests.get(definition=lab.data["tests"][0])
    first, _ = lab.approve(other_sample, local(2026, 5, 9, 8), test=original)
    second, _ = lab.approve(other_sample, local(2026, 5, 19, 8), test=added)
    report = lab.release([other_sample], local(2026, 5, 10, 8))
    assert report.result_revisions.count() == 1
    assert other_sample.order_id not in delivered(MONTH)  # held open by the test asked for on 5 May
    lab.release_revisions(report, [second], local(2026, 5, 20, 8))
    assert delivered(MONTH)[other_sample.order_id] == local(2026, 5, 20, 8)
    assert delivered(MONTH)[sample.order_id] == local(2026, 5, 10, 8) and v1 and first


def test_withdrawing_the_last_outstanding_test_completes_the_order_at_its_last_release(lab):
    other = lab.definition("Withdrawn analyte")
    sample = lab.sample(
        local(2026, 5, 4, 8), due=local(2026, 5, 30, 8), tests=[*lab.data["tests"], other]
    )
    original = sample.requested_tests.get(definition=lab.data["tests"][0])
    waiting = sample.requested_tests.get(definition=other)
    lab.approve(sample, local(2026, 5, 9, 8), test=original)
    lab.release([sample], local(2026, 5, 10, 8))
    assert delivered(MONTH) == {}  # the second test is still outstanding
    lab.change_tests(sample, local(2026, 6, 12, 8), remove=[waiting])
    assert delivered(MONTH) == {sample.order_id: local(2026, 5, 10, 8)}  # at its last release
    assert delivered(NEXT) == {}


def test_turnaround_always_shows_one_decimal(lab, client):
    received = local(2026, 5, 4, 8)
    lab.deliver(received, received + timedelta(days=2), due=received + timedelta(days=30))
    extra = performance.delivery_months([MONTH])[MONTH.key].extra
    assert str(extra["median_days"]) == "2.0" and str(extra["p90_days"]) == "2.0"
    assert str(performance.percentile([86_400_000_000 * 3], Fraction(1, 2))) == "3.0"
    lab.sign_in(client)
    page = client.get(reverse("laboratory-performance"), {"month": "2026-05"})
    assert page.content.count(b"2.0 days") >= 2  # the summary and the trend table
    assert b"2 days" not in page.content.replace(b"2.0 days", b"")


def raw_event(sample, payload_sql, actor, when="2026-05-03 12:00+00"):
    """Insert one `sample.received` audit row with an arbitrary JSON payload (the application
    writes one object per receipt; history can hold others)."""
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO core_auditevent (id, occurred_at, actor_id, action, object_type,"
            " object_id, before, after, reason) VALUES (gen_random_uuid(), %s, %s,"
            " 'sample.received', 'receipt.sample', %s, '{}'::jsonb, " + payload_sql + ", '')",
            [when, actor.pk, str(sample.pk)],
        )


def test_a_receipt_event_counts_whatever_its_payload_and_any_discrepancy_on_it_counts(lab):
    plain = lab.sample(local(2026, 5, 2, 9))
    # A later receipt event for the same sample records a discrepancy: it counts.
    raw_event(
        plain, '\'{"disposition": "proceed", "discrepancy": "Label differs"}\'::jsonb', lab.admin
    )

    # Samples with no genuine receipt event (history imported or repaired): one whose only receipt
    # row has a JSON null payload still has a receipt event; one with no row has none.
    def bare(name):
        return Sample.objects.create(
            order=plain.order,
            lab_id=f"PF-RAW-{name}",
            client_sample_id=name,
            matrix="water",
            collected_at=local(2026, 5, 2, 7),
            received_at=local(2026, 5, 2, 10),
            received_by=lab.custodian,
            cooler_temperature=Decimal("4.0"),
            seal_condition="Intact",
            preservation_check="Checked",
            current_location="Receipt bench",
        )

    only_null, no_event = bare("NULL"), bare("NONE")
    raw_event(only_null, "'null'::jsonb", lab.admin)
    records = {r.sample_id: r for r in performance.receipt_records(MONTH.start, MONTH.end)}
    assert records[plain.pk].has_event and records[plain.pk].discrepancy
    assert records[plain.pk].matches("exception") and records[plain.pk].matches("discrepancy")
    assert records[only_null.pk].has_event and not records[only_null.pk].discrepancy
    assert not records[no_event.pk].has_event
    cell_ = performance.receipt_months([MONTH])[MONTH.key]
    assert (cell_.numerator, cell_.denominator) == (1, 2)
    assert cell_.extra["not_recorded"] == 1 and cell_.extra["discrepancy"] == 1


def test_a_sample_received_on_the_order_later_is_new_work_that_does_not_reopen_it(lab, client):
    """An order delivered in May stays in May, with the same target in effect and turnaround, when
    a second sample is received on it in June and issued later; June does not count the order."""
    first, v1 = lab.deliver(local(2026, 5, 4, 8), local(2026, 5, 6, 8), due=local(2026, 5, 7, 8))
    lab.sign_in(client)

    def may_state():
        records = performance.delivery_records(MONTH.start, MONTH.end)
        assert len(records) == 1
        (record,) = records
        return (
            record.order_id,
            record.delivered_at,
            record.target,
            record.on_time,
            record.turnaround_microseconds,
        )

    before = may_state()
    assert before[1] == local(2026, 5, 6, 8) and before[3] is True
    assert before[4] == 2 * 86_400_000_000 - 0  # first receipt to delivery: two days
    second = lab.add_sample(first, local(2026, 6, 2, 9), "PF-LATER")
    for _ in range(2):  # after receiving it, and again after it has been approved and issued
        assert may_state() == before
        cells = performance.delivery_months([MONTH, NEXT])
        assert (cells[MONTH.key].numerator, cells[MONTH.key].denominator) == (1, 1)
        assert cells[NEXT.key].extra["delivered"] == 0
        assert may_orders(client, delivery="on_time") == 1
        assert may_orders(client, "2026-06") == 0
        if _ == 0:
            revision, _batch = lab.approve(second, local(2026, 6, 8, 8))
            lab.release_revisions(v1, [revision], local(2026, 6, 10, 8))
    assert first.order_id == second.order_id


def test_a_sample_received_before_the_first_is_fully_issued_holds_the_order_open(lab):
    first = lab.sample(local(2026, 5, 4, 8), due=local(2026, 5, 30, 8))
    second = lab.add_sample(first, local(2026, 5, 5, 8), "PF-EARLY")
    one, _ = lab.approve(first, local(2026, 5, 9, 8))
    two, _ = lab.approve(second, local(2026, 5, 19, 8))
    version = lab.release([first], local(2026, 5, 10, 8))
    assert delivered(MONTH) == {}  # the second sample, received on 5 May, is still outstanding
    lab.release_revisions(version, [two], local(2026, 5, 20, 8))
    assert delivered(MONTH) == {first.order_id: local(2026, 5, 20, 8)}
    assert one and delivered(NEXT) == {}


# ----------------------------------------------------- matrix corrections replace, not request


def test_a_replacement_test_after_a_matrix_correction_keeps_the_date_of_the_work_it_replaces(
    lab, client
):
    """Two samples received in May, the first issued; in June the second sample's never-started
    test is withdrawn and a replacement added, and the replacement's matrix is corrected. The
    order stays delivered in May at every step."""
    first, v1 = lab.deliver(local(2026, 5, 4, 8), local(2026, 5, 10, 8), due=local(2026, 5, 30, 8))
    second = lab.add_sample(first, local(2026, 5, 4, 9), "PF-SECOND")
    # The first sample is issued while the second one's test is outstanding: not yet delivered.
    assert delivered(MONTH) == {}
    waiting = second.requested_tests.get()
    lab.sign_in(client)
    replacement = lab.definition("Replacement analyte")
    lab.change_tests(second, local(2026, 6, 2, 9), add=[replacement], remove=[waiting])
    lab.sign_in(client)
    # The withdrawal completes the order at its last release; the replacement is June work.
    assert delivered(MONTH) == {first.order_id: local(2026, 5, 10, 8)}
    assert may_orders(client) == 1
    corrected = lab.definition("Corrected analyte", matrix="wastewater")
    lab.correct_matrix(second, local(2026, 6, 20, 9), "wastewater", [corrected])
    lab.sign_in(client)  # the clock moved on: sign in again so the session has not idled out
    assert delivered(MONTH) == {first.order_id: local(2026, 5, 10, 8)}  # still May
    assert may_orders(client) == 1 and may_orders(client, "2026-06") == 0
    assert delivered(NEXT) == {} and v1


def test_correcting_the_matrix_of_original_work_keeps_it_owed_since_receipt(lab, client):
    """Original, never-started work replaced by a matrix correction after the other sample was
    issued: the order is not delivered until the corrected work is, and counts once, then."""
    first, v1 = lab.deliver(local(2026, 5, 4, 8), local(2026, 5, 10, 8), due=local(2026, 5, 30, 8))
    second = lab.add_sample(first, local(2026, 5, 4, 9), "PF-OWED")
    corrected = lab.definition("Owed analyte", matrix="wastewater")
    lab.correct_matrix(second, local(2026, 6, 2, 9), "wastewater", [corrected])
    lab.sign_in(client)
    assert delivered(MONTH) == {} and delivered(NEXT) == {}
    revision, _ = lab.approve(second, local(2026, 6, 14, 8), test=second.requested_tests.get())
    lab.release_revisions(v1, [revision], local(2026, 6, 15, 8))
    assert delivered(MONTH) == {}
    assert delivered(NEXT) == {first.order_id: local(2026, 6, 15, 8)}
    assert may_orders(client) == 0 and may_orders(client, "2026-06") == 1


def test_a_matrix_correction_before_any_issue_does_not_change_the_outcome(lab):
    sample = lab.sample(local(2026, 5, 4, 8), due=local(2026, 5, 30, 8))
    corrected = lab.definition("Early correction", matrix="wastewater")
    lab.correct_matrix(sample, local(2026, 5, 5, 9), "wastewater", [corrected])
    lab.approve(sample, local(2026, 5, 9, 8), test=sample.requested_tests.get())
    lab.release([sample], local(2026, 5, 10, 8))
    assert delivered(MONTH) == {sample.order_id: local(2026, 5, 10, 8)}


def test_only_the_known_writers_create_requested_tests():
    """Delivery dates a test from the recorded changes to a sample's requested tests
    (`core.performance._request_times`: receipt, `sample.tests_changed`, `sample.matrix_corrected`).
    A new place that creates requested tests must record such an event and be read there, and
    `docs/product.md` (Delivered) must say how, or delivery would date its tests wrongly."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    pattern = re.compile(
        r"RequestedTest\(|RequestedTest\.objects\.(bulk_create|create|get_or_create|update_or_create)"
    )
    known = {"receipt/services.py": 1, "receipt/corrections.py": 2}
    found = {}
    for path in root.rglob("*.py"):
        parts = set(path.relative_to(root).parts)
        if parts & {".venv", ".local", "staticfiles", "migrations", "tests", "e2e", "node_modules"}:
            continue
        if path.name.startswith("test_") or path.name == "conftest.py":
            continue
        count = sum(
            1
            for line in path.read_text().splitlines()
            if pattern.search(line) and not line.lstrip().startswith(("class ", "#"))
        )
        if count:
            found[str(path.relative_to(root))] = count
    assert found == known, (
        f"RequestedTest rows are created in {found}, expected {known}. Delivery reads a test's "
        "request time from the recorded changes (core/performance.py::_request_times and the "
        "Delivered bullet of docs/product.md): teach it the new writer before adding it."
    )
