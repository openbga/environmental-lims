"""Staff calibration entry, scoped provenance choices and stale correction behavior."""

from datetime import timedelta
from decimal import Decimal
from html import escape
from urllib.parse import urlencode

import pytest
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from analytical import calibration, services
from analytical.calibration_forms import CalibrationForm
from analytical.models import QCLimit, Result, RunCalibration
from core.models import AuditEvent
from receipt.models import RequestedTest

pytestmark = pytest.mark.django_db

R_SQUARED = "Coefficient of determination (R²)"
PEARSON_R = "Pearson correlation coefficient (r)"
CONSTANT_RESPONSE = "Unavailable because all recorded responses are equal."


def setup_run(lab, analyst):
    batch = services.create_batch(actor=analyst, method=lab["method"], matrix="water")
    services.add_tests_to_batch(
        actor=analyst,
        batch_id=batch.pk,
        requested_test_ids=RequestedTest.objects.filter(sample=lab["samples"][0]).values_list(
            "pk", flat=True
        ),
    )
    return batch, Result.objects.get(batch=batch, requested_test__definition=lab["defs"]["Lead"])


def curve_data(lab, **changes):
    return {
        "definition_id": lab["defs"]["Lead"].pk,
        "reference": "SYNTHETIC-CURVE-01",
        "calibrated_at": timezone.now() - timedelta(hours=3),
        "model_text": "Instrument-reported linear fit; synthetic",
        "response_unit": "counts",
        "source_reference": "SYNTHETIC instrument record 01",
        "points": [{"standard": "SYN-STD-1", "concentration": "0.0100", "response": "-0.0200"}],
        **changes,
    }


def record(lab, analyst, batch, **changes):
    return calibration.record_calibration(
        actor=analyst, batch_id=batch.pk, **curve_data(lab, **changes)
    )


def entry(**changes):
    return {
        "expected_revision": "0",
        "supplied_text": "0.0200",
        "reporting_limit_applied": "0.005",
        "dilution_factor": "1",
        "analysis_started_at": (timezone.localtime() - timedelta(hours=1)).strftime(
            "%Y-%m-%dT%H:%M"
        ),
        **changes,
    }


def worksheet_html(response):
    return response.content.decode().split('id="fit-worksheet"', 1)[1].split("</section>", 1)[0]


def standard_points_html(response):
    return response.content.split(b'aria-labelledby="points-heading">', 1)[1].split(b"</table>", 1)[
        0
    ]


def result_revisions_html(response):
    return (
        response.content.decode()
        .split('aria-labelledby="results-heading">', 1)[1]
        .split("</table>", 1)[0]
    )


def test_record_and_read_frozen_evidence(lab, analyst, reviewer, client):
    batch, _ = setup_run(lab, analyst)
    client.force_login(analyst)
    url = reverse("analytical:calibration-create", args=[batch.pk])
    assert client.get(url).status_code == 200
    data = curve_data(lab)
    data["calibrated_at"] = data["calibrated_at"].strftime("%Y-%m-%dT%H:%M%z")
    data["points"] = "standard,concentration,response\nSYN-STD-1,0.0100,-0.0200\n"
    response = client.post(url, data)
    assert response.status_code == 302
    curve = RunCalibration.objects.get()
    assert curve.points[0]["response"] == "-0.0200"
    client.force_login(reviewer)
    html = client.get(response.url).content.decode()
    for text in ("SYNTHETIC-CURVE-01", "0.0100", "-0.0200", "counts", "Calibration facts"):
        assert text in html
    batch_html = client.get(reverse("analytical:batch-detail", args=[batch.pk])).content.decode()
    assert curve.reference in batch_html and "Record calibration</a>" not in batch_html
    assert client.get(url).status_code == 403


def test_clients_cannot_read_or_record(lab, analyst, client):
    batch, result = setup_run(lab, analyst)
    curve = record(lab, analyst, batch)
    portal = User.objects.create_user(
        username="synthetic-portal", client=lab["samples"][0].order.project.client
    )
    client.force_login(portal)
    for name, pk in (
        ("calibration-detail", curve.pk),
        ("calibration-create", batch.pk),
        ("result-detail", result.pk),
    ):
        url = reverse(f"analytical:{name}", args=[pk])
        assert client.get(url).status_code == 403
        assert client.post(url, {}).status_code == 403
    url = reverse("analytical:calibration-detail", args=[curve.pk])
    assert client.get(url, {"weighting": "equal"}).status_code == 403
    assert client.head(url, {"model": "linear", "weighting": "equal"}).status_code == 403
    assert client.get(url, {"model": "quadratic", "weighting": "equal"}).status_code == 403
    assert client.get(url, {"model": "average_factor"}).status_code == 403
    assert client.get(url, {"model": "linear_origin"}).status_code == 403
    assert client.get(url, {"verification": "superseded"}).status_code == 403
    assert client.head(url, {"verification": "superseded"}).status_code == 403
    assert client.get(url, {"recovery": "fail"}).status_code == 403
    assert client.head(url, {"recovery": "fail"}).status_code == 403
    limits = {"model": "linear", "weighting": "equal", "max_error": "20", "lowest_max_error": "50"}
    assert client.get(url, limits).status_code == 403
    assert client.head(url, limits).status_code == 403


