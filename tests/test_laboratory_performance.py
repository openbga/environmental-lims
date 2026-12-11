"""Laboratory performance: the arithmetic of each figure at its boundaries, that every number
equals the list it opens, who may open the page, and the month grammar.

Times are set with the application clock moved (as the dashboard tests do) and report versions are
created directly with the release time a case needs, so no PDF is rendered.
"""

from datetime import datetime, timedelta
from decimal import Decimal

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

    def approve(self, sample, when, *, text="0.0120", qualifiers=()):
        """Enter, submit and approve the sample's result, the review at `when`."""
        definition = sample.requested_tests.get().definition
        self.at(when - timedelta(minutes=5))
        batch = svc.create_batch(actor=self.analyst, method=definition.method, matrix="water")
        test = sample.requested_tests.get()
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
    one = performance.percentile([Decimal(90000)], Decimal("0.5"))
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
    assert len(reads) - len(empty) <= 2  # the order and rescheduling reads only appear with work
