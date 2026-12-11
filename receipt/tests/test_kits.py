"""Kit templates and packed kits: roles, exact values, refusals, snapshots, codes, labels."""

import re
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from contextlib import contextmanager
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, connection, connections, transaction
from django.urls import reverse

from accounts.models import User
from catalog.models import Analyte, BottleType, BottleTypeTest, Method, TestDefinition
from catalog.services import save_bottle_type
from commercial.submissions import validate_planned_bottle_code
from core.models import AuditEvent
from receipt.kit_labels import kit_labels
from receipt.kit_models import Kit, KitBottle, KitLine, KitTemplate
from receipt.kits import pack_kit, save_kit_template
from receipt.labels import barcode_svg, render_label_pdf
from receipt.models import Client, Project

pytestmark = pytest.mark.django_db


def make_user(name, *roles, client=None):
    user = User.objects.create(username=name, email=f"{name}@example.invalid", client=client)
    user.set_unusable_password()
    user.save()
    for role in roles:
        user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


@pytest.fixture
def world(db):
    owner = Client.objects.create(name="Synthetic Client")
    project = Project.objects.create(client=owner, name="Synthetic Project", number="SP-1")
    method = Method.objects.create(code="SYN-ICP", version="r1", title="Synthetic ICP")
    tests = {
        name: TestDefinition.objects.create(
            method=method,
            analyte=Analyte.objects.create(name=f"{name} (synthetic)"),
            matrix="water",
            unit="mg/L",
        )
        for name in ("Lead", "Copper", "Zinc")
    }
    admin = make_user("kit_admin", "admin")
    metals = BottleType.objects.create(
        code="HDPE-500-HNO3",
        name="500 mL HDPE, nitric acid",
        container_type="Plastic (HDPE)",
        preservative="Nitric acid (HNO3) to pH < 2",
        nominal_volume=Decimal("500.12500000"),
        volume_unit="mL",
    )
    plain = BottleType.objects.create(
        code="HDPE-1L",
        name="1 L HDPE, no preservative",
        container_type="Plastic (HDPE)",
        preservative="None",
        nominal_volume=Decimal("1"),
        volume_unit="L",
    )
    save_bottle_type(
        actor=admin,
        instance=metals,
        reason="Serves the metals",
        tests=[tests["Lead"], tests["Copper"]],
    )
    save_bottle_type(actor=admin, instance=plain, reason="Serves zinc", tests=[tests["Zinc"]])
    return {
        "client": owner,
        "project": project,
        "tests": tests,
        "metals": metals,
        "plain": plain,
        "admin": admin,
        "pm": make_user("kit_pm", "project_manager"),
        "custodian": make_user("kit_custodian", "custodian"),
        "analyst": make_user("kit_analyst", "analyst"),
        "reviewer": make_user("kit_reviewer", "reviewer"),
        "portal": make_user("kit_portal", client=owner),
    }


def lines(world, *, metals=2, plain=1):
    t = world["tests"]
    return [
        {"bottle_type": world["metals"], "quantity": metals, "tests": [t["Lead"], t["Copper"]]},
        {"bottle_type": world["plain"], "quantity": plain, "tests": [t["Zinc"]]},
    ]


@pytest.fixture
def template(world):
    return save_kit_template(
        actor=world["pm"],
        project=world["project"],
        name="Quarterly metals",
        notes="Pack on ice.",
        lines=lines(world),
    )[0]


# ----------------------------------------------------------------------------- roles


def test_every_staff_role_reads_and_the_client_portal_does_not(client, world, template):
    pm = world["pm"]
    kit = pack_kit(actor=pm, template=template)
    urls = [
        reverse("receipt:kit-list"),
        reverse("receipt:kit-detail", args=[kit.pk]),
        reverse("receipt:kit-labels", args=[kit.pk]),
        reverse("receipt:kit-template-list"),
        reverse("receipt:kit-template-detail", args=[template.pk]),
    ]
    for name in ("pm", "custodian", "analyst", "reviewer", "admin"):
        client.force_login(world[name])
        for url in urls:
            assert client.get(url).status_code == 200, (name, url)
    client.force_login(world["portal"])
    for url in [
        *urls,
        reverse("receipt:kit-create"),
        reverse("receipt:kit-template-create"),
        reverse("receipt:kit-template-edit", args=[template.pk]),
    ]:
        assert client.get(url).status_code == 403, url
    client.logout()
    assert client.get(urls[0]).status_code == 302  # sign-in


def test_only_the_roles_that_prepare_client_work_define_templates(client, world, template):
    pages = [
        reverse("receipt:kit-template-create"),
        reverse("receipt:kit-template-edit", args=[template.pk]),
    ]
    for name, allowed in (
        ("pm", True),
        ("admin", True),
        ("custodian", False),
        ("analyst", False),
        ("reviewer", False),
    ):
        client.force_login(world[name])
        for url in pages:
            assert (client.get(url).status_code == 200) is allowed, (name, url)
        if not allowed:
            assert client.post(pages[1], {"name": "Hijack"}).status_code == 403
    for name in ("custodian", "analyst", "reviewer"):
        with pytest.raises(PermissionDenied):
            save_kit_template(
                actor=world[name], project=world["project"], name="X", lines=lines(world)
            )
    assert KitTemplate.objects.count() == 1


def test_only_receipt_roles_pack_and_the_page_hides_the_action_from_others(client, world, template):
    for name, allowed in (
        ("pm", True),
        ("admin", True),
        ("custodian", True),
        ("analyst", False),
        ("reviewer", False),
    ):
        client.force_login(world[name])
        url = reverse("receipt:kit-create")
        assert (client.get(url).status_code == 200) is allowed, name
        response = client.post(url, {"template": template.pk})
        assert (response.status_code == 302) is allowed, name
        page = client.get(reverse("receipt:kit-template-detail", args=[template.pk])).content
        assert (b'href="/kits/new/?template=' in page) is allowed, name
    for name in ("analyst", "reviewer", "portal"):
        with pytest.raises(PermissionDenied):
            pack_kit(actor=world[name], template=template)
    assert Kit.objects.count() == 3  # pm, admin, custodian only