def test_fit_requires_a_choice_and_keeps_evidence_and_result_links(lab, analyst, reviewer, client):
    batch, result = setup_run(lab, analyst)
    points = [
        {"standard": "SYN-STD-1", "concentration": "1.00", "response": "2.000"},
        {"standard": "SYN-STD-2", "concentration": "2.0", "response": "4"},
        {"standard": "SYN-STD-3", "concentration": "3", "response": "8.0"},
    ]
    curve = record(lab, analyst, batch, points=points)
    client.force_login(analyst)
    result_url = reverse("analytical:result-detail", args=[result.pk])
    assert client.post(result_url, entry(calibration_id=curve.pk)).status_code == 302
    revision = result.revisions.get()
    evidence = revision.calibration_evidence
    curve_fields = RunCalibration.objects.values().get(pk=curve.pk)

    client.force_login(reviewer)
    audit_count = AuditEvent.objects.count()
    url = reverse("analytical:calibration-detail", args=[curve.pk])
    initial = client.get(url, {"per_page": 50})
    assert initial.status_code == 200 and not initial.context["fit_form"].is_bound
    assert b"Calibration fit worksheet" in initial.content
    assert initial.context["fit_form"]["model"].value() == "linear"
    assert b"Predicted response (counts)" not in initial.content
    assert b"Back-calculated concentration (" not in initial.content
    assert b"Absolute percent error (%)" not in initial.content
    table = standard_points_html(initial)
    assert b"Maximum error (%)" not in table
    assert b"Limit comparison" not in table
    assert "Relative standard error (RSE)" not in worksheet_html(initial)
    assert R_SQUARED not in worksheet_html(initial)
    assert PEARSON_R not in worksheet_html(initial)
    slopes = set()
    for weighting in ("equal", "inverse", "inverse_square"):
        response = client.get(url, {"weighting": weighting})
        assert response.status_code == 200
        assert response.context["fit_form"]["model"].value() == "linear"
        assert response.context["fit_form"]["weighting"].value() == weighting
        fit = response.context["fit"]
        slopes.add(fit["slope"])
        worksheet = worksheet_html(response)
        if weighting == "equal":
            assert fit["slope"] == "3"
            assert 'class="vr-id">16.1440701613</span>%' in worksheet
            assert f'<dt>{R_SQUARED}</dt><dd><span class="vr-id">0.964285714286</span></dd>' in (
                worksheet
            )
            assert f'<dt>{PEARSON_R}</dt><dd><span class="vr-id">0.981980506062</span></dd>' in (
                worksheet
            )
        else:
            assert PEARSON_R not in worksheet
        assert "y = slope × x + intercept" in response.content.decode()
        assert b"Predicted response (counts)" in response.content
        assert b"Residual (counts)" in response.content
        assert f"Back-calculated concentration ({curve.unit})" in response.content.decode()
        assert b"Absolute percent error (%)" in response.content
        table = standard_points_html(response)
        assert b"Maximum error (%)" not in table
        assert b"Limit comparison" not in table
        assert "Relative standard error (RSE)" in worksheet
        assert R_SQUARED in worksheet
        assert "3 recorded points − 2 fitted terms = 1" in worksheet
        assert b"SYNTHETIC instrument record 01" in response.content
        assert b"Instrument-reported linear fit; synthetic" in response.content
        assert b">1.00</td>" in response.content and b">2.000</td>" in response.content
        assert b'name="weighting"' in response.content
        assert b"Result revisions using" in response.content
    assert len(slopes) == 3
    assert client.head(url, {"weighting": "equal"}).status_code == 200
    assert client.post(url, {"weighting": "equal"}).status_code == 405
    assert RunCalibration.objects.values().get(pk=curve.pk) == curve_fields
    assert result.revisions.get().calibration_evidence == evidence
    assert AuditEvent.objects.count() == audit_count


def test_fit_compares_tied_lowest_points_and_preserves_recorded_evidence(
    lab, analyst, reviewer, client
):
    batch, result = setup_run(lab, analyst)
    points = [
        {"standard": "Higher exact", "concentration": "2", "response": "4"},
        {"standard": "Low", "concentration": "1.00", "response": "1.6"},
        {"standard": "Low replicate", "concentration": "1.0", "response": "2.5"},
        {"standard": "High", "concentration": "3", "response": "5.7"},
    ]
    curve = record(lab, analyst, batch, points=points)
    client.force_login(analyst)
    result_url = reverse("analytical:result-detail", args=[result.pk])
    assert client.post(result_url, entry(calibration_id=curve.pk)).status_code == 302
    evidence = result.revisions.get().calibration_evidence
    curve_fields = RunCalibration.objects.values().get(pk=curve.pk)
    audit_count = AuditEvent.objects.count()

    client.force_login(reviewer)
    url = reverse("analytical:calibration-detail", args=[curve.pk])
    params = {"model": "average_factor", "max_error": "0.0000", "lowest_max_error": "20.00"}
    response = client.get(url, params)
    assert response.status_code == 200
    assert not response.context["fit_form"].errors
    rows = response.context["points"]
    assert [row["standard"] for row in rows] == [point["standard"] for point in points]
    assert [row["error_limit"] for row in rows] == [
        Decimal("0"),
        Decimal("20"),
        Decimal("20"),
        Decimal("0"),
    ]
    assert [row["within_error_limit"] for row in rows] == [True, True, False, False]
    table = standard_points_html(response)
    assert b"Maximum error (%)" in table
    assert b"Limit comparison" in table
    assert b"At or below limit" in table
    assert b"Over limit" in table
    assert b'value="0.0000"' in response.content and b'value="20.00"' in response.content

    response = client.get(url, {"model": "average_factor", "max_error": "250.1234567890"})
    assert all(
        row["error_limit"] == Decimal("250.1234567890") and row["within_error_limit"] is True
        for row in response.context["points"]
    )

    assert client.post(url, params).status_code == 405
    assert RunCalibration.objects.values().get(pk=curve.pk) == curve_fields
    assert result.revisions.get().calibration_evidence == evidence
    assert AuditEvent.objects.count() == audit_count


def test_fit_invalid_error_limits_keep_values_and_recorded_points(lab, analyst, client):
    batch, _ = setup_run(lab, analyst)
    curve = record(lab, analyst, batch)
    client.force_login(analyst)
    url = reverse("analytical:calibration-detail", args=[curve.pk])
    response = client.get(url, {"lowest_max_error": "15.00"})
    form = response.context["fit_form"]
    assert response.status_code == 200
    assert form["model"].value() == "linear"
    assert form["lowest_max_error"].value() == "15.00"
    assert list(form["max_error"].errors) == [
        "Enter a general maximum to compare errors at the lowest concentration."
    ]
    assert response.context["fit"] is None

    for field, value, code in (
        ("max_error", "-1", "min_value"),
        ("max_error", "NaN", "invalid"),
        ("max_error", "1_0", "invalid"),
        ("max_error", "0" * 61, "max_length"),
        ("max_error", "1.00000000001", "max_decimal_places"),
        ("lowest_max_error", "Infinity", "invalid"),
        ("lowest_max_error", "1e999999999999", "max_digits"),
    ):
        response = client.get(url, {"weighting": "equal", "max_error": "25", field: value})
        form = response.context["fit_form"]
        assert response.status_code == 200
        assert list(form.errors) == [field]
        assert form.errors.as_data()[field][0].code == code
        assert form[field].value() == value
        assert response.context["fit"] is None and response.context["points"] == curve.points
        table = standard_points_html(response)
        assert b"Limit comparison" not in table
        assert b">0.0100</td>" in table and b">-0.0200</td>" in table


