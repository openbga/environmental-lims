"""Starting a draft chain of custody from a packed kit: the draft equals the kit, the refusal is the
same for every kit the person cannot use, one kit has one live record, and the kit's bottle codes
behave like any planned code (labels, the field lookup, the submitted version, receipt)."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connections
from django.urls import reverse

from catalog.models import BottleType
from commercial import kit_custody, submissions
from commercial.labels import planned_labels
from commercial.models import Submission, SubmissionBottle, SubmissionKit
from core.models import AuditEvent
from receipt.kits import pack_kit, save_kit_template

from .conftest import make_user, sample_data
from .kit_helpers import bottle, codes, pack, start
from .test_field_device_views import _register_browser
from .test_submissions import current, submit

pytestmark = pytest.mark.django_db

UNAVAILABLE = kit_custody.UNAVAILABLE


# ------------------------------------------------------------------------------ the draft


def test_the_draft_equals_the_kit_snapshot(lab, kits):
    kit = kits["a"]
    submission = start(lab, kit)

    assert submission.status == Submission.Status.DRAFT
    assert submission.project == lab["a"]["project"]
    assert submission.client == lab["a"]["client"]
    assert submission.coc_reference == kit.number
    assert submission.created_by == lab["a"]["user"]
    metals, nitrate = list(submission.samples.order_by("position"))

    assert metals.client_sample_id == f"{kit.number}-L1"
    assert metals.matrix == "water"
    assert set(metals.tests.all()) == {lab["tests"]["lead"], lab["tests"]["copper"]}
    [container] = metals.containers.all()
    first_line, second_line = list(kit.lines.order_by("position"))
    # The exact volume and the unit, the container type and the preservative as packed.
    assert container.description == "Amber glass"  # the volume is a bottle fact, not text
    assert container.preservation == "Nitric acid to pH < 2"
    assert container.quantity == 2
    assert codes(metals) == [b.code for b in first_line.bottles.order_by("sequence")]

    assert set(nitrate.tests.all()) == {lab["tests"]["nitrate"]}
    [container] = nitrate.containers.all()
    assert (container.description, container.preservation, container.quantity) == (
        "Amber glass",
        "None",
        1,
    )
    assert codes(nitrate) == [b.code for b in second_line.bottles.order_by("sequence")]
    # Every bottle of the kit is a planned bottle of the draft, once.
    assert sorted(codes(metals) + codes(nitrate)) == sorted(b.code for b in kit.bottles.all())


def test_a_kit_number_or_any_of_its_bottle_codes_starts_the_record_in_either_case(lab, kits):
    kit = kits["a"]
    bottle_code = kit.bottles.order_by("sequence").last().code
    for reference in (kit.number, f"  {kit.number.lower()} ", bottle_code, bottle_code.lower()):
        assert kit_custody.startable_kit(lab["a"]["user"], reference) == kit
    submission = start(lab, kit, reference=f" {bottle_code.lower()} ")
    assert submission.kit_link.kit == kit


@pytest.mark.parametrize(
    "reference",
    [
        "",
        "KIT",
        "KIT-12",
        "KIT-0000001",
        "KIT-000001-01",
        "KIT-000001-0001",
        "PLN-1-2-01",
        "KIT 000001",
        "KIT-00000١",
        "KIT-000001-00١",
        "KIT-000001\n-001",
        "KIT-000001-001 extra",
    ],
)
def test_the_reference_grammar_is_strict(lab, kits, reference):
    assert kit_custody.parse_reference(reference) is None
    assert kit_custody.startable_kit(lab["a"]["user"], reference) is None


def test_a_long_run_of_digits_is_refused_without_a_lookup_or_a_crash(lab, kits):
    assert kit_custody.parse_reference("KIT-" + "9" * 40) is None
    assert kit_custody.startable_kit(lab["a"]["user"], "KIT-" + "9" * 18) is None


def test_the_draft_events_the_link_and_the_kit_history(lab, kits):
    kit = kits["a"]
    submission = start(lab, kit)
    link = SubmissionKit.objects.get()
    assert (link.submission, link.kit, link.started_by) == (submission, kit, lab["a"]["user"])
    assert submission.revision == 2  # created, then its samples saved together

    on_submission = AuditEvent.objects.filter(
        object_type="commercial.submission", object_id=str(submission.pk)
    )
    assert [e.action for e in on_submission.order_by("occurred_at", "pk")] == [
        "submission.created",
        "submission.sample_saved",
        "submission.sample_saved",
        "submission.kit_started",
    ]
    started = on_submission.get(action="submission.kit_started")
    assert started.actor == lab["a"]["user"]
    assert started.after["kit"] == kit.number
    assert sorted(code for found in started.after["bottle_codes"].values() for code in found) == (
        sorted(b.code for b in kit.bottles.all())
    )
    on_kit = AuditEvent.objects.get(
        object_type="receipt.kit", object_id=str(kit.pk), action="receipt.kit.custody_started"
    )
    assert on_kit.after["submission"] == submission.number
    assert on_kit.actor == lab["a"]["user"]


def test_a_failure_after_the_samples_leaves_nothing_behind(lab, kits, monkeypatch):
    def broken(**kwargs):
        raise RuntimeError("audit store down")

    monkeypatch.setattr(kit_custody, "record_event", broken)
    with pytest.raises(RuntimeError):
        start(lab, kits["a"])
    assert not Submission.objects.exists()
    assert not SubmissionKit.objects.exists() and not SubmissionBottle.objects.exists()


def test_a_line_is_split_into_samples_of_at_most_twenty_bottles(lab, kits):
    big = pack(
        lab,
        "a",
        [{"bottle_type": kits["metals"], "quantity": 45, "tests": [lab["tests"]["lead"]]}],
        name="Large",
    )
    submission = start(lab, big)
    samples = list(submission.samples.order_by("position"))
    assert [s.client_sample_id for s in samples] == [f"{big.number}-L1{x}" for x in "ABC"]
    assert [s.container_total for s in samples] == [20, 20, 5]
    assert sum((codes(s) for s in samples), []) == [
        b.code for b in big.bottles.order_by("sequence")
    ]


# ---------------------------------------------------------------------- the same refusal


def refusal(lab, reference, key="a"):
    with pytest.raises(ValidationError) as caught:
        kit_custody.start_custody_record(actor=lab[key]["user"], reference=reference)
    return caught.value.messages


def test_unknown_foreign_and_unusable_kits_get_one_refusal(lab, kits):
    from receipt.models import Project

    second = Project.objects.create(client=lab["a"]["client"], name="Second")
    template, _ = save_kit_template(
        actor=lab["pm"], project=second, name="Second", lines=kits["lines"]
    )
    inactive_project = pack_kit(actor=lab["pm"], template=template)
    second.is_active = False
    second.save()

    retired_test = pack(
        lab,
        "a",
        [{"bottle_type": kits["nitrate"], "quantity": 1, "tests": [lab["tests"]["nitrate"]]}],
        name="Retired test",
    )
    lab["tests"]["nitrate"].is_active = False
    lab["tests"]["nitrate"].save()

    mixed = pack(
        lab,
        "a",
        [
            {
                "bottle_type": kits["both"],
                "quantity": 1,
                "tests": [lab["tests"]["lead"], lab["tests"]["soil_lead"]],
            }
        ],
        name="Mixed matrix",
    )
    references = {
        "unknown": "KIT-999999",
        "unknown bottle": f"{kits['a'].number}-099",
        "foreign": kits["b"].number,
        "foreign bottle": kits["b"].bottles.first().code,
        "inactive project": inactive_project.number,
        "retired test": retired_test.number,
        "mixed matrix": mixed.number,
        "not a kit": "PLN-1-2-01",
    }
    messages = {name: refusal(lab, ref) for name, ref in references.items()}
    assert set(map(tuple, messages.values())) == {(UNAVAILABLE,)}, messages
    for ref in references.values():
        assert kit_custody.startable_kit(lab["a"]["user"], ref) is None
    # Nothing was created by any attempt.
    assert not Submission.objects.exists() and not SubmissionKit.objects.exists()


def test_an_inactive_client_gets_the_same_refusal(lab, kits):
    lab["a"]["client"].is_active = False
    lab["a"]["client"].save()
    assert refusal(lab, kits["a"].number) == [UNAVAILABLE]


def test_a_retired_method_is_unusable_like_a_retired_test(lab, kits):
    method = lab["tests"]["lead"].method
    method.is_active = False
    method.save()
    assert refusal(lab, kits["a"].number) == [UNAVAILABLE]


def test_only_client_users_start_records(lab, kits):
    for staff in (lab["custodian"], lab["pm"], lab["admin"]):
        with pytest.raises(PermissionDenied):
            kit_custody.start_custody_record(actor=staff, reference=kits["a"].number)
        assert kit_custody.startable_kit(staff, kits["a"].number) is None
    inactive = make_user("gone", client=lab["a"]["client"])
    inactive.is_active = False
    inactive.save()
    with pytest.raises(PermissionDenied):
        kit_custody.start_custody_record(actor=inactive, reference=kits["a"].number)


def test_a_kit_of_another_client_is_not_revealed_even_when_it_has_a_record(lab, kits):
    start(lab, kits["b"], key="b")
    # Client A learns nothing about B's kit, started or not.
    assert refusal(lab, kits["b"].number) == [UNAVAILABLE]
    assert refusal(lab, kits["b"].bottles.first().code) == [UNAVAILABLE]


# ------------------------------------------------------------------ one kit, one live record


def test_a_started_kit_cannot_start_a_second_record_until_the_draft_is_discarded(lab, kits):
    kit = kits["a"]
    first = start(lab, kit)
    colleague = make_user("colleague", client=lab["a"]["client"])
    lab["a"]["colleague"] = {"user": colleague}
    for key, reference in (("a", kit.number), ("a", kit.bottles.first().code)):
        [message] = refusal(lab, reference, key)
        assert first.number in message
    with pytest.raises(ValidationError) as caught:
        kit_custody.start_custody_record(actor=colleague, reference=kit.number)
    assert first.number in caught.value.messages[0]
    assert Submission.objects.count() == 1

    submissions.discard_draft(actor=lab["a"]["user"], submission_id=first.pk)
    assert not SubmissionKit.objects.exists() and not SubmissionBottle.objects.exists()
    released = AuditEvent.objects.get(
        object_type="receipt.kit", action="receipt.kit.custody_released"
    )
    assert released.after["submission"] == first.number and released.object_id == str(kit.pk)

    second = start(lab, kit)
    assert second.pk != first.pk
    assert [c for s in second.samples.all() for c in codes(s)]  # the same codes again
    assert sorted(c for s in second.samples.all() for c in codes(s)) == sorted(
        b.code for b in kit.bottles.all()
    )


@pytest.mark.parametrize("stage", ["submitted", "accepted", "cancelled"])
def test_a_record_that_left_the_draft_keeps_the_kit(lab, kits, stage):
    submission = start(lab, kits["a"])
    for sample in submission.samples.all():
        submissions.save_sample(
            actor=lab["a"]["user"],
            submission_id=submission.pk,
            expected_revision=current(submission),
            sample_id=sample.pk,
            tests=list(sample.tests.all()),
            containers=[],
            **sample_data(lab, client_sample_id=sample.client_sample_id, matrix=sample.matrix),
        )
    submit(lab, submission)
    if stage in ("accepted", "cancelled"):
        submissions.accept_submission(
            actor=lab["pm"], submission_id=submission.pk, snapshot_number=1
        )
    if stage == "cancelled":
        submission.refresh_from_db()
        submissions.cancel_expected_submission(
            actor=lab["custodian"],
            submission_id=submission.pk,
            expected_revision=submission.revision,
            reason="Not shipping",
        )
    [message] = refusal(lab, kits["a"].number)
    assert submission.number in message
    with pytest.raises(ValidationError):
        submissions.discard_draft(actor=lab["a"]["user"], submission_id=submission.pk)
    assert SubmissionKit.objects.filter(kit=kits["a"]).exists()


def test_a_repeated_request_with_the_same_token_returns_the_same_record(lab, kits):
    token = uuid.uuid4()
    first = start(lab, kits["a"], token=token)
    again = start(lab, kits["a"], token=token)
    assert again.pk == first.pk
    assert Submission.objects.count() == 1 and SubmissionBottle.objects.count() == 3
    # The token of a record for something else is not reusable for a kit.
    other = submissions.create_submission(
        actor=lab["a"]["user"], token=uuid.uuid4(), project=lab["a"]["project"], coc_reference="X"
    )
    assert refusal(lab, kits["a"].number) != [UNAVAILABLE]  # already started: names its record
    third = pack(lab, "a", kits["lines"], name="Third")
    with pytest.raises(ValidationError):
        start(lab, third, token=other.token)


@pytest.mark.django_db(transaction=True)
def test_two_simultaneous_starts_make_exactly_one_record(lab, kits, monkeypatch):
    import threading
    import time

    from accounts.models import User

    reference, user_id = kits["a"].number, lab["a"]["user"].pk
    barrier = threading.Barrier(2)
    real = submissions.create_submission

    def slow(**kwargs):
        # Whoever holds the locks stays inside its transaction long enough for the other to
        # have passed any check made before the locks.
        time.sleep(1.5)
        return real(**kwargs)

    monkeypatch.setattr(submissions, "create_submission", slow)

    def attempt(_):
        try:
            barrier.wait(timeout=10)
            actor = User.objects.get(pk=user_id)
            return kit_custody.start_custody_record(actor=actor, reference=reference).number
        except ValidationError as exc:
            return exc.messages[0]
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert sum(r.startswith("SUB-") for r in results) == 1, results
    assert sum("already started" in r for r in results) == 1, results
    assert Submission.objects.count() == 1
    assert SubmissionKit.objects.count() == 1 and SubmissionBottle.objects.count() == 3
    assert AuditEvent.objects.filter(action="receipt.kit.custody_started").count() == 1


def test_the_database_allows_one_link_per_kit_and_one_assignment_per_bottle(lab, kits):
    from django.db import IntegrityError, transaction

    first = start(lab, kits["a"])
    other = submissions.create_submission(
        actor=lab["a"]["user"], token=None, project=lab["a"]["project"], coc_reference="Y"
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        SubmissionKit.objects.create(submission=other, kit=kits["a"], started_by=lab["a"]["user"])
    sample = other.samples.create(
        client_sample_id="Z", matrix="water", collector_name="", collection_location=""
    )
    taken = SubmissionBottle.objects.filter(sample__submission=first).first().kit_bottle
    with pytest.raises(IntegrityError), transaction.atomic():
        SubmissionBottle.objects.create(sample=sample, kit_bottle=taken, position=1)


# ----------------------------------------------------------------- editing the started draft


def test_kit_samples_keep_their_containers_and_codes_when_edited(lab, kits):
    submission = start(lab, kits["a"])
    sample = submission.samples.order_by("position").first()
    before_codes = codes(sample)
    before = [(c.description, c.preservation, c.quantity) for c in sample.containers.all()]
    submissions.save_sample(
        actor=lab["a"]["user"],
        submission_id=submission.pk,
        expected_revision=current(submission),
        sample_id=sample.pk,
        tests=list(sample.tests.all()),
        # Whatever containers arrive with the form are ignored for kit bottles.
        containers=[{"description": "Something else", "preservation": "", "quantity": 7}],
        **sample_data(lab, client_sample_id="Outfall 001 metals", matrix="water"),
    )
    sample.refresh_from_db()
    assert sample.client_sample_id == "Outfall 001 metals" and sample.collector_name == "J. Sampler"
    assert [(c.description, c.preservation, c.quantity) for c in sample.containers.all()] == before
    assert codes(sample) == before_codes


def test_a_record_started_from_a_kit_stays_with_the_kits_project(lab, kits):
    from receipt.models import Project

    submission = start(lab, kits["a"])
    elsewhere = Project.objects.create(client=lab["a"]["client"], name="Another project")
    with pytest.raises(ValidationError) as caught:
        submissions.update_submission(
            actor=lab["a"]["user"],
            submission_id=submission.pk,
            expected_revision=current(submission),
            project=elsewhere,
            coc_reference="Changed",
        )
    assert "stays with that kit's project" in str(caught.value)
    submissions.update_submission(  # the other header details can change
        actor=lab["a"]["user"],
        submission_id=submission.pk,
        expected_revision=current(submission),
        project=lab["a"]["project"],
        coc_reference="Field COC 7",
    )
    submission.refresh_from_db()
    assert submission.coc_reference == "Field COC 7"


def test_a_sample_added_by_hand_gets_generated_codes_beside_the_kit_samples(lab, kits):
    submission = start(lab, kits["a"])
    extra = submissions.save_sample(
        actor=lab["a"]["user"],
        submission_id=submission.pk,
        expected_revision=current(submission),
        tests=[lab["tests"]["lead"]],
        containers=[{"description": "250 mL HDPE", "preservation": "", "quantity": 1}],
        **sample_data(lab, client_sample_id="Extra"),
    )
    assert codes(extra) == [f"PLN-{submission.pk}-{extra.pk}-01"]
    assert all(
        c.startswith("KIT-") for s in submission.samples.exclude(pk=extra.pk) for c in codes(s)
    )


def test_removing_a_kit_sample_removes_its_codes_from_the_draft(lab, kits):
    submission = start(lab, kits["a"])
    sample = submission.samples.order_by("position").last()
    removed = codes(sample)
    submissions.delete_sample(
        actor=lab["a"]["user"],
        submission_id=submission.pk,
        sample_id=sample.pk,
        expected_revision=current(submission),
    )
    assert not SubmissionBottle.objects.filter(kit_bottle__code__in=removed).exists()
    event = AuditEvent.objects.get(
        object_type="commercial.submission",
        object_id=str(submission.pk),
        action="submission.sample_removed",
    )
    assert event.before["kit_bottle_codes"] == removed  # the audit says which codes left
    assert SubmissionKit.objects.filter(submission=submission).exists()
    labels = planned_labels(submission)
    assert not {label.code for label in labels} & set(removed)


# ------------------------------------------------------- the codes behave like planned codes


def test_labels_carry_the_kit_codes_and_say_which_kit(lab, kits):
    kit = kits["a"]
    submission = start(lab, kit)
    labels = planned_labels(submission, draft_revision=submission.revision)
    assert sorted(label.code for label in labels) == sorted(b.code for b in kit.bottles.all())
    assert all(label.extra == f"From kit {kit.number}" for label in labels)
    assert all("PLANNED" in label.heading for label in labels)


def test_the_field_lookup_finds_the_sample_by_a_kit_bottle_code(client, lab, kits):
    kit = kits["a"]
    submission = start(lab, kit)
    metals, nitrate = list(submission.samples.order_by("position"))
    _register_browser(client, lab["a"]["user"])
    path = reverse("field:planned-samples")
    for sample in (metals, nitrate):
        for code in codes(sample):
            for typed in (code, code.lower()):
                found = client.get(path, {"bottle_code": typed})
                assert list(found.context["page_obj"]) == [sample], typed
    # A bottle code of the right shape that is not on this client's draft finds nothing.
    missing = client.get(path, {"bottle_code": f"{kit.number}-099"})
    assert missing.status_code == 200 and not list(missing.context["page_obj"])
    foreign = client.get(path, {"bottle_code": kits["b"].bottles.first().code})
    assert not list(foreign.context["page_obj"])
    for malformed in ("KIT-1-001", f"{kit.number}-01", f"{kit.number}-0011", "KIT-000001"):
        invalid = client.get(path, {"bottle_code": malformed})
        assert "bottle_code" in invalid.context["filter_form"].errors, malformed
        assert b"Enter the full code printed on the bottle label." in invalid.content
    # Existing planned codes still work.
    plain = submissions.save_sample(
        actor=lab["a"]["user"],
        submission_id=submission.pk,
        expected_revision=current(submission),
        tests=[lab["tests"]["lead"]],
        containers=[{"description": "250 mL HDPE", "preservation": "", "quantity": 1}],
        **sample_data(lab, client_sample_id="Plain", collected_at=None),
    )
    code = f"PLN-{submission.pk}-{plain.pk}-01"
    assert list(client.get(path, {"bottle_code": code}).context["page_obj"]) == [plain]


def test_the_submitted_version_declares_the_kit_codes_and_receipt_matches_them(client, lab, kits):
    kit = kits["a"]
    submission = start(lab, kit)
    for sample in submission.samples.all():
        submissions.save_sample(
            actor=lab["a"]["user"],
            submission_id=submission.pk,
            expected_revision=current(submission),
            sample_id=sample.pk,
            tests=list(sample.tests.all()),
            containers=[],
            **sample_data(lab, client_sample_id=sample.client_sample_id, matrix=sample.matrix),
        )
    submit(lab, submission)
    submissions.accept_submission(actor=lab["pm"], submission_id=submission.pk, snapshot_number=1)
    submission.refresh_from_db()
    snapshot = submission.snapshots.get().data
    declared = [
        (group["kit"], code)
        for sample in snapshot["samples"]
        for group in sample["containers"]
        for code in group["bottle_codes"]
    ]
    assert {kit_number for kit_number, _ in declared} == {kit.number}
    assert sorted(code for _, code in declared) == sorted(b.code for b in kit.bottles.all())
    for group in (g for s in snapshot["samples"] for g in s["containers"]):
        assert len(group["bottle_codes"]) == group["quantity"]

    # Receipt: the custodian enters a kit code against a container, as for any planned code.
    expected = submission.samples.order_by("position").first()
    custodian = lab["custodian"]
    context = submissions.receipt_declaration_context(
        actor=custodian, submission=submission, expected=expected
    )
    assert set(context["planned_bottle_codes"]) == set(codes(expected))
    allowed = set(context["planned_bottle_codes"])
    seen = set()
    code = sorted(allowed)[0]
    assert submissions.validate_planned_bottle_code(code.lower(), allowed, seen) == code
    other_sample_code = codes(submission.samples.order_by("position").last())[0]
    with pytest.raises(ValidationError):  # a code of another sample is not this container's
        submissions.validate_planned_bottle_code(other_sample_code, allowed, set())
    client.force_login(custodian)
    page = client.get(reverse("commercial:submission-receive", args=[submission.pk, expected.pk]))
    assert page.status_code == 200
    assert f'From kit <span class="vr-id">{kit.number}</span>'.encode() in page.content
    for planned in allowed:
        assert planned.encode() in page.content


def test_carrier_and_direct_handover_offer_the_kit_codes(lab, kits):
    from commercial import direct_handover, field_dispatch

    kit = kits["a"]
    submission = start(lab, kit)
    for sample in submission.samples.all():
        submissions.save_sample(
            actor=lab["a"]["user"],
            submission_id=submission.pk,
            expected_revision=current(submission),
            sample_id=sample.pk,
            tests=list(sample.tests.all()),
            containers=[],
            **sample_data(lab, client_sample_id=sample.client_sample_id, matrix=sample.matrix),
        )
    submit(lab, submission)
    submissions.accept_submission(actor=lab["pm"], submission_id=submission.pk, snapshot_number=1)
    submission.refresh_from_db()
    snapshot = submission.snapshots.get()
    every_code = sorted(b.code for b in kit.bottles.all())

    carrier = sorted(
        code
        for _, _, offered in field_dispatch.dispatch_groups(submission, snapshot)
        for code in offered
    )
    assert carrier == every_code
    direct = direct_handover.available_samples(submission, snapshot)
    assert (
        direct
        and sorted(code for sample in direct.values() for code in sample["bottle_codes"])
        == every_code
    )


# ------------------------------------------------------------------------- the pages


def test_the_start_page_and_its_form(client, lab, kits):
    path = reverse("client_commercial:submission-from-kit")
    client.force_login(lab["a"]["user"])
    page = client.get(path)
    assert page.status_code == 200 and b"Kit number or bottle code" in page.content
    token = page.context["form"].initial["token"]

    bad = client.post(path, {"reference": kits["b"].number, "token": token})
    assert bad.status_code == 200 and UNAVAILABLE.encode() in bad.content
    assert not Submission.objects.exists()
    typo = client.post(path, {"reference": "KIT-12", "token": token})
    assert UNAVAILABLE.encode() in typo.content

    ok = client.post(path, {"reference": kits["a"].number.lower(), "token": token})
    submission = Submission.objects.get()
    assert ok.status_code == 302
    assert ok.url == reverse("client_commercial:submission-detail", args=[submission.pk])
    # A double click with the same token lands on the same record.
    again = client.post(path, {"reference": kits["a"].number, "token": token})
    assert again.status_code == 302 and again.url == ok.url and Submission.objects.count() == 1
    # A different request for a started kit names its record.
    other = client.post(path, {"reference": kits["a"].number, "token": uuid.uuid4()})
    assert other.status_code == 200 and submission.number.encode() in other.content

    detail = client.get(ok.url)
    assert f'Started from kit <span class="vr-id">{kits["a"].number}'.encode() in detail.content


def test_the_start_page_is_for_client_accounts_only(client, lab, kits):
    path = reverse("client_commercial:submission-from-kit")
    assert client.get(path).status_code == 302  # sign in first
    for staff in (lab["custodian"], lab["pm"], lab["admin"], lab["analyst"]):
        client.force_login(staff)
        assert client.get(path).status_code == 403
        assert client.post(path, {"reference": kits["a"].number}).status_code == 403
    assert not Submission.objects.exists()


def test_the_start_links_are_on_the_submission_list_and_field_pages(client, lab, kits):
    start_url = reverse("client_commercial:submission-from-kit")
    client.force_login(lab["a"]["user"])
    assert start_url.encode() in client.get(reverse("client_commercial:submission-list")).content
    _register_browser(client, lab["a"]["user"])
    assert start_url.encode() in client.get(reverse("field:device")).content
    assert start_url.encode() in client.get(reverse("field:planned-samples")).content


def test_the_sample_page_shows_kit_containers_without_a_container_editor(client, lab, kits):
    submission = start(lab, kits["a"])
    sample = submission.samples.order_by("position").first()
    client.force_login(lab["a"]["user"])
    path = reverse("client_commercial:sample-edit", args=[submission.pk, sample.pk])
    page = client.get(path)
    body = page.content.decode()
    assert "come from kit" in body and kits["a"].number in body
    assert "containers-TOTAL_FORMS" not in body
    for code in codes(sample):
        assert code in body
    posted = {
        "expected_revision": submission.revision,
        "client_sample_id": "Outfall metals",
        "sample_type": "sample",
        "matrix": "water",
        "collection_type": "grab",
        "collector_name": "J. Sampler",
        "collection_location": "Outfall 001",
        "tests": [t.pk for t in sample.tests.all()],
    }
    saved = client.post(path, posted)
    assert saved.status_code == 302, (
        getattr(saved, "context", None) and saved.context["form"].errors
    )
    sample.refresh_from_db()
    assert sample.client_sample_id == "Outfall metals" and codes(sample)[0].startswith("KIT-")
    # A forged container list is ignored.
    forged = client.post(
        path,
        {
            **posted,
            "expected_revision": current(submission),
            "containers-TOTAL_FORMS": 1,
            "containers-INITIAL_FORMS": 0,
            "containers-0-description": "Forged",
            "containers-0-quantity": 9,
        },
    )
    assert forged.status_code == 302
    assert [c.description for c in sample.containers.all()] == ["Amber glass"]


def test_staff_see_the_started_record_on_the_kit_and_the_kit_on_the_submission(client, lab, kits):
    kit = kits["a"]
    submission = start(lab, kit)
    client.force_login(lab["custodian"])
    page = client.get(reverse("receipt:kit-detail", args=[kit.pk])).content.decode()
    assert "Custody record" in page and submission.number in page
    assert "Custody record started" in page  # the history entry
    assert reverse("commercial:submission-detail", args=[submission.pk]) not in page  # a draft
    for sample in submission.samples.all():
        submissions.save_sample(
            actor=lab["a"]["user"],
            submission_id=submission.pk,
            expected_revision=current(submission),
            sample_id=sample.pk,
            tests=list(sample.tests.all()),
            containers=[],
            **sample_data(lab, client_sample_id=sample.client_sample_id, matrix=sample.matrix),
        )
    submit(lab, submission)
    detail_url = reverse("commercial:submission-detail", args=[submission.pk])
    assert detail_url in client.get(reverse("receipt:kit-detail", args=[kit.pk])).content.decode()
    staff_page = client.get(detail_url).content.decode()
    assert "Started from kit" in staff_page
    assert reverse("receipt:kit-detail", args=[kit.pk]) in staff_page
    assert f"Started from kit {kit.number}" in staff_page  # in the history
    client.force_login(lab["a"]["user"])
    mine = client.get(reverse("client_commercial:submission-detail", args=[submission.pk]))
    assert f'Started from kit <span class="vr-id">{kit.number}'.encode() in mine.content
    # The kit pages stay closed to every client account.
    assert client.get(reverse("receipt:kit-detail", args=[kit.pk])).status_code == 403


def test_the_query_count_of_the_labels_does_not_grow_with_the_bottles(
    lab, kits, django_assert_max_num_queries
):
    submission = start(lab, kits["a"])
    with django_assert_max_num_queries(8):
        planned_labels(submission)
    big = pack(
        lab,
        "a",
        [{"bottle_type": kits["metals"], "quantity": 45, "tests": [lab["tests"]["lead"]]}],
        name="Large",
    )
    submission = start(lab, big)
    with django_assert_max_num_queries(8):
        planned_labels(submission)


# ------------------------------------------------------- the packed snapshot is authoritative


@pytest.mark.parametrize(
    ("test", "change"),
    [("copper", {"matrix": "soil"}), ("lead", {"unit": "mg/kg"})],
    ids=["matrix", "unit"],
)
def test_a_test_repurposed_after_packing_makes_the_kit_unusable(lab, kits, test, change):
    """K2-1: the kit says water; the same test row now means something else."""
    from catalog.models import TestDefinition

    kit = kits["a"]
    assert kit_custody.startable_kit(lab["a"]["user"], kit.number) == kit
    TestDefinition.objects.filter(pk=lab["tests"][test].pk).update(**change)
    assert refusal(lab, kit.number) == [UNAVAILABLE]
    assert kit_custody.startable_kit(lab["a"]["user"], kit.number) is None
    assert not Submission.objects.exists()


def test_a_renamed_analyte_or_changed_method_version_is_not_the_packed_test(lab, kits):
    from catalog.models import Analyte, TestDefinition

    original = lab["tests"]["lead"]
    other = Analyte.objects.create(name="Something else (synthetic)")
    TestDefinition.objects.filter(pk=original.pk).update(analyte=other)
    assert refusal(lab, kits["a"].number) == [UNAVAILABLE]
    TestDefinition.objects.filter(pk=original.pk).update(analyte=original.analyte)
    assert kit_custody.startable_kit(lab["a"]["user"], kits["a"].number)
    method = original.method
    method.version = "r2"
    method.save()
    assert refusal(lab, kits["a"].number) == [UNAVAILABLE]


def test_nothing_in_the_draft_comes_from_the_current_catalog_or_template(lab, kits):
    """The bottle type and the template change after packing; the draft has what was packed."""
    from receipt.kit_models import KitTemplate

    kit = kits["a"]
    BottleType.objects.filter(pk=kits["metals"].pk).update(
        container_type="Changed container", preservative="Changed", nominal_volume=Decimal("9")
    )
    KitTemplate.objects.filter(pk=kit.template_id).update(name="Renamed template", is_active=False)
    submission = start(lab, kit)
    metals = submission.samples.order_by("position").first()
    [container] = metals.containers.all()
    assert container.description == "Amber glass"  # the volume is a bottle fact, not text
    assert container.preservation == "Nitric acid to pH < 2"


# ------------------------------------------------------------- the whole packed container type


def test_a_long_packed_container_type_is_carried_whole_into_the_draft_and_the_declaration(
    lab, kits
):
    """K2-2: a 160-character container type is never cut with an ellipsis."""
    long_type = "X" * 152 + "POLYMERX"
    assert len(long_type) == 160
    long_bottle = bottle(lab, "LONG-TYPE", [lab["tests"]["lead"]], volume="500.125", unit="mL")
    BottleType.objects.filter(pk=long_bottle.pk).update(container_type=long_type)
    long_bottle.refresh_from_db()
    kit = pack(
        lab,
        "a",
        [{"bottle_type": long_bottle, "quantity": 1, "tests": [lab["tests"]["lead"]]}],
        name="Long type",
    )
    submission = start(lab, kit)
    [sample] = submission.samples.all()
    [container] = sample.containers.all()
    assert container.description == long_type and "…" not in container.description
    declared = submissions.declaration_data(submission)["samples"][0]["containers"][0]
    assert declared["description"] == long_type
    assert declared["bottle"] == {
        "code": "LONG-TYPE",
        "name": "Synthetic LONG-TYPE",
        "container_type": long_type,
        "preservative": "None",
        "nominal_volume": "500.125",
        "volume_unit": "mL",
    }
    assert declared["kit"] == kit.number


def test_the_declared_bottle_facts_are_the_packed_ones_and_reach_the_frozen_version(lab, kits):
    submission = start(lab, kits["a"])
    for sample in submission.samples.all():
        submissions.save_sample(
            actor=lab["a"]["user"],
            submission_id=submission.pk,
            expected_revision=current(submission),
            sample_id=sample.pk,
            tests=list(sample.tests.all()),
            containers=[],
            **sample_data(lab, client_sample_id=sample.client_sample_id, matrix=sample.matrix),
        )
    submit(lab, submission)
    frozen = submission.snapshots.get().data["samples"][0]["containers"][0]
    assert frozen["bottle"]["nominal_volume"] == "500.125"
    assert frozen["bottle"]["code"] == "HDPE-500"
    assert frozen["bottle"]["container_type"] == "Amber glass"


# --------------------------------------------------- ownership in the first lookup (K2-4, K2-5)


def _shapes(queries):
    import re

    return [re.sub(r"\d+", "N", re.sub(r"'[^']*'", "'S'", q["sql"])) for q in queries]


@pytest.mark.parametrize("kind", ["kit", "bottle"])
def test_an_unknown_and_a_foreign_reference_do_the_same_work(lab, kits, kind):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    foreign = kits["b"].number if kind == "kit" else kits["b"].bottles.first().code
    unknown = "KIT-999999" if kind == "kit" else "KIT-999999-001"
    shapes = {}
    for name, reference in (("foreign", foreign), ("unknown", unknown)):
        with CaptureQueriesContext(connection) as queries:
            assert kit_custody.startable_kit(lab["a"]["user"], reference) is None
        shapes[name] = _shapes(queries.captured_queries)
    assert shapes["foreign"] == shapes["unknown"]
    # Nothing of the other client's kit (its lines, bottles or tests) was read.
    joined = " ".join(shapes["foreign"])
    assert "receipt_kitline" not in joined and "receipt_kitbottle" not in joined
    assert "catalog_testdefinition" not in joined


def test_a_posted_foreign_and_unknown_reference_do_the_same_work(client, lab, kits):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    path = reverse("client_commercial:submission-from-kit")
    client.force_login(lab["a"]["user"])
    counts = []
    client.post(path, {"reference": "KIT-999998", "token": uuid.uuid4()})  # warm the session
    for reference in (kits["b"].bottles.first().code, "KIT-999999-001"):
        with CaptureQueriesContext(connection) as queries:
            response = client.post(path, {"reference": reference, "token": uuid.uuid4()})
        assert response.status_code == 200 and UNAVAILABLE.encode() in response.content
        counts.append(len(queries))
    assert counts[0] == counts[1]


def test_the_reference_input_has_no_maxlength_and_a_long_text_is_a_validation_error(
    client, lab, kits
):
    path = reverse("client_commercial:submission-from-kit")
    client.force_login(lab["a"]["user"])
    page = client.get(path).content.decode()
    control = page.split('name="reference"', 1)[0].rsplit("<input", 1)[1]
    control += page.split('name="reference"', 1)[1].split(">", 1)[0]
    assert "maxlength" not in control.lower()
    code = kits["a"].bottles.first().code
    full = code + " " * (40 - len(code)) + "X"  # 41 characters: a real code, then more
    assert len(full) == 41
    response = client.post(path, {"reference": full, "token": uuid.uuid4()})
    assert response.status_code == 200
    assert b"Enter at most 40 characters" in response.content
    assert not Submission.objects.exists()
    assert kit_custody.startable_kit(lab["a"]["user"], code)  # the real code is fine


# --------------------------------------------- durable identity of the packed test (K2-1, round 2)


def _legacy_pack(monkeypatch, lab, kits, name):
    """A kit as packed before the analyte and method identifiers were recorded."""
    from receipt import kits as packing

    real = packing._packed_tests

    def without_identifiers(line):
        return [
            {k: v for k, v in test.items() if k not in ("analyte_id", "method_id")}
            for test in real(line)
        ]

    with monkeypatch.context() as patch:
        patch.setattr(packing, "_packed_tests", without_identifiers)
        return pack(lab, "a", kits["lines"], name=name)


def _repoint_to_a_same_named_analyte(lab, kits):
    """The reviewer's sequence, every step through the existing services: move the template and
    bottle type to another test so the definition is unlocked, rename the original analyte, create
    a different analyte with the former name, and point the same test definition at it."""
    from catalog.models import Analyte, TestDefinition
    from catalog.services import save_analyte, save_bottle_type, save_test_definition
    from receipt.kit_models import KitTemplate
    from receipt.kits import save_kit_template

    lead = lab["tests"]["lead"]
    zinc_like = lab["tests"]["copper"]
    for kit_template in KitTemplate.objects.all():
        save_kit_template(
            actor=lab["pm"],
            template=kit_template,
            name=kit_template.name,
            lines=[{"bottle_type": kits["metals"], "quantity": 2, "tests": [zinc_like]}],
            reason="Move off the test",
            expected_revision=kit_template.revision,
        )
    for name in ("metals", "both", "soil"):  # every bottle type that serves a lead test
        save_bottle_type(
            actor=lab["admin"], instance=kits[name], reason="Move off the test", tests=[zinc_like]
        )
    original = Analyte.objects.get(pk=lead.analyte_id)
    old_name = original.name
    original.name = "Original analyte, renamed"
    save_analyte(actor=lab["admin"], instance=original, reason="Rename")
    replacement, _ = save_analyte(
        actor=lab["admin"],
        instance=Analyte(name=old_name, cas_number="7439-92-1"),
        reason="A different substance with the old name",
    )
    definition = TestDefinition.objects.get(pk=lead.pk)
    definition.analyte = replacement
    save_test_definition(actor=lab["admin"], instance=definition, reason="Repoint")
    return replacement


def test_a_newly_packed_kit_records_the_durable_identifiers_of_each_test(lab, kits):
    from receipt.kit_models import KitLine

    for line in KitLine.objects.filter(kit=kits["a"]):
        for packed in line.tests:
            test = next(t for t in lab["tests"].values() if t.pk == packed["id"])
            assert packed["analyte_id"] == test.analyte_id
            assert packed["method_id"] == test.method_id


def test_the_reviewed_repointing_sequence_makes_a_new_kit_unusable(lab, kits):
    assert kit_custody.startable_kit(lab["a"]["user"], kits["a"].number)
    replacement = _repoint_to_a_same_named_analyte(lab, kits)
    from catalog.models import TestDefinition

    definition = TestDefinition.objects.get(pk=lab["tests"]["lead"].pk)
    assert definition.analyte_id == replacement.pk
    assert definition.analyte.name == "Lead"  # the packed analyte name, on a different analyte
    assert refusal(lab, kits["a"].number) == [UNAVAILABLE]
    assert not Submission.objects.exists()


def test_a_kit_packed_before_the_identifiers_is_checked_against_the_audit_trail(
    lab, kits, monkeypatch
):
    legacy = _legacy_pack(monkeypatch, lab, kits, "Legacy")
    # Nothing was changed since it was packed: the original meaning is established.
    assert kit_custody.startable_kit(lab["a"]["user"], legacy.number) == legacy
    assert start(lab, legacy).kit_link.kit == legacy


def test_a_legacy_kit_whose_test_changed_after_packing_cannot_be_established(
    lab, kits, monkeypatch
):
    from catalog.models import TestDefinition
    from catalog.services import save_test_definition

    legacy = _legacy_pack(monkeypatch, lab, kits, "Legacy edited")
    definition = TestDefinition.objects.get(pk=lab["tests"]["lead"].pk)
    definition.reporting_limit = Decimal("2.5")
    save_test_definition(actor=lab["admin"], instance=definition, reason="Any later edit")
    assert refusal(lab, legacy.number) == [UNAVAILABLE]


def test_a_legacy_kit_is_refused_after_the_reviewed_sequence(lab, kits, monkeypatch):
    legacy = _legacy_pack(monkeypatch, lab, kits, "Legacy sequence")
    _repoint_to_a_same_named_analyte(lab, kits)
    assert refusal(lab, legacy.number) == [UNAVAILABLE]


def test_a_catalog_edit_before_a_legacy_kit_was_packed_does_not_matter(lab, kits, monkeypatch):
    from catalog.models import TestDefinition
    from catalog.services import save_test_definition

    definition = TestDefinition.objects.get(pk=lab["tests"]["lead"].pk)
    definition.reporting_limit = Decimal("2.5")
    save_test_definition(actor=lab["admin"], instance=definition, reason="Before packing")
    legacy = _legacy_pack(monkeypatch, lab, kits, "Legacy after edit")
    assert kit_custody.startable_kit(lab["a"]["user"], legacy.number) == legacy


# ----------------------------------------------- the packed volume on every display (K2-R1)

LONG_TYPE = ("Polymer container for sample storage " * 5)[:152] + "POLYMERX"


def _long_type_kit(lab):
    long_bottle = bottle(lab, "LONG-TYPE", [lab["tests"]["lead"]], volume="500.125", unit="mL")
    BottleType.objects.filter(pk=long_bottle.pk).update(container_type=LONG_TYPE)
    long_bottle.refresh_from_db()
    return pack(
        lab,
        "a",
        [{"bottle_type": long_bottle, "quantity": 1, "tests": [lab["tests"]["lead"]]}],
        name="Long type",
    )


def _squash(text):
    return "".join(text.split())


def test_the_collection_plan_shows_the_packed_volume_and_the_full_type(lab, kits):
    from commercial import field_device_views

    assert len(LONG_TYPE) == 160
    submission = start(lab, _long_type_kit(lab))
    [sample] = submission.samples.all()
    _, _, plan = field_device_views._read_collection_plan(
        lab["a"]["user"], submission.pk, sample.pk
    )
    [container] = plan["containers"]
    assert container["description"] == f"500.125 mL {LONG_TYPE}"
    assert [c.description for c in sample.containers.all()] == [LONG_TYPE]


def _collected_and_submitted(lab, submission):
    for sample in submission.samples.all():
        submissions.save_sample(
            actor=lab["a"]["user"],
            submission_id=submission.pk,
            expected_revision=current(submission),
            sample_id=sample.pk,
            tests=list(sample.tests.all()),
            containers=[],
            **sample_data(lab, client_sample_id=sample.client_sample_id, matrix=sample.matrix),
        )
    submit(lab, submission)


def test_the_worksheet_and_the_custody_sheet_show_the_volume_and_the_full_type(lab, kits):
    from commercial import custody_pdf
    from commercial.tests.test_custody_pdf import page_text

    submission = start(lab, _long_type_kit(lab))
    worksheet = custody_pdf._render_document(
        submissions.declaration_data(submission), revision=submission.revision
    )
    text = _squash(" ".join(map(page_text, worksheet.pages)))
    assert "500.125mL" + LONG_TYPE.replace(" ", "") in text

    _collected_and_submitted(lab, submission)
    sheet = custody_pdf.render_document(submission.snapshots.get())
    text = _squash(" ".join(map(page_text, sheet.pages)))
    assert "500.125mL" + LONG_TYPE.replace(" ", "") in text


def test_the_label_keeps_the_volume_and_shortens_only_the_type(lab, kits):
    import shutil
    import subprocess

    from receipt.labels import render_label_pdf

    pdftotext = shutil.which("pdftotext")
    if not pdftotext:
        pytest.skip("pdftotext is not installed")
    submission = start(lab, _long_type_kit(lab))
    labels = planned_labels(submission)
    [label] = labels
    assert label.volume == "500.125 mL"  # the packed volume and unit, whole, on its own line
    assert "…" in label.detail and "POLYMERX" not in label.detail  # only the type is cut
    assert "500.125" not in label.detail
    pdf = render_label_pdf(labels)
    text = subprocess.run(
        [pdftotext, "-layout", "-", "-"], input=pdf, capture_output=True, check=True
    ).stdout.decode()
    assert "500.125 mL" in text


def _label_text(labels):
    import shutil
    import subprocess

    from receipt.labels import render_label_pdf

    pdftotext = shutil.which("pdftotext")
    if not pdftotext:
        pytest.skip("pdftotext is not installed")
    pdf = render_label_pdf(labels)  # raises if any label would need a second page
    return subprocess.run(
        [pdftotext, "-layout", "-", "-"], input=pdf, capture_output=True, check=True
    ).stdout.decode()


def test_a_label_prints_the_longest_allowed_volume_and_unit_without_clipping(lab, kits):
    """K2-R1, round 3: 21 digits of volume and a 40-character unbroken unit fit the label width."""
    unit = "W" * 40
    wide = bottle(lab, "WIDE-UNIT", [lab["tests"]["lead"]], volume="123456789012.12345678")
    BottleType.objects.filter(pk=wide.pk).update(volume_unit=unit)
    wide.refresh_from_db()
    kit = pack(
        lab,
        "a",
        [{"bottle_type": wide, "quantity": 1, "tests": [lab["tests"]["lead"]]}],
        name="Wide unit",
    )
    submission = start(lab, kit)
    labels = planned_labels(submission)
    assert labels[0].volume == f"123456789012.12345678 {unit}"
    text = _squash(_label_text(labels))
    assert "123456789012.12345678" in text
    assert unit in text  # all 40 characters reach the page; none is clipped at the edge
    # The packed kit's own labels carry the same volume line.
    from receipt.kit_labels import kit_labels

    assert kit_labels(kit)[0].volume == f"123456789012.12345678 {unit}"
    assert unit in _squash(_label_text(kit_labels(kit)))


def test_the_widest_label_content_still_fits_one_page(lab, kits):
    unit = "W" * 40
    wide = bottle(lab, "WIDE-2", [lab["tests"]["lead"]], volume="123456789012.12345678")
    BottleType.objects.filter(pk=wide.pk).update(
        volume_unit=unit, container_type="C" * 160, preservative="P" * 200
    )
    wide.refresh_from_db()
    kit = pack(
        lab,
        "a",
        [{"bottle_type": wide, "quantity": 1, "tests": [lab["tests"]["lead"]]}],
        name="Widest",
    )
    submission = start(lab, kit)
    submission.samples.update(client_sample_id="S" * 60)
    text = _squash(_label_text(planned_labels(submission, draft_revision=9)))
    assert unit in text


def test_a_draft_description_that_already_starts_with_the_volume_shows_it_once(lab, kits):
    """K2-R1, round 3: with packed facts the text is built from them, not the stored description."""
    from commercial import field_device_views
    from commercial.labels import container_display

    submission = start(lab, kits["a"])
    sample = submission.samples.order_by("position").first()
    # A draft as an earlier state of this work saved it: the volume inside the description.
    sample.containers.update(description="500.125 mL Amber glass")
    declared = submissions.declaration_data(submission)["samples"][0]["containers"][0]
    assert declared["description"] == "500.125 mL Amber glass"  # frozen/stored text is untouched
    assert (
        container_display(declared["description"], declared["bottle"]) == "500.125 mL Amber glass"
    )
    _, _, plan = field_device_views._read_collection_plan(
        lab["a"]["user"], submission.pk, sample.pk
    )
    assert plan["containers"][0]["description"] == "500.125 mL Amber glass"
    [label, *_] = planned_labels(submission)
    assert label.volume == "500.125 mL" and "500.125" not in label.detail
    assert label.detail.count("Amber glass") == 1
    # The draft sample dialog and a container that did not come from a kit.
    assert container_display("250 mL HDPE", None) == "250 mL HDPE"


def test_the_sample_dialog_builds_the_container_from_the_packed_facts(client, lab, kits):
    submission = start(lab, kits["a"])
    sample = submission.samples.order_by("position").first()
    sample.containers.update(description="500.125 mL Amber glass")
    client.force_login(lab["a"]["user"])
    page = client.get(
        reverse("client_commercial:sample-edit", args=[submission.pk, sample.pk])
    ).content.decode()
    assert "500.125 mL Amber glass" in page
    assert "500.125 mL 500.125 mL" not in page


def test_the_normal_kit_container_still_reads_volume_then_type_everywhere(lab, kits):
    submission = start(lab, kits["a"])
    [label, *_] = planned_labels(submission)
    assert label.volume == "500.125 mL" and "Amber glass" in label.detail
    declared = submissions.declaration_data(submission)["samples"][0]["containers"][0]
    from commercial.labels import container_display

    assert (
        container_display(declared["description"], declared["bottle"]) == "500.125 mL Amber glass"
    )