# --------------------------------------------------------------------- templates


def test_template_is_saved_with_its_audit_and_edited_with_a_reason(client, world):
    pm, t = world["pm"], world["tests"]
    client.force_login(pm)
    prefix = "form"
    data = {
        "project": world["project"].pk,
        "name": "  Quarterly   metals ",
        "notes": "Ice",
        f"{prefix}-TOTAL_FORMS": 2,
        f"{prefix}-INITIAL_FORMS": 0,
        f"{prefix}-MIN_NUM_FORMS": 1,
        f"{prefix}-MAX_NUM_FORMS": 40,
        f"{prefix}-0-bottle_type": world["metals"].pk,
        f"{prefix}-0-quantity": 2,
        f"{prefix}-0-tests": [t["Lead"].pk, t["Copper"].pk],
        f"{prefix}-1-bottle_type": world["plain"].pk,
        f"{prefix}-1-quantity": 1,
        f"{prefix}-1-tests": [t["Zinc"].pk],
    }
    response = client.post(reverse("receipt:kit-template-create"), data)
    template = KitTemplate.objects.get()
    assert response.url == reverse("receipt:kit-template-detail", args=[template.pk])
    assert template.name == "Quarterly metals" and template.revision == 1
    assert [(line.bottle_type.code, line.quantity) for line in template.lines.all()] == [
        ("HDPE-500-HNO3", 2),
        ("HDPE-1L", 1),
    ]
    created = AuditEvent.objects.get(action="receipt.kittemplate.created")
    assert created.actor == pm and created.after["lines"][0]["quantity"] == 2

    edit = reverse("receipt:kit-template-edit", args=[template.pk])
    form = client.get(edit).context["form"]
    assert form["expected_revision"].value() == 1
    change = data | {"expected_revision": 1, "is_active": "on", f"{prefix}-0-quantity": 3}
    change.pop("project")
    change |= {
        f"{prefix}-INITIAL_FORMS": 2,
    }
    missing_reason = client.post(edit, change)
    assert missing_reason.status_code == 200 and "reason" in missing_reason.context["form"].errors
    assert client.post(edit, change | {"reason": "Client wants three"}).status_code == 302
    template.refresh_from_db()
    assert template.revision == 2 and template.lines.get(position=1).quantity == 3
    event = AuditEvent.objects.get(action="receipt.kittemplate.updated")
    assert event.reason == "Client wants three"
    assert event.before["lines"][0]["quantity"] == 2 and event.after["lines"][0]["quantity"] == 3
    # Saving the same values again records nothing.
    again = client.post(edit, change | {"expected_revision": 2, "reason": "Same"})
    assert (
        again.status_code == 302
        and AuditEvent.objects.filter(action__startswith="receipt.kittemplate").count() == 2
    )


def test_stale_template_edit_is_refused_and_keeps_input(client, world, template):
    pm = world["pm"]
    save_kit_template(
        actor=pm,
        template=template,
        name="Renamed",
        lines=lines(world),
        reason="Rename",
        expected_revision=1,
    )
    with pytest.raises(ValidationError, match="changed after you opened"):
        save_kit_template(
            actor=pm,
            template=template,
            name="Late",
            lines=lines(world),
            reason="Late",
            expected_revision=1,
        )
    client.force_login(pm)
    prefix = "form"
    response = client.post(
        reverse("receipt:kit-template-edit", args=[template.pk]),
        {
            "name": "Late",
            "notes": "",
            "reason": "Late",
            "expected_revision": 1,
            f"{prefix}-TOTAL_FORMS": 1,
            f"{prefix}-INITIAL_FORMS": 1,
            f"{prefix}-MIN_NUM_FORMS": 1,
            f"{prefix}-MAX_NUM_FORMS": 40,
            f"{prefix}-0-bottle_type": world["plain"].pk,
            f"{prefix}-0-quantity": 1,
            f"{prefix}-0-tests": [world["tests"]["Zinc"].pk],
        },
    )
    assert response.status_code == 200 and b"changed after you opened" in response.content
    assert response.context["form"]["name"].value() == "Late"
    template.refresh_from_db()
    assert template.name == "Renamed"


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda w, ls: [], "at least one bottle"),
        (lambda w, ls: ls + [ls[0]], "once"),
        (lambda w, ls: [ls[0] | {"quantity": 0}], "between 1 and 50"),
        (lambda w, ls: [ls[0] | {"quantity": 51}], "between 1 and 50"),
        (lambda w, ls: [ls[0] | {"quantity": 50}, ls[1] | {"quantity": 50}] * 1 + [], None),
        (lambda w, ls: [ls[0] | {"tests": []}], "choose the tests"),
        (lambda w, ls: [ls[0] | {"tests": [w["tests"]["Zinc"]]}], "not recorded as serving"),
    ],
)
def test_template_lines_are_checked_against_the_catalog(world, mutate, message):
    attempt = mutate(world, lines(world))
    if message is None:
        save_kit_template(actor=world["pm"], project=world["project"], name="Big", lines=attempt)
        return
    with pytest.raises(ValidationError, match=message):
        save_kit_template(actor=world["pm"], project=world["project"], name="Bad", lines=attempt)
    assert not KitTemplate.objects.exists()