def test_quadratic_fit_displays_direction_and_per_standard_inverses(lab, analyst, reviewer, client):
    batch, result = setup_run(lab, analyst)
    points = [
        {"standard": "SYN-STD-1", "concentration": "1.00", "response": "2.000"},
        {"standard": "SYN-STD-2", "concentration": "2.0", "response": "4"},
        {"standard": "SYN-STD-3", "concentration": "3", "response": "7.0"},
        {"standard": "SYN-STD-4", "concentration": "3.00", "response": "9.0"},
    ]
    curve = record(lab, analyst, batch, points=points)
    curve_fields = RunCalibration.objects.values().get(pk=curve.pk)
    result_url = reverse("analytical:result-detail", args=[result.pk])
    client.force_login(analyst)
    assert client.post(result_url, entry(calibration_id=curve.pk)).status_code == 302
    revision = result.revisions.values().get()

    client.force_login(reviewer)
    audit_count = AuditEvent.objects.count()
    url = reverse("analytical:calibration-detail", args=[curve.pk])
    response = client.get(url, {"model": "quadratic", "weighting": "inverse_square"})
    assert response.status_code == 200
    assert response.context["fit_form"]["model"].value() == "quadratic"
    assert response.context["fit_form"]["weighting"].value() == "inverse_square"
    html = response.content.decode()
    for shown in (
        "y = a × x² + b × x + intercept",
        "Quadratic coefficient (a)",
        f">1</span> (counts per ({curve.unit})²)",
        "Linear coefficient (b)",
        f">-1</span> (counts per {curve.unit})",
        "Intercept",
        ">2</span> (counts)",
        "Direction over recorded range",
        "Increasing",
        "Predicted response (counts)",
        "Residual (counts)",
        f"Back-calculated concentration ({curve.unit})",
        "Absolute percent error (%)",
        "Instrument-reported linear fit; synthetic",
        ">1.00</td>",
        ">2.000</td>",
        ">-1</td>",
        ">1</td>",
        ">2.79128784748</td>",
        ">6.95707175074</td>",
        "Result revisions using this calibration",
    ):
        assert shown in html
    assert (
        'id="refit-point-reason-4">The observed response is outside the fitted response range.</td>'
        in html
    )
    assert html.count('aria-describedby="refit-point-reason-4">Unavailable</td>') == 1
    assert 'id="refit-unavailable-reason"' not in html
    worksheet = worksheet_html(response)
    assert "Relative standard error (RSE)" in worksheet
    assert (
        "Unavailable because a recorded response is outside the fitted response range." in worksheet
    )
    assert "4 recorded points − 3 fitted terms = 1" in worksheet
    assert PEARSON_R not in worksheet
    assert f'<dt>{R_SQUARED}</dt><dd><span class="vr-id">0.967975830816</span></dd>' in worksheet
    assert client.post(url, {"model": "quadratic", "weighting": "equal"}).status_code == 405
    assert RunCalibration.objects.values().get(pk=curve.pk) == curve_fields
    assert result.revisions.values().get() == revision
    assert AuditEvent.objects.count() == audit_count


@pytest.mark.parametrize(
    ("responses", "reason", "r_squared_value"),
    [
        (("1", "0", "1"), "The fitted curve turns within the recorded concentration range.", "1"),
        (("3", "3", "3"), "The fitted response is constant.", None),
    ],
)
def test_quadratic_fit_explains_when_all_inverses_are_unavailable(
    lab, analyst, reviewer, client, responses, reason, r_squared_value
):
    batch, _ = setup_run(lab, analyst)
    points = [
        {"standard": f"SYN-{x}", "concentration": str(x), "response": response}
        for x, response in enumerate(responses, start=1)
    ]
    points.append({**points[-1], "standard": "SYN-3-REPLICATE"})
    curve = record(lab, analyst, batch, points=points)
    client.force_login(reviewer)

    response = client.get(
        reverse("analytical:calibration-detail", args=[curve.pk]),
        {"model": "quadratic", "weighting": "equal"},
    )

    assert response.status_code == 200
    html = response.content.decode()
    assert f'id="refit-unavailable-reason">{reason}' in html
    assert html.count(reason) == 1
    assert html.count('aria-describedby="refit-unavailable-reason">Unavailable</td>') == 8
    assert "Predicted response (counts)" in html
    assert "Residual (counts)" in html
    shown = (
        CONSTANT_RESPONSE
        if r_squared_value is None
        else f'<span class="vr-id">{r_squared_value}</span>'
    )
    worksheet = worksheet_html(response)
    assert f"<dt>{R_SQUARED}</dt><dd>{shown}</dd>" in worksheet
    assert "Relative standard error (RSE)" in worksheet
    assert f"Unavailable because {reason[0].lower() + reason[1:]}" in worksheet
    assert "4 recorded points − 3 fitted terms = 1" in worksheet


def test_linear_through_origin_fits_all_rows_and_keeps_evidence_read_only(
    lab, analyst, reviewer, client
):
    batch, result = setup_run(lab, analyst)
    points = [
        {"standard": "SYN-LOW", "concentration": "1.00", "response": "1.000"},
        {"standard": "SYN-LOW-REP", "concentration": "1.0", "response": "3"},
        {"standard": "SYN-HIGH", "concentration": "2", "response": "10.0"},
    ]
    curve = record(lab, analyst, batch, points=points)
    client.force_login(analyst)
    result_url = reverse("analytical:result-detail", args=[result.pk])
    assert client.post(result_url, entry(calibration_id=curve.pk)).status_code == 302
    revision = result.revisions.values().get()
    curve_fields = RunCalibration.objects.values().get(pk=curve.pk)
    audit_count = AuditEvent.objects.count()

    client.force_login(reviewer)
    url = reverse("analytical:calibration-detail", args=[curve.pk])
    params = {"model": "linear_origin"}
    response = client.get(url, params)
    assert response.status_code == 200
    fit = response.context["fit"]
    assert fit["slope"] == "4" and fit["intercept"] == "0"
    html = response.content.decode()
    for shown in (
        "y = slope × x",
        f">4</span> (counts per {curve.unit})",
        ">0</span> (counts), fixed",
        "Predicted response (counts)",
        "Residual (counts)",
        f"Back-calculated concentration ({curve.unit})",
        "Absolute percent error (%)",
        ">0.25</td>",
        ">75</td>",
    ):
        assert shown in html
    assert "Calibration factor (counts per" not in html
    worksheet = worksheet_html(response)
    assert "Relative standard error (RSE)" in worksheet
    assert ">58.6301969978</span>%" in worksheet
    assert "3 recorded points − 1 fitted term = 2" in worksheet
    assert R_SQUARED not in worksheet_html(response)
    assert "EPA Method 8000D advises against this combination." not in worksheet_html(response)
    for weighting in ("", "equal"):
        response = client.get(url, {**params, "weighting": weighting})
        assert response.context["fit"] == fit
        assert response.context["fit_form"]["weighting"].value() == weighting
        assert response.context["fit_weighting_label"] == "Unweighted (equal weights)"
    for weighting, label, slope, high_inverse, high_passes in (
        ("inverse", "1/x (inverse concentration)", "3.5", "2.85714285714", True),
        ("inverse_square", "1/x² (inverse concentration squared)", "3", "3.33333333333", False),
    ):
        response = client.get(
            url, {**params, "weighting": weighting, "max_error": "50", "lowest_max_error": "20"}
        )
        assert response.status_code == 200
        assert response.context["fit_form"]["weighting"].value() == weighting
        weighted_fit = response.context["fit"]
        assert (weighted_fit["slope"], weighted_fit["intercept"]) == (slope, "0")
        worksheet = worksheet_html(response)
        assert f"<dt>Weighting</dt><dd>{label}</dd>" in worksheet
        assert "EPA Method 8000D advises against this combination." in worksheet
        assert all(metric not in worksheet for metric in (R_SQUARED, PEARSON_R))
        assert "Relative standard error (RSE)" in worksheet
        assert "3 recorded points − 1 fitted term = 2" in worksheet
        assert response.context["show_error_limits"]
        assert [row["standard"] for row in weighted_fit["rows"]] == [
            point["standard"] for point in points
        ]
        assert weighted_fit["rows"][-1]["back_calculated"] == high_inverse
        assert [row["within_error_limit"] for row in weighted_fit["rows"]] == [
            False,
            True,
            high_passes,
        ]

    assert client.post(url, params).status_code == 405
    assert RunCalibration.objects.values().get(pk=curve.pk) == curve_fields
    assert result.revisions.values().get() == revision
    assert AuditEvent.objects.count() == audit_count


def test_fit_errors_keep_recorded_points_visible(lab, analyst, client):
    batch, _ = setup_run(lab, analyst)
    curve = record(
        lab,
        analyst,
        batch,
        points=[
            {"standard": "SYN-BLANK", "concentration": "0.000", "response": "-0.0200"},
            {"standard": "SYN-LOW", "concentration": "1.00", "response": "2.000"},
        ],
    )
    client.force_login(analyst)
    url = reverse("analytical:calibration-detail", args=[curve.pk])
    assert client.get(url, {"weighting": "equal"}).context["fit"]
    for weighting in ("", "quadratic", "inverse", "inverse_square"):
        response = client.get(url, {"weighting": weighting})
        assert response.status_code == 200 and response.context["fit"] is None
        assert b"Predicted response (counts)" not in response.content
        assert b"Back-calculated concentration (" not in response.content
        assert b"Absolute percent error (%)" not in response.content
        assert R_SQUARED not in worksheet_html(response)
        assert b"SYN-BLANK" in response.content and b"-0.0200" in response.content
        if weighting.startswith("inverse"):
            assert b"Fit unavailable" in response.content
            assert (
                b"Inverse weighting requires every concentration to be greater than zero."
                in response.content
            )
            assert response.context["fit_form"]["weighting"].value() == weighting
        else:
            assert b'aria-invalid="true"' in response.content
            assert response.context["fit_form"].errors["weighting"]

    for params, error in (
        ({"model": "", "weighting": "equal"}, b"Choose a calibration fit model."),
        ({"model": "cubic", "weighting": "equal"}, b"Choose a calibration fit model."),
        ({"model": "quadratic"}, b"Choose a weighting to calculate the fit."),
        (
            {"model": "quadratic", "weighting": "equal"},
            b"A quadratic fit needs at least three distinct concentrations.",
        ),
        (
            {"model": "linear_origin"},
            b"A zero-intercept linear fit requires every concentration to be greater than zero.",
        ),
        (
            {"model": "linear_origin", "weighting": "inverse"},
            b"A zero-intercept linear fit requires every concentration to be greater than zero.",
        ),
        (
            {"model": "linear_origin", "weighting": "inverse_square"},
            b"A zero-intercept linear fit requires every concentration to be greater than zero.",
        ),
    ):
        response = client.get(url, params)
        assert response.status_code == 200 and response.context["fit"] is None
        assert error in response.content
        assert b"Predicted response (counts)" not in response.content
        assert b"SYN-BLANK" in response.content and b"-0.0200" in response.content

    one_point = record(lab, analyst, batch, reference="SYNTHETIC-SINGLE-POINT")
    url = reverse("analytical:calibration-detail", args=[one_point.pk])
    response = client.get(url, {"weighting": "equal"})
    assert response.status_code == 200 and response.context["fit"] is None
    assert b"A linear fit needs at least two distinct concentrations." in response.content
    assert b"SYN-STD-1" in response.content
    response = client.get(url, {"model": "linear_origin"})
    assert response.status_code == 200 and response.context["fit"] is None
    assert b"A linear fit needs at least two distinct concentrations." in response.content
    assert b"SYN-STD-1" in response.content