def test_template_total_is_limited_to_one_print_job(world):
    lead = world["tests"]["Lead"]
    attempt = [
        {"bottle_type": world["metals"], "quantity": 50, "tests": [lead]},
        {"bottle_type": world["plain"], "quantity": 50, "tests": [world["tests"]["Zinc"]]},
    ]
    spare = []
    for number in range(3):
        bottle = BottleType.objects.create(
            code=f"X-{number}",
            name="x",
            container_type="c",
            preservative="None",
            nominal_volume=1,
            volume_unit="L",
        )
        BottleTypeTest.objects.create(bottle_type=bottle, test=lead)
        spare.append({"bottle_type": bottle, "quantity": 50, "tests": [lead]})
    exact = attempt + spare[:2]
    assert sum(line["quantity"] for line in exact) == 200
    save_kit_template(actor=world["pm"], project=world["project"], name="Max", lines=exact)
    over = exact + [spare[2] | {"quantity": 1}]
    with pytest.raises(ValidationError, match="at most 200"):
        save_kit_template(actor=world["pm"], project=world["project"], name="Over", lines=over)


def test_new_templates_refuse_retired_bottles_inactive_tests_and_inactive_projects(world):
    BottleType.objects.filter(pk=world["plain"].pk).update(is_active=False)
    with pytest.raises(ValidationError, match="HDPE-1L is retired"):
        save_kit_template(actor=world["pm"], project=world["project"], name="A", lines=lines(world))
    BottleType.objects.filter(pk=world["plain"].pk).update(is_active=True)
    TestDefinition.objects.filter(pk=world["tests"]["Lead"].pk).update(is_active=False)
    with pytest.raises(ValidationError, match="Lead .* is inactive"):
        save_kit_template(actor=world["pm"], project=world["project"], name="B", lines=lines(world))
    TestDefinition.objects.filter(pk=world["tests"]["Lead"].pk).update(is_active=True)
    Project.objects.filter(pk=world["project"].pk).update(is_active=False)
    with pytest.raises(ValidationError, match="active project"):
        save_kit_template(actor=world["pm"], project=world["project"], name="C", lines=lines(world))
    assert not KitTemplate.objects.exists()


def test_template_names_are_unique_per_project_ignoring_case(world, template):
    other = Project.objects.create(client=world["client"], name="Other")
    save_kit_template(actor=world["pm"], project=other, name="quarterly METALS", lines=lines(world))
    with pytest.raises(ValidationError, match="already has a kit template"):
        save_kit_template(
            actor=world["pm"],
            project=world["project"],
            name="QUARTERLY metals",
            lines=lines(world),
        )


def test_retire_and_reactivate_a_template(world, template):
    pm = world["pm"]
    save_kit_template(
        actor=pm,
        template=template,
        name=template.name,
        is_active=False,
        lines=lines(world),
        reason="Contract ended",
        expected_revision=1,
    )
    assert AuditEvent.objects.filter(action="receipt.kittemplate.retired").count() == 1
    with pytest.raises(ValidationError, match="inactive"):
        pack_kit(actor=pm, template=template)
    template.refresh_from_db()
    save_kit_template(
        actor=pm,
        template=template,
        name=template.name,
        is_active=True,
        lines=lines(world),
        reason="Renewed",
    )
    assert AuditEvent.objects.filter(action="receipt.kittemplate.reactivated").count() == 1
    assert pack_kit(actor=pm, template=template)


# ------------------------------------------------------------------------- packing


def test_packing_snapshots_lines_exactly_and_audits_in_one_transaction(world, template):
    kit = pack_kit(actor=world["custodian"], template=template, order_reference="  SO  1042 ")
    assert kit.number == f"KIT-{kit.pk:06d}" and kit.order_reference == "SO 1042"
    assert (kit.template_name, kit.template_revision) == ("Quarterly metals", 1)
    first, second = kit.lines.all()
    assert first.nominal_volume == Decimal("500.125") and first.volume_unit == "mL"
    assert first.preservative == "Nitric acid (HNO3) to pH < 2" and first.quantity == 2
    assert [test["analyte"] for test in first.tests] == ["Copper (synthetic)", "Lead (synthetic)"]
    assert second.nominal_volume == Decimal("1") and second.bottle_code == "HDPE-1L"
    assert kit.bottles.count() == 3
    event = AuditEvent.objects.get(action="receipt.kit.packed")
    assert event.actor == world["custodian"] and event.object_id == str(kit.pk)
    assert event.after["bottle_codes"] == [b.code for b in kit.bottles.all()]
    assert event.after["lines"][0]["nominal_volume"] == "500.12500000"