def test_average_factor_uses_each_point_and_keeps_evidence_read_only(
    lab, analyst, reviewer, client
):
    batch, result = setup_run(lab, analyst)
    curve = record(
        lab,
        analyst,
        batch,
        points=[
            {"standard": "SYN-LOW", "concentration": "1.00", "response": "1.000"},
            {"standard": "SYN-LOW-REP", "concentration": "1.0", "response": "3"},
            {"standard": "SYN-HIGH", "concentration": "2", "response": "10.0"},
        ],
    )
    client.force_login(analyst)
    result_url = reverse("analytical:result-detail", args=[result.pk])
    assert client.post(result_url, entry(calibration_id=curve.pk)).status_code == 302
    revision = result.revisions.values().get()
    curve_fields = RunCalibration.objects.values().get(pk=curve.pk)
    audit_count = AuditEvent.objects.count()

    client.force_login(reviewer)
    url = reverse("analytical:calibration-detail", args=[curve.pk])
    params = {"model": "average_factor"}
    implicit = client.get(url, params)
    assert implicit.status_code == 200
    fit = implicit.context["fit"]
    assert (fit["mean_factor"], fit["factor_sd"], fit["factor_rsd"]) == ("3", "2", "66.6666666667")
    for weighting in ("", "equal"):
        response = client.get(url, {**params, "weighting": weighting})
        assert response.context["fit"] == fit
        assert response.context["fit_form"]["weighting"].value() == weighting

    html = implicit.content.decode()
    for shown in (
        "y = mean factor × x",
        "Mean calibration factor",
        "Sample standard deviation",
        "Relative standard deviation (RSD)",
        "Unweighted (equal weights)",
        f"Calibration factor (counts per {curve.unit})",
        "Predicted response (counts)",
        "Residual (counts)",
        f"Back-calculated concentration ({curve.unit})",
        "Absolute percent error (%)",
        ">0.333333333333</td>",
        ">66.6666666667</td>",
        ">1.00</td>",
        ">1.000</td>",
        "Result revisions using this calibration",
        "Instrument-reported linear fit; synthetic",
    ):
        assert shown in html
    worksheet = worksheet_html(implicit)
    assert "Relative standard error (RSE)" in worksheet
    assert R_SQUARED not in worksheet
    assert "3 recorded points − 1 fitted term = 2" in worksheet
    assert worksheet.count('class="vr-id">66.6666666667</span>%') == 2
    assert client.post(url, params).status_code == 405
    assert RunCalibration.objects.values().get(pk=curve.pk) == curve_fields
    assert result.revisions.values().get() == revision
    assert AuditEvent.objects.count() == audit_count


def test_average_factor_errors_keep_raw_observations_visible(lab, analyst, client):
    batch, _ = setup_run(lab, analyst)
    client.force_login(analyst)
    points = [
        {"standard": "SYN-BLANK", "concentration": "0.000", "response": "-0.0200"},
        {"standard": "SYN-LOW", "concentration": "1.00", "response": "2.000"},
    ]
    curve = record(lab, analyst, batch, points=points)
    url = reverse("analytical:calibration-detail", args=[curve.pk])
    params = {"model": "average_factor"}
    for weighting in ("inverse", "inverse_square"):
        response = client.get(url, {**params, "weighting": weighting})
        assert response.status_code == 200 and response.context["fit"] is None
        assert response.context["fit_form"].errors["weighting"] == [
            "Average calibration factor uses equal weights."
        ]
        assert response.context["fit_form"]["weighting"].value() == weighting
        assert b'aria-invalid="true"' in response.content
        assert b"Predicted response (counts)" not in response.content
        assert b"SYN-BLANK" in response.content and b"-0.0200" in response.content

    response = client.get(url, params)
    assert response.status_code == 200 and response.context["fit"] is None
    assert b"Fit unavailable" in response.content
    assert (
        b"Average calibration factor requires every concentration to be greater than zero."
        in response.content
    )
    assert b"SYN-BLANK" in response.content and b"-0.0200" in response.content

    one_level = record(
        lab,
        analyst,
        batch,
        reference="SYNTHETIC-ONE-LEVEL",
        points=[points[1], {**points[1], "standard": "SYN-LOW-REP", "concentration": "1"}],
    )
    response = client.get(reverse("analytical:calibration-detail", args=[one_level.pk]), params)
    assert response.status_code == 200 and response.context["fit"] is None
    assert (
        b"Average calibration factor needs at least two distinct concentrations."
        in response.content
    )
    assert b"SYN-LOW-REP" in response.content and b"2.000" in response.content


@pytest.mark.parametrize(
    ("responses", "shown"),
    [
        (("2", "4"), 'class="vr-id">0</span>%'),
        (("-2", "4"), "Unavailable when the mean factor is zero or negative."),
        (("-2", "-4"), "Unavailable when the mean factor is zero or negative."),
    ],
)
def test_average_factor_shows_rsd_state(lab, analyst, client, responses, shown):
    batch, _ = setup_run(lab, analyst)
    points = [
        {"standard": f"SYN-{x}", "concentration": str(x), "response": response}
        for x, response in enumerate(responses, start=1)
    ]
    curve = record(lab, analyst, batch, points=points)
    client.force_login(analyst)
    url = reverse("analytical:calibration-detail", args=[curve.pk])
    response = client.get(url, {"model": "average_factor"})
    assert response.status_code == 200 and response.context["fit"]
    assert shown in response.content.decode()


def test_linear_refit_explains_the_error_at_zero_concentration(lab, analyst, reviewer, client):
    batch, _ = setup_run(lab, analyst)
    curve = record(
        lab,
        analyst,
        batch,
        points=[
            {"standard": "SYN-ZERO", "concentration": "0.000", "response": "-1.00"},
            {"standard": "SYN-LOW", "concentration": "1.00", "response": "4"},
            {"standard": "SYN-HIGH", "concentration": "2", "response": "5"},
        ],
    )
    client.force_login(reviewer)
    url = reverse("analytical:calibration-detail", args=[curve.pk])

    response = client.get(url, {"model": "linear", "weighting": "equal"})

    assert response.status_code == 200
    html = response.content.decode()
    assert '<th scope="col" class="text-end">Absolute percent error (%)</th>' in html
    assert '<th scope="row"><span class="vr-preserve-space">SYN-ZERO</span></th>' in html
    assert f"Back-calculated concentration ({curve.unit})" in html
    assert ">-0.222222222222</td>" in html
    assert ">0.000</td>" in html and ">-1.00</td>" in html
    assert html.count(">Unavailable at zero concentration</td>") == 1
    assert ">44.4444444444</td>" in html
    worksheet = worksheet_html(response)
    assert "Relative standard error (RSE)" in worksheet
    assert "Unavailable because a recorded concentration is zero." in worksheet
    assert not response.context["fit_errors"]