def test_audit_failure_rolls_the_whole_kit_back(world, template, monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("Audit unavailable")

    monkeypatch.setattr("receipt.kits.record_event", boom)
    with pytest.raises(RuntimeError):
        pack_kit(actor=world["pm"], template=template)
    assert not Kit.objects.exists() and not KitLine.objects.exists()
    assert not KitBottle.objects.exists()


def test_snapshot_stays_fixed_when_template_and_catalog_change(world, template):
    pm, admin = world["pm"], world["admin"]
    kit = pack_kit(actor=pm, template=template)
    before = [
        (
            line.bottle_code,
            line.preservative,
            line.nominal_volume,
            line.quantity,
            line.tests,
        )
        for line in kit.lines.all()
    ]
    codes = [b.code for b in kit.bottles.all()]
    save_kit_template(
        actor=pm,
        template=template,
        name="Renamed later",
        lines=lines(world, metals=5, plain=4),
        reason="Bigger",
    )
    metals = BottleType.objects.get(pk=world["metals"].pk)
    metals.preservative = "Sulfuric acid"
    metals.nominal_volume = Decimal("250")
    metals.name = "Changed"
    save_bottle_type(actor=admin, instance=metals, reason="Respecified", tests=[])
    metals.is_active = False
    save_bottle_type(actor=admin, instance=metals, reason="Retired", tests=[])
    TestDefinition.objects.filter(pk=world["tests"]["Lead"].pk).update(is_active=False)
    kit = Kit.objects.get(pk=kit.pk)
    after = [
        (line.bottle_code, line.preservative, line.nominal_volume, line.quantity, line.tests)
        for line in kit.lines.all()
    ]
    assert after == before
    assert kit.template_name == "Quarterly metals" and kit.template_revision == 1
    assert [b.code for b in kit.bottles.all()] == codes


@pytest.mark.parametrize(
    ("break_it", "named"),
    [
        (lambda w, t: KitTemplate.objects.filter(pk=t.pk).update(is_active=False), "inactive"),
        (
            lambda w, t: Project.objects.filter(pk=w["project"].pk).update(is_active=False),
            "Project “Synthetic Project” is inactive",
        ),
        (
            lambda w, t: Client.objects.filter(pk=w["client"].pk).update(is_active=False),
            "Client “Synthetic Client” is inactive",
        ),
        (
            lambda w, t: BottleType.objects.filter(pk=w["plain"].pk).update(is_active=False),
            "Bottle type HDPE-1L is retired",
        ),
        (
            lambda w, t: TestDefinition.objects.filter(pk=w["tests"]["Copper"].pk).update(
                is_active=False
            ),
            "HDPE-500-HNO3: test Copper (synthetic)",
        ),
        (lambda w, t: t.lines.all().delete(), "has no bottles"),
    ],
)
def test_every_packing_refusal_says_which_and_creates_nothing(world, template, break_it, named):
    break_it(world, template)
    with pytest.raises(ValidationError) as caught:
        pack_kit(actor=world["pm"], template=template)
    assert named in " ".join(caught.value.messages)
    assert (
        not Kit.objects.exists()
        and not AuditEvent.objects.filter(action="receipt.kit.packed").exists()
    )


def test_packing_a_stale_preview_and_long_references_are_refused(world, template):
    save_kit_template(
        actor=world["pm"],
        template=template,
        name="Edited",
        lines=lines(world),
        reason="Edit",
    )
    with pytest.raises(ValidationError, match="changed after you opened"):
        pack_kit(actor=world["pm"], template=template, expected_revision=1)
    with pytest.raises(ValidationError, match="at most 120"):
        pack_kit(actor=world["pm"], template=template, order_reference="9" * 121)
    assert pack_kit(actor=world["pm"], template=template, expected_revision=2)


def test_pack_page_previews_the_template_and_refuses_in_the_form(client, world, template):
    client.force_login(world["custodian"])
    url = reverse("receipt:kit-create")
    page = client.get(url, {"template": template.pk})
    assert page.context["form"]["previewed"].value() == f"{template.pk}:1"
    assert b"HDPE-500-HNO3" in page.content and b"500.125 mL" in page.content
    BottleType.objects.filter(pk=world["plain"].pk).update(is_active=False)
    response = client.post(url, {"template": template.pk, "order_reference": "SO-7"})
    assert response.status_code == 200
    assert "Bottle type HDPE-1L is retired" in " ".join(response.context["form"].non_field_errors())
    assert response.context["form"]["order_reference"].value() == "SO-7"
    assert not Kit.objects.exists()
    BottleType.objects.filter(pk=world["plain"].pk).update(is_active=True)
    # A preview of this template that went stale refuses; one of another template does not.
    save_kit_template(
        actor=world["pm"], template=template, name="Edited", lines=lines(world), reason="Edit"
    )
    stale = client.post(url, {"template": template.pk, "previewed": f"{template.pk}:1"})
    assert stale.status_code == 200 and b"changed after you opened" in stale.content
    assert client.post(url, {"template": template.pk, "previewed": "999:1"}).status_code == 302


# ------------------------------------------------------------- codes and concurrency


def test_codes_are_unique_printable_and_accepted_where_planned_codes_are_read(world, template):
    pm = world["pm"]
    codes = []
    for _ in range(3):
        codes += [b.code for b in pack_kit(actor=pm, template=template).bottles.all()]
    assert len(codes) == len(set(codes)) == 9
    for code in codes:
        assert re.fullmatch(r"KIT-\d{6}-\d{3}", code)
        barcode_svg(code)  # 1-40 printable ASCII characters
        assert validate_planned_bottle_code(code.lower(), set(codes), set()) == code


@pytest.mark.django_db(transaction=True)
def test_concurrent_packing_never_repeats_a_label_code(world, template):
    pm = world["pm"]

    def pack():
        try:
            return pack_kit(actor=pm, template=template).pk
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=6) as executor:
        pks = [future.result() for future in [executor.submit(pack) for _ in range(12)]]
    assert len(set(pks)) == 12
    codes = list(KitBottle.objects.values_list("code", flat=True))
    assert len(codes) == len(set(codes)) == 36


@pytest.mark.django_db(transaction=True)
def test_packing_waits_for_a_concurrent_retirement_and_refuses(world, template):
    admin = world["admin"]
    with transaction.atomic():
        bottle = BottleType.objects.select_for_update().get(pk=world["plain"].pk)

        def pack():
            try:
                return pack_kit(actor=world["pm"], template=template)
            except ValidationError as exc:
                return exc
            finally:
                connections.close_all()

        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(pack)
        bottle.is_active = False
        save_bottle_type(actor=admin, instance=bottle, reason="Retire", tests=None)
    result = future.result(timeout=30)
    executor.shutdown()
    assert isinstance(result, ValidationError) and "retired" in " ".join(result.messages)
    assert not Kit.objects.exists()