@pytest.mark.parametrize(
    ("model", "responses", "reason", "r_squared_shown"),
    [
        ("linear", ("3", "3", "3"), "fitted slope", CONSTANT_RESPONSE),
        ("linear", ("1", "2", "1"), "fitted slope", '<span class="vr-id">0</span>'),
        ("linear_origin", ("-2", "1"), "fitted slope", None),
        ("average_factor", ("-1", "2"), "mean calibration factor", None),
    ],
)
def test_flat_fit_explains_the_unavailable_refit(
    lab, analyst, client, model, responses, reason, r_squared_shown
):
    batch, _ = setup_run(lab, analyst)
    points = [
        {"standard": f"SYN-{x}", "concentration": str(x), "response": response}
        for x, response in enumerate(responses, start=1)
    ]
    curve = record(lab, analyst, batch, points=points)
    client.force_login(analyst)

    response = client.get(
        reverse("analytical:calibration-detail", args=[curve.pk]),
        {"model": model, "weighting": "equal"},
    )

    assert response.status_code == 200
    html = response.content.decode()
    assert "Predicted response (counts)" in html
    assert "Residual (counts)" in html
    assert f"Back-calculated concentration ({curve.unit})" in html
    assert "Absolute percent error (%)" in html
    assert (
        f"Back-calculated concentration and absolute percent error are unavailable because the "
        f"{reason} is zero."
    ) in html
    assert html.count('aria-describedby="refit-unavailable-reason">Unavailable</td>') == (
        2 * len(responses)
    )
    worksheet = worksheet_html(response)
    assert "Relative standard error (RSE)" in worksheet
    assert f"Unavailable because the {reason} is zero." in worksheet
    if r_squared_shown is None:
        assert R_SQUARED not in worksheet
        assert PEARSON_R not in worksheet
    else:
        assert f"<dt>{R_SQUARED}</dt><dd>{r_squared_shown}</dd>" in worksheet
        assert f"<dt>{PEARSON_R}</dt><dd>{r_squared_shown}</dd>" in worksheet
    assert not response.context["fit_errors"]


@pytest.mark.parametrize(("model", "terms"), [("linear", 2), ("quadratic", 3)])
def test_rse_explains_insufficient_degrees_of_freedom(lab, analyst, client, model, terms):
    batch, _ = setup_run(lab, analyst)
    points = [
        {"standard": f"SYN-{x}", "concentration": str(x), "response": str(x**2)}
        for x in range(1, terms + 1)
    ]
    curve = record(lab, analyst, batch, points=points)
    client.force_login(analyst)

    response = client.get(
        reverse("analytical:calibration-detail", args=[curve.pk]),
        {"model": model, "weighting": "equal"},
    )

    assert response.status_code == 200
    worksheet = worksheet_html(response)
    assert "Relative standard error (RSE)" in worksheet
    assert f"{terms} recorded points − {terms} fitted terms = 0" in worksheet
    assert (
        "Unavailable because there are too few recorded points for the number of fitted terms."
        in worksheet
    )
    assert not response.context["fit_errors"]


def test_csv_bounds_errors_keep_input(lab, analyst, client):
    batch, _ = setup_run(lab, analyst)
    data = curve_data(lab)
    for points in (
        "standard,concentration,response\n",
        "x,y,z\na,1,2",
        "standard,concentration,response\n" + "s,1,2\n" * 51,
    ):
        form = CalibrationForm({**data, "points": points}, batch=batch)
        assert not form.is_valid() and "points" in form.errors
    client.force_login(analyst)
    data["points"] = "standard,concentration,response\nSYN,-1,2"
    response = client.post(reverse("analytical:calibration-create", args=[batch.pk]), data)
    assert response.status_code == 200 and b"SYN,-1,2" in response.content
    assert not RunCalibration.objects.exists()


def test_explicit_link_correction_and_stale_token(lab, analyst, client):
    batch, result = setup_run(lab, analyst)
    curve = record(lab, analyst, batch)
    client.force_login(analyst)
    url = reverse("analytical:result-detail", args=[result.pk])
    page = client.get(url)
    assert page.context["form"]["expected_revision"].value() == 0
    assert page.context["form"]["calibration_id"].value() is None
    assert client.post(url, entry(calibration_id=curve.pk)).status_code == 302
    first = result.revisions.get()
    assert first.calibration_id == curve.pk
    detail = client.get(url)
    assert curve.reference.encode() in detail.content
    assert detail.context["form"]["calibration_id"].value() is None
    stale = client.post(url, entry(calibration_id=curve.pk, reason="Synthetic correction"))
    assert stale.status_code == 200 and result.revisions.count() == 1
    saved = client.post(url, entry(expected_revision=1, reason="Synthetic unlinked correction"))
    assert saved.status_code == 302
    assert result.revisions.get(number=2).calibration_id is None
    assert result.revisions.get(number=1).calibration_id == curve.pk
    assert client.get(reverse("analytical:calibration-detail", args=[curve.pk])).status_code == 200


def test_unoffered_curve_and_verification_cannot_be_posted(lab, analyst, client):
    batch, result = setup_run(lab, analyst)
    copper = record(lab, analyst, batch, definition_id=lab["defs"]["Copper"].pk)
    other = services.create_batch(actor=analyst, method=lab["method"], matrix="water")
    foreign = record(lab, analyst, other)
    client.force_login(analyst)
    url = reverse("analytical:result-detail", args=[result.pk])
    choices = dict(client.get(url).context["form"].fields["calibration_id"].choices)
    assert str(copper.pk) not in choices and str(foreign.pk) not in choices
    for data in (
        entry(calibration_id=copper.pk),
        entry(calibration_id=foreign.pk),
        entry(calibration_verification_id=999999),
        entry(expected_revision=""),
    ):
        response = client.post(url, data)
        assert response.status_code == 200 and response.context["form"].errors
    assert not result.revisions.exists()