def test_packed_kits_are_append_only_in_the_database(world, template):
    kit = pack_kit(actor=world["pm"], template=template)
    for model, row, change in (
        (Kit, kit, {"order_reference": "edited"}),
        (KitLine, kit.lines.first(), {"quantity": 9}),
        (KitBottle, kit.bottles.first(), {"code": "KIT-EDITED"}),
    ):
        with pytest.raises(DatabaseError, match="cannot be updated or deleted"):
            with transaction.atomic():
                model.objects.filter(pk=row.pk).update(**change)
        with pytest.raises(DatabaseError, match="cannot be updated or deleted"):
            with transaction.atomic():
                connection.cursor().execute(
                    f"DELETE FROM {model._meta.db_table} WHERE id = %s", [row.pk]
                )


# ---------------------------------------------------------------------------- labels


def test_kit_labels_are_planned_and_print_as_one_page_each(client, world, template):
    from django.template.loader import render_to_string
    from weasyprint import HTML

    kit = pack_kit(actor=world["pm"], template=template)
    labels = kit_labels(kit)
    assert [label.code for label in labels] == [b.code for b in kit.bottles.all()]
    assert labels[0].heading == f"PLANNED · {kit.number} · bottle 1 of 3"
    assert "Not received, not a lab ID" in labels[0].detail
    assert labels[0].volume == "500.125 mL"  # the packed volume and unit, on a line of its own
    assert labels[0].extra.startswith("Tests: Copper (synthetic), Lead (synthetic)")
    document = HTML(
        string=render_to_string(
            "receipt/pdf/labels.html",
            {"rows": [{"label": item, "barcode": barcode_svg(item.code)} for item in labels]},
        )
    ).render()
    assert len(document.pages) == 3 and b"Client sample" not in render_label_pdf(labels)
    client.force_login(world["analyst"])
    response = client.get(reverse("receipt:kit-labels", args=[kit.pk]))
    assert response["Content-Type"] == "application/pdf" and response.content.startswith(b"%PDF-")
    assert response["Cache-Control"] == "private, no-store"


def test_long_bottle_text_still_fits_one_label(world):
    bottle = BottleType.objects.create(
        code="LONG",
        name="N" * 160,
        container_type="C" * 160,
        preservative="P" * 200,
        nominal_volume=Decimal("12345678.12345678"),
        volume_unit="u" * 40,
    )
    BottleTypeTest.objects.bulk_create(
        BottleTypeTest(bottle_type=bottle, test=test) for test in world["tests"].values()
    )
    template = save_kit_template(
        actor=world["pm"],
        project=world["project"],
        name="Long",
        lines=[{"bottle_type": bottle, "quantity": 2, "tests": list(world["tests"].values())}],
    )[0]
    kit = pack_kit(actor=world["pm"], template=template)
    assert render_label_pdf(kit_labels(kit)).startswith(b"%PDF-")


# ------------------------------------------------------------------- lists and menu


def test_lists_search_sort_filter_and_page_within_a_query_budget(
    client, world, template, django_assert_max_num_queries
):
    pm = world["pm"]
    other = Project.objects.create(client=world["client"], name="Second project")
    second = save_kit_template(actor=pm, project=other, name="Second", lines=lines(world))[0]
    for _ in range(14):
        pack_kit(actor=pm, template=template, order_reference="SO-A")
    for _ in range(13):
        pack_kit(actor=pm, template=second, order_reference="SO-B")
    client.force_login(world["analyst"])
    url = reverse("receipt:kit-list")
    with django_assert_max_num_queries(25):
        page = client.get(url)
    assert page.status_code == 200 and len(page.context["page_obj"]) == 25
    assert page.context["page_obj"].paginator.count == 27
    newest = page.context["page_obj"][0]
    assert client.get(url, {"q": newest.number}).context["page_obj"].paginator.count == 1
    assert client.get(url, {"q": "SO-B"}).context["page_obj"].paginator.count == 13
    assert client.get(url, {"project": other.pk}).context["page_obj"].paginator.count == 13
    ascending = client.get(url, {"sort": "number"}).context["page_obj"][0]
    assert ascending.pk < newest.pk
    assert client.get(url, {"q": "no such kit"}).status_code == 200
    bad = client.get(url, {"project": 999999})
    assert bad.status_code == 200 and len(bad.context["page_obj"]) == 0
    listing = reverse("receipt:kit-template-list")
    page = client.get(listing)
    assert page.context["page_obj"].paginator.count == 2
    assert client.get(listing, {"active": "no"}).context["page_obj"].paginator.count == 0
    assert client.get(listing, {"q": "second"}).context["page_obj"].paginator.count == 1


def test_empty_states_render(client, world):
    client.force_login(world["pm"])
    assert b"No kits packed yet" in client.get(reverse("receipt:kit-list")).content
    assert b"No kit templates yet" in client.get(reverse("receipt:kit-template-list")).content


def test_menu_shows_bottle_kits_to_receipt_roles_only(client, world):
    for name, shown in (
        ("custodian", True),
        ("pm", True),
        ("admin", True),
        ("analyst", False),
        ("reviewer", False),
    ):
        client.force_login(world[name])
        page = client.get(reverse("dashboard")).content
        assert (b"Bottle kits" in page) is shown, name


# ------------------------------------------------------------- review round 1


def _insert_child(kind, kit_id, line_id, bottle_type_id):
    """Try one child insert in the current connection's own transaction; returns the error."""
    try:
        with transaction.atomic():
            if kind == "bottle":
                KitBottle.objects.create(
                    kit_id=kit_id, line_id=line_id, sequence=99, code=f"KIT-{kit_id:06d}-099"
                )
            else:
                KitLine.objects.create(
                    kit_id=kit_id,
                    position=9,
                    bottle_type_id=bottle_type_id,
                    bottle_code="X",
                    bottle_name="x",
                    container_type="c",
                    preservative="None",
                    nominal_volume=Decimal("1"),
                    volume_unit="L",
                    quantity=1,
                    tests=[],
                )
    except DatabaseError as exc:
        return str(exc)
    return None


@pytest.mark.django_db(transaction=True)
def test_a_committed_kit_takes_no_new_lines_or_bottles(world, template):
    """K2(b): a later transaction cannot add a line or a bottle to a committed kit."""
    kit = pack_kit(actor=world["pm"], template=template)
    line_id, bottle_id = kit.lines.values_list("pk", "bottle_type_id").first()
    for kind in ("bottle", "line"):
        error = _insert_child(kind, kit.pk, line_id, bottle_id)
        assert error and "only in the transaction that packs it" in error
    assert kit.bottles.count() == 3 and kit.lines.count() == 2


@pytest.mark.django_db(transaction=True)
def test_another_connection_cannot_add_children_while_a_pack_is_in_flight(
    world, template, monkeypatch
):
    """K2(a), both orders: a second connection is refused while the pack is paused before its
    commit, and one that waits until the pack committed is refused too."""
    import threading

    from receipt import kits

    real, seen = kits.record_event, {}
    committed = threading.Event()
    executor = ThreadPoolExecutor(max_workers=2)

    def in_other_connection(job):
        def run():
            try:
                return job()
            finally:
                connections.close_all()

        return executor.submit(run)

    def pause_before_commit(**event):
        kit = event["obj"]
        line_id, bottle_id = kit.lines.values_list("pk", "bottle_type_id").first()
        seen["kit"] = kit.pk
        # Order 1: tries now, while the kit's transaction is still open.
        seen["during"] = [
            in_other_connection(lambda k=k: _insert_child(k, kit.pk, line_id, bottle_id)).result(
                timeout=30
            )
            for k in ("bottle", "line")
        ]
        # Order 2: a transaction that opened before the commit inserts after it.
        seen["after"] = [
            in_other_connection(
                lambda k=k: (committed.wait(30), _insert_child(k, kit.pk, line_id, bottle_id))[1]
            )
            for k in ("bottle", "line")
        ]
        return real(**event)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(kits, "record_event", pause_before_commit)
            kit = pack_kit(actor=world["pm"], template=template)
        committed.set()
        after = [future.result(timeout=30) for future in seen["after"]]
    finally:
        committed.set()
        executor.shutdown(wait=True)
    assert all(error and "only in the transaction" in error for error in seen["during"])
    assert all(error and "only in the transaction" in error for error in after)
    assert kit.pk == seen["kit"] and kit.bottles.count() == 3 and kit.lines.count() == 2
    event = AuditEvent.objects.get(action="receipt.kit.packed")
    assert event.after["bottle_codes"] == [b.code for b in kit.bottles.all()]


@pytest.mark.django_db(transaction=True)
def test_a_pack_inside_outer_atomic_blocks_and_savepoints_succeeds(world, template):
    """K2(c): the seal works through nested atomic blocks, and a rolled-back savepoint leaves the
    next pack working."""
    with transaction.atomic():
        with transaction.atomic():
            first = pack_kit(actor=world["pm"], template=template)
        try:
            with transaction.atomic():
                pack_kit(actor=world["pm"], template=template)
                raise RuntimeError("roll the savepoint back")
        except RuntimeError:
            pass
        second = pack_kit(actor=world["pm"], template=template)
    assert first.bottles.count() == second.bottles.count() == 3
    assert Kit.objects.count() == 2


def test_packing_works_in_the_testcase_wrapper(world, template):
    """K2(c): a test wrapped in one transaction (the db fixture) packs normally."""
    assert pack_kit(actor=world["pm"], template=template).bottles.count() == 3


def _open_kit(world, template, **extra):
    return Kit.objects.create(
        project=world["project"],
        template=template,
        template_name="x",
        template_revision=1,
        packed_by=world["pm"],
        **extra,
    )


def _open_line(kit, bottle_type):
    return KitLine.objects.create(
        kit=kit,
        position=1,
        bottle_type=bottle_type,
        bottle_code="X",
        bottle_name="x",
        container_type="c",
        preservative="None",
        nominal_volume=Decimal("1"),
        volume_unit="L",
        quantity=1,
        tests=[],
    )


@pytest.mark.django_db(transaction=True)
def test_a_kit_bottle_must_belong_to_a_line_of_its_own_kit(world, template):
    """K2(d): while a kit is open it takes lines and bottles, but a bottle only on its own line."""
    with transaction.atomic():
        first, second = _open_kit(world, template), _open_kit(world, template)
        first_line = _open_line(first, world["metals"])
        _open_line(second, world["metals"])
        with pytest.raises(DatabaseError, match="same kit"):
            with transaction.atomic():
                KitBottle.objects.create(kit=second, line=first_line, sequence=1, code="KIT-X-1")
        KitBottle.objects.create(kit=first, line=first_line, sequence=1, code="KIT-OWN-1")
        Kit.objects.filter(pk__in=[first.pk, second.pk]).update(sealed=True)


def test_the_same_transaction_cannot_add_children_after_sealing(world, template):
    kit = pack_kit(actor=world["pm"], template=template)
    assert kit.sealed and Kit.objects.get(pk=kit.pk).sealed
    line_id, bottle_id = kit.lines.values_list("pk", "bottle_type_id").first()
    for kind in ("bottle", "line"):
        error = _insert_child(kind, kit.pk, line_id, bottle_id)
        assert error and "before it is sealed" in error