def test_verification_is_visible_and_evidence_contributors_cannot_review(
    lab, analyst, analyst2, both, reviewer, client
):
    batch, result = setup_run(lab, analyst)
    curve = record(lab, both, batch)
    sample = services.add_qc_sample(
        actor=analyst, batch_id=batch.pk, qc_type="calibration_verification", label="SYN-CCV"
    )
    measurement = services.record_qc_measurement(
        actor=analyst2,
        qc_sample_id=sample.pk,
        definition_id=lab["defs"]["Lead"].pk,
        observed_text="10.0100",
        reporting_limit_applied="0.005",
        spike_value="10",
        analysis_started_at=timezone.now() - timedelta(hours=2),
    )
    client.force_login(analyst)
    url = reverse("analytical:result-detail", args=[result.pk])
    assert (
        client.post(
            url, entry(calibration_id=curve.pk, calibration_verification_id=measurement.pk)
        ).status_code
        == 302
    )
    revision = result.revisions.get()
    assert revision.calibration_verification_id == measurement.pk
    html = client.get(url).content.decode()
    assert "SYN-CCV" in html and "10.0100" in html and "true value" in html
    assert "Not evaluated</span>" in html and "No recovery limit is configured." in html
    curve_url = reverse("analytical:calibration-detail", args=[curve.pk])
    assert "Not evaluated</span>" in result_revisions_html(client.get(curve_url))
    empty = client.get(curve_url, {"recovery": "fail"}).content.decode()
    assert "No revisions with failed recovery" in empty
    assert "Superseded observations only</a>" not in empty
    combined = client.get(
        curve_url, {"recovery": "fail", "verification": "superseded"}
    ).content.decode()
    assert "No result revisions match these filters" in combined
    assert f'href="{curve_url}?recovery=fail#result-revisions">Clear superseded filter</a>' in (
        combined
    )
    assert (
        f'href="{curve_url}?verification=superseded#result-revisions">'
        "Include all recovery assessments</a>" in combined
    )
    # Freeze the identifying text even when the mutable QC sample label changes.
    sample.label = "SYN-RENAMED"
    sample.save(update_fields=["label"])
    assert "SYN-CCV" in client.get(url).content.decode()
    services.submit_result(actor=analyst, revision_id=revision.pk)
    from analytical.selectors import review_queue_queryset

    for contributor in (both, analyst2):
        queued = review_queue_queryset(contributor).get(pk=batch.pk)
        assert (queued.awaiting, queued.own_count, queued.reviewable) == (1, 1, 0)
    queued = review_queue_queryset(reviewer).get(pk=batch.pk)
    assert (queued.awaiting, queued.own_count, queued.reviewable) == (1, 0, 1)
    client.force_login(both)
    queue = client.get(reverse("analytical:review-list"))
    assert queue.context["page_obj"][0].reviewable == 0
    assert b"selected calibration evidence" in queue.content
    review = client.get(reverse("analytical:review-batch", args=[batch.pk]))
    assert review.status_code == 200 and b"Your work" in review.content
    assert curve.reference.encode() in review.content and b"SYN-CCV" in review.content


def test_batch_calibration_pagination_is_independent(lab, analyst, client):
    batch, _ = setup_run(lab, analyst)
    for number in range(26):
        record(lab, analyst, batch, reference=f"SYNTHETIC-CURVE-{number:02}")
    client.force_login(analyst)
    url = reverse("analytical:batch-detail", args=[batch.pk])
    response = client.get(url, {"cal_page": 2})
    assert response.status_code == 200
    assert response.context["calibration_page"].number == 2
    assert response.context["page_obj"].number == 1
    assert len(response.context["calibration_page"]) == 1
    assert b"cal_page=1" in response.content
    assert b"SYNTHETIC-CURVE-00" in response.content