@pytest.mark.django_db(transaction=True)
def test_a_kit_committed_without_sealing_is_refused_at_commit(world, template):
    with pytest.raises(DatabaseError, match="must be sealed"):
        _open_kit(world, template)  # autocommit: the deferred check fires as it commits
    with pytest.raises(DatabaseError, match="must be sealed"):
        with transaction.atomic():
            _open_kit(world, template)
            _open_kit(world, template)
    assert not Kit.objects.exists()
    # Sealing inside the same transaction is what lets it commit.
    with transaction.atomic():
        kit = _open_kit(world, template)
        Kit.objects.filter(pk=kit.pk).update(sealed=True)
    assert Kit.objects.get().sealed


@pytest.mark.django_db(transaction=True)
def test_the_only_update_a_kit_accepts_is_sealing_it(world, template):
    def update(**values):
        try:
            with transaction.atomic():
                Kit.objects.filter(pk=kit.pk).update(**values)
        except DatabaseError as exc:
            return str(exc)
        return None

    with transaction.atomic():
        kit = _open_kit(world, template)
        # Open kit: no other column changes, with or without sealing.
        assert "cannot be updated" in update(order_reference="changed")
        assert "cannot be updated" in update(sealed=True, order_reference="changed")
        assert "cannot be updated" in update(sealed=True, template_name="renamed")
        assert update(sealed=True) is None  # the permitted update
        # Sealed kit: it cannot be unsealed, re-sealed, changed or deleted.
        assert "cannot be updated" in update(sealed=False)
        assert "cannot be updated" in update(sealed=True)
        assert "cannot be updated" in update(order_reference="changed")
        with pytest.raises(DatabaseError, match="cannot be updated or deleted"):
            with transaction.atomic():
                Kit.objects.filter(pk=kit.pk).delete()
    row = Kit.objects.get(pk=kit.pk)
    assert row.sealed and row.order_reference == "" and row.template_name == "x"


def test_packing_refuses_a_bottle_whose_test_mapping_was_removed(world, template):
    """K3: the current bottle-to-test mapping is rechecked under the packing locks."""
    earlier = pack_kit(actor=world["pm"], template=template)
    save_bottle_type(
        actor=world["admin"],
        instance=BottleType.objects.get(pk=world["metals"].pk),
        tests=[world["tests"]["Lead"]],
        reason="Copper is no longer collected in this bottle",
    )
    with pytest.raises(ValidationError) as caught:
        pack_kit(actor=world["pm"], template=template)
    message = " ".join(caught.value.messages)
    assert "HDPE-500-HNO3 is no longer recorded as serving test Copper (synthetic)" in message
    assert Kit.objects.count() == 1
    assert [t["analyte"] for t in earlier.lines.first().tests] == [
        "Copper (synthetic)",
        "Lead (synthetic)",
    ]


def test_packing_refuses_a_test_whose_method_has_retired(world, template):
    """K3: a test is available only while its method is active too (as at receipt)."""
    from catalog.services import save_method

    earlier = pack_kit(actor=world["pm"], template=template)
    method = Method.objects.get()
    method.is_active = False
    save_method(actor=world["admin"], instance=method, reason="Method withdrawn")
    with pytest.raises(ValidationError) as caught:
        pack_kit(actor=world["pm"], template=template)
    message = " ".join(caught.value.messages)
    assert "HDPE-500-HNO3: test Lead (synthetic)" in message and "method SYN-ICP (r1)" in message
    assert Kit.objects.count() == 1 and earlier.lines.count() == 2
    with pytest.raises(ValidationError, match="Zinc .* method SYN-ICP"):
        save_kit_template(
            actor=world["pm"], project=world["project"], name="New", lines=lines(world)
        )


@contextmanager
def client_deactivation_worker(world):
    """A second connection that deactivates the client once `start()` is called. Leaving the block
    joins it: a worker exception or a timeout fails the test, success or not."""
    from receipt.services import update_client

    executor = ThreadPoolExecutor(max_workers=1)
    worker = {}

    def run():
        try:
            update_client(
                actor=world["pm"],
                client_id=world["client"].pk,
                expected_revision=Client.objects.get(pk=world["client"].pk).revision,
                reason="Account closed",
                is_active=False,
            )
        finally:
            connections.close_all()

    def start():
        worker["future"] = executor.submit(run)
        try:
            worker["future"].result(timeout=1.5)
            worker["finished_early"] = True
        except FuturesTimeout:  # still waiting for the client lock: the expected outcome
            worker["finished_early"] = False

    worker["start"] = start
    try:
        yield worker
    finally:
        try:
            if "future" in worker:
                worker["future"].result(timeout=30)  # raises the worker's own exception
        finally:
            executor.shutdown(wait=True)


@pytest.mark.django_db(transaction=True)
def test_a_client_deactivated_during_packing_waits_for_the_kit_then_applies(
    world, template, monkeypatch
):
    """K4: packing locks the client, so a concurrent deactivation cannot slip in unseen."""
    from receipt import kits

    real = kits._packing_problems
    with client_deactivation_worker(world) as worker:
        with monkeypatch.context() as patch:

            def pause_then_check(*args):
                worker["start"]()
                return real(*args)

            patch.setattr(kits, "_packing_problems", pause_then_check)
            kit = pack_kit(actor=world["pm"], template=template)
    assert worker["finished_early"] is False
    assert kit.pk and not Client.objects.get(pk=world["client"].pk).is_active
    with pytest.raises(ValidationError, match="Client “Synthetic Client” is inactive"):
        pack_kit(actor=world["pm"], template=template)


@pytest.mark.django_db(transaction=True)
def test_a_client_deactivated_during_template_creation_waits_for_it(world, monkeypatch):
    """K4: template creation locks the client before it checks it."""
    from receipt import kits

    real = kits._line_errors
    with client_deactivation_worker(world) as worker:
        with monkeypatch.context() as patch:

            def pause_then_check(*args):
                worker["start"]()
                return real(*args)

            patch.setattr(kits, "_line_errors", pause_then_check)
            created, _ = save_kit_template(
                actor=world["pm"], project=world["project"], name="Raced", lines=lines(world)
            )
    assert worker["finished_early"] is False and created.pk
    with pytest.raises(ValidationError, match="active project"):
        save_kit_template(
            actor=world["pm"], project=world["project"], name="Later", lines=lines(world)
        )


def _edit_post(world, template, **overrides):
    prefix = "form"
    data = {
        "name": template.name,
        "notes": "",
        "is_active": "on",
        "reason": "Change",
        f"{prefix}-TOTAL_FORMS": 2,
        f"{prefix}-INITIAL_FORMS": 2,
        f"{prefix}-MIN_NUM_FORMS": 1,
        f"{prefix}-MAX_NUM_FORMS": 40,
        f"{prefix}-0-bottle_type": world["metals"].pk,
        f"{prefix}-0-quantity": 2,
        f"{prefix}-0-tests": [world["tests"]["Lead"].pk, world["tests"]["Copper"].pk],
        f"{prefix}-1-bottle_type": world["plain"].pk,
        f"{prefix}-1-quantity": 1,
        f"{prefix}-1-tests": [world["tests"]["Zinc"].pk],
    }
    return data | overrides


def test_template_edit_requires_the_revision_it_was_opened_at(client, world, template):
    """K6: a post without the revision cannot replace a newer edit."""
    save_kit_template(
        actor=world["pm"],
        template=template,
        name="Newer",
        lines=lines(world),
        reason="Competing edit",
    )
    client.force_login(world["pm"])
    url = reverse("receipt:kit-template-edit", args=[template.pk])
    stale_values = _edit_post(world, template, name="Stale")
    missing = client.post(url, stale_values)
    assert missing.status_code == 200 and "expected_revision" in missing.context["form"].errors
    stale = client.post(url, stale_values | {"expected_revision": 1})
    assert stale.status_code == 200 and b"changed after you opened" in stale.content
    template.refresh_from_db()
    assert template.name == "Newer" and template.revision == 2
    ok = client.post(url, stale_values | {"expected_revision": 2})
    assert ok.status_code == 302


def test_a_template_retired_after_it_was_chosen_is_refused_by_name_keeping_the_order_number(
    client, world, template
):
    """K7: the named refusal reaches the form instead of a generic invalid choice."""
    client.force_login(world["custodian"])
    url = reverse("receipt:kit-create")
    save_kit_template(
        actor=world["pm"],
        template=template,
        name=template.name,
        is_active=False,
        lines=lines(world),
        reason="Contract ended",
    )
    page = client.post(url, {"template": template.pk, "order_reference": "SO-KEEP"})
    assert page.status_code == 200
    errors = " ".join(page.context["form"].non_field_errors())
    assert "Kit template “Quarterly metals” is inactive" in errors
    assert "Select a valid choice" not in page.content.decode()
    assert page.context["form"]["order_reference"].value() == "SO-KEEP"
    assert not Kit.objects.exists()


def test_an_inactive_project_after_selection_is_refused_by_name(client, world, template):
    client.force_login(world["custodian"])
    Project.objects.filter(pk=world["project"].pk).update(is_active=False)
    page = client.post(
        reverse("receipt:kit-create"), {"template": template.pk, "order_reference": "SO-2"}
    )
    assert "Project “Synthetic Project” is inactive" in " ".join(
        page.context["form"].non_field_errors()
    )
    assert page.context["form"]["order_reference"].value() == "SO-2"


def test_packed_kits_filter_finds_retired_templates_but_packing_lookup_does_not(
    client, world, template
):
    """K8: the historical filter lookup covers every template; the packing lookup stays active."""
    kit = pack_kit(actor=world["pm"], template=template)
    save_kit_template(
        actor=world["pm"],
        template=template,
        name=template.name,
        is_active=False,
        lines=lines(world),
        reason="Retired",
    )
    client.force_login(world["analyst"])
    search = {"q": "Quarterly"}
    packing = client.get(reverse("lookup", args=["kit-templates"]), search).json()
    history = client.get(reverse("lookup", args=["all-kit-templates"]), search).json()
    assert packing["results"] == []
    assert [row["value"] for row in history["results"]] == [str(template.pk)]
    page = client.get(reverse("receipt:kit-list"), {"template": template.pk})
    assert [k.pk for k in page.context["page_obj"]] == [kit.pk]
    assert b"Quarterly metals" in page.content
    assert reverse("lookup", args=["all-kit-templates"]).encode() in page.content
    client.force_login(world["portal"])
    for name in ("kit-templates", "all-kit-templates"):
        assert client.get(reverse("lookup", args=[name]), search).status_code == 403


@pytest.mark.parametrize(
    "path",
    [
        "/kits/?project=x",
        "/kits/?template=x",
        "/kits/?client=99999999999999999999",
        "/kit-templates/?client=x",
        "/kit-templates/?project=1.5",
        "/orders/?project=x",
        "/samples/?client=%00",
    ],
)
def test_malformed_remote_select_ids_render_the_invalid_filter_state(client, world, path):
    """K9: a malformed id in a filter is a form error, never a server error."""
    client.force_login(world["analyst"])
    page = client.get(path)
    assert page.status_code == 200
    assert page.context["filter_form"].errors and len(page.context["page_obj"]) == 0


def test_valid_remote_select_filters_still_show_their_selection(client, world, template):
    pack_kit(actor=world["pm"], template=template)
    client.force_login(world["analyst"])
    page = client.get(
        reverse("receipt:kit-list"),
        {"project": world["project"].pk, "template": template.pk},
    )
    html = page.content.decode()
    assert page.status_code == 200 and not page.context["filter_form"].errors
    assert f'value="{world["project"].pk}" selected' in html
    assert f'value="{template.pk}" selected' in html