def test_verification_followup_filters_all_revisions_using_this_curve(
    lab, analyst, reviewer, client
):
    batch, first = setup_run(lab, analyst)
    second_test = RequestedTest.objects.get(
        sample=lab["samples"][1], definition=lab["defs"]["Lead"]
    )
    services.add_tests_to_batch(
        actor=analyst, batch_id=batch.pk, requested_test_ids=[second_test.pk]
    )
    second = Result.objects.get(requested_test=second_test)
    curve = record(lab, analyst, batch)
    other_curve = record(lab, analyst, batch, reference="SYNTHETIC-OTHER-CURVE")
    limit = QCLimit.objects.create(
        definition=lab["defs"]["Lead"],
        qc_type="calibration_verification",
        measure="recovery",
        upper=Decimal("100"),
    )

    sample = services.add_qc_sample(
        actor=analyst, batch_id=batch.pk, qc_type="calibration_verification", label="SYN-ORIGINAL"
    )
    observation = {
        "actor": analyst,
        "qc_sample_id": sample.pk,
        "definition_id": lab["defs"]["Lead"].pk,
        "reporting_limit_applied": "0.005",
        "spike_value": "10",
        "analysis_started_at": timezone.now() - timedelta(hours=2),
    }
    # The event's displayed recovery rounds to 100%, but its recorded assessment is Fail.
    check = services.record_qc_measurement(observed_text="10.00000001", **observation)

    def enter(result, check_id=None, *, calibration_id=curve.pk):
        return services.enter_result(
            actor=analyst,
            result_id=result.pk,
            supplied_text="0.0200",
            reporting_limit_applied="0.005",
            dilution_factor="1",
            analysis_started_at=timezone.now() - timedelta(hours=1),
            calibration_id=calibration_id,
            calibration_verification_id=check_id,
        )

    first_stale = enter(first, check.pk)
    second_stale = enter(second, check.pk)
    enter(second, check.pk, calibration_id=other_curve.pk)
    sample.label = "SYN-CORRECTED"
    sample.save(update_fields=["label"])
    corrected = services.record_qc_measurement(
        observed_text="10.0000", reason="Synthetic transcription correction", **observation
    )
    fail_sample = services.add_qc_sample(
        actor=analyst,
        batch_id=batch.pk,
        qc_type="calibration_verification",
        label="SYN-CURRENT-FAIL",
    )
    fail_observation = {**observation, "qc_sample_id": fail_sample.pk}
    services.record_qc_measurement(observed_text="10.0000", **fail_observation)
    failing_correction = services.record_qc_measurement(
        observed_text="11.0000", reason="Synthetic transcription correction", **fail_observation
    )
    current_failures = [enter(second, failing_correction.pk) for _ in range(24)]
    unlinked = enter(first)
    for _ in range(24):
        current = enter(first, corrected.pk)
    limit.upper = Decimal("90")
    limit.save()

    client.force_login(reviewer)
    url = reverse("analytical:calibration-detail", args=[curve.pk])
    audit_count = AuditEvent.objects.count()
    unfiltered = client.get(url)
    page_obj = unfiltered.context["page_obj"]
    assert page_obj.paginator.count == 51
    assert first_stale not in page_obj.object_list and second_stale not in page_obj.object_list
    all_html = result_revisions_html(unfiltered)
    assert f"SYN-CORRECTED · observation {corrected.pk}" in all_html
    assert "Current observation" in all_html and "Not linked" in all_html
    assert "Recovery at observation entry" in all_html
    assert "Pass</span>" in all_html and "Fail</span>" not in all_html
    result_url = reverse("analytical:result-detail", args=[first.pk])
    for revision in (current, unlinked):
        assert f'href="{result_url}#revision-{revision.number}"' in all_html

    params = {"weighting": "equal", "per_page": "25", "verification": "superseded"}
    filtered = client.get(url, params)
    page_obj = filtered.context["page_obj"]
    assert list(page_obj) == [second_stale, first_stale]
    assert page_obj.paginator.count == 2
    filtered_table = result_revisions_html(filtered)
    assert f"SYN-ORIGINAL · observation {check.pk}" in filtered_table
    assert "Superseded observation</" in filtered_table
    assert "Fail</span>" in filtered_table
    assert "Current observation" not in filtered_table and "SYN-CORRECTED" not in filtered_table
    assert f'href="{result_url}#revision-{first_stale.number}"' in filtered_table
    second_url = reverse("analytical:result-detail", args=[second.pk])
    assert f'href="{second_url}#revision-{second_stale.number}"' in filtered_table
    filtered_html = filtered.content.decode()
    assert 'type="hidden" name="verification" value="superseded"' in filtered_html
    assert filtered.context["fit_form"]["weighting"].value() == "equal"

    clear_query = escape(urlencode({"weighting": "equal", "per_page": "25"}))
    clear_href = f'href="{url}?{clear_query}#result-revisions"'
    assert clear_href in filtered_html
    invalid = client.get(url, {**params, "verification": "unknown", "page": 2})
    assert invalid.context["page_obj"].paginator.count == 0
    invalid_html = invalid.content.decode()
    assert "These filters cannot be applied" in invalid_html and clear_href in invalid_html

    recovery_params = {"weighting": "equal", "per_page": "25", "recovery": "fail"}
    failures = client.get(url, recovery_params)
    failure_page = failures.context["page_obj"]
    assert failure_page.paginator.count == 26
    assert list(failure_page) == [*reversed(current_failures), second_stale]
    failure_table = result_revisions_html(failures)
    assert failure_table.count("Fail</span>") == 25
    assert "Current observation" in failure_table and "Superseded observation" in failure_table
    assert 'type="hidden" name="recovery" value="fail"' in worksheet_html(failures)
    next_query = escape(urlencode({**recovery_params, "page": 2}))
    assert f'href="?{next_query}" rel="next"' in failures.content.decode()
    next_page = client.get(url, {**recovery_params, "page": 2})
    assert list(next_page.context["page_obj"]) == [first_stale]
    assert f'href="{result_url}#revision-{first_stale.number}"' in result_revisions_html(next_page)
    assert clear_href in next_page.content.decode()

    combined_params = {**recovery_params, "verification": "superseded"}
    combined = client.get(url, combined_params)
    assert list(combined.context["page_obj"]) == [second_stale, first_stale]
    combined_html = combined.content.decode()
    assert "Clear superseded filter</a>" in combined_html
    assert "Include all recovery assessments</a>" in combined_html
    invalid = client.get(url, {**combined_params, "recovery": "pass", "page": 2})
    assert invalid.context["page_obj"].paginator.count == 0
    assert "These filters cannot be applied" in invalid.content.decode()
    assert clear_href in invalid.content.decode()

    assert AuditEvent.objects.count() == audit_count
    first_stale.refresh_from_db()
    assert first_stale.calibration_verification_id == check.pk
    assert first_stale.calibration_evidence["verification"]["label"] == "SYN-ORIGINAL"


def test_recovery_filter_uses_the_exact_measure_and_entry_event(
    lab, analyst, reviewer, client, monkeypatch
):
    batch, result = setup_run(lab, analyst)
    curve = record(lab, analyst, batch)
    sample = services.add_qc_sample(
        actor=analyst, batch_id=batch.pk, qc_type="calibration_verification", label="SYN-CCV"
    )
    QCLimit.objects.create(
        definition=lab["defs"]["Lead"],
        qc_type="calibration_verification",
        measure="recovery",
        upper=Decimal("100"),
    )
    record_event = services.record_event

    def record_composite_evaluation(**kwargs):
        if kwargs["action"] == "qc.measured":
            evaluation = kwargs["after"]["evaluation"]
            evaluation["status"] = "fail"
            evaluation["measures"].append({"measure": "rpd", "status": "fail"})
        return record_event(**kwargs)

    monkeypatch.setattr(services, "record_event", record_composite_evaluation)
    check = services.record_qc_measurement(
        actor=analyst,
        qc_sample_id=sample.pk,
        definition_id=lab["defs"]["Lead"].pk,
        observed_text="10",
        reporting_limit_applied="0.005",
        spike_value="10",
        analysis_started_at=timezone.now() - timedelta(hours=2),
    )
    record_event(
        actor=analyst,
        action="qc.other_event",
        obj=check,
        after={"evaluation": {"measures": [{"measure": "recovery", "status": "fail"}]}},
    )
    client.force_login(analyst)
    response = client.post(
        reverse("analytical:result-detail", args=[result.pk]),
        entry(calibration_id=curve.pk, calibration_verification_id=check.pk),
    )
    assert response.status_code == 302

    client.force_login(reviewer)
    url = reverse("analytical:calibration-detail", args=[curve.pk])
    assert "Pass</span>" in result_revisions_html(client.get(url))
    response = client.get(url, {"recovery": "fail"})
    assert response.context["page_obj"].paginator.count == 0
    assert b"No revisions with failed recovery" in response.content


def test_bottle_form_does_not_offer_calibration_evidence(lab, analyst, client):
    from .test_calculations import rule_for

    batch, result = setup_run(lab, analyst)
    rule_for(lab["defs"]["Lead"], "bod_bottles")
    client.force_login(analyst)
    response = client.get(reverse("analytical:result-bottles", args=[result.pk]))
    assert response.status_code == 200
    form = response.context["form"]
    assert "calibration_id" not in form.fields
    assert "calibration_verification_id" not in form.fields
    assert form["expected_revision"].value() == result.latest_number
    assert b'name="calibration_id"' not in response.content
    assert b'name="calibration_verification_id"' not in response.content
