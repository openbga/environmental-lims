"""Kit templates and packing.

Who may act: project managers (and admin, who holds the operational roles) define kit templates,
because they prepare client work; the people who receive samples (custodians and project
managers) pack kits. Anyone on staff may read. A packed kit copies its template, the bottle
specifications and the tests as they were when it was packed, and never changes afterwards.
"""

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from accounts.roles import require_role
from catalog.models import BottleType, BottleTypeTest, Method, TestDefinition
from core.audit import record_event

from .kit_models import (
    MAX_KIT_BOTTLES,
    MAX_LINE_QUANTITY,
    Kit,
    KitBottle,
    KitLine,
    KitTemplate,
    KitTemplateLine,
)
from .models import Client, Project
from .widgets import test_option_data

TEMPLATE_ROLES = ("project_manager",)
PACK_ROLES = ("custodian", "project_manager")
STALE = (
    "This kit template changed after you opened it. Your input has been kept; "
    "reload and compare the current values before saving again."
)
MAX_REFERENCE = 120


def test_label(definition):
    return test_option_data(definition)["text"]


def _lock_client_and_project(project_id):
    """Lock the client, then the project, as receipt's own services do (client first), so a
    deactivation committed before this transaction ends is seen and one after it waits."""
    project = Project.objects.only("client_id").get(pk=project_id)
    client = Client.objects.select_for_update().get(pk=project.client_id)
    project = Project.objects.select_for_update().get(pk=project_id)
    return client, project


def _lock_catalog_rows(bottle_ids, test_ids):
    """Lock the methods, bottle types and tests a kit depends on, in the order catalog's own
    services take them, and return the tests (with methods) as read after the locks."""
    list(
        Method.objects.select_for_update()
        .filter(pk__in=TestDefinition.objects.filter(pk__in=test_ids).values("method_id"))
        .order_by("pk")
    )
    list(BottleType.objects.select_for_update().filter(pk__in=bottle_ids).order_by("pk"))
    return {
        test.pk: test
        for test in TestDefinition.objects.select_for_update(of=("self",))
        .select_related("analyte", "method")
        .filter(pk__in=test_ids)
        .order_by("pk")
    }


def template_state(template):
    """The audit view of a template: its fields and its lines with their tests."""
    return {
        "project": template.project_id,
        "name": template.name,
        "notes": template.notes,
        "is_active": template.is_active,
        "revision": template.revision,
        "lines": [
            {
                "bottle_type": line.bottle_type_id,
                "quantity": line.quantity,
                "tests": sorted(test.pk for test in line.tests.all()),
            }
            for line in template.lines.prefetch_related("tests").order_by("position")
        ],
    }


def _line_errors(lines, previous):
    """Check submitted lines against the catalog, under lock; returns (errors, rows).

    `previous` maps bottle type id to the test ids it already had on this template: a retired
    bottle or an inactive or no-longer-served test stays on a line that already had it, and is
    refused when packing. New choices must be active, and tests must be served by the bottle."""
    errors = []
    if not lines:
        return ["Add at least one bottle to the kit."], []
    ids = [line["bottle_type"].pk for line in lines]
    if len(set(ids)) != len(ids):
        errors.append("Each bottle type can appear once; raise its quantity instead.")
    total = sum(line["quantity"] for line in lines)
    if total > MAX_KIT_BOTTLES:
        errors.append(
            f"A kit holds at most {MAX_KIT_BOTTLES} bottles (this one has {total}), "
            "the most labels one print job takes."
        )
    wanted_tests = {t.pk for line in lines for t in line["tests"]}
    tests = _lock_catalog_rows(ids, wanted_tests)
    bottles = {b.pk: b for b in BottleType.objects.filter(pk__in=ids)}
    served = {}
    for row in BottleTypeTest.objects.filter(bottle_type_id__in=ids):
        served.setdefault(row.bottle_type_id, set()).add(row.test_id)
    rows = []
    for line in lines:
        bottle = bottles.get(line["bottle_type"].pk)
        if bottle is None:
            errors.append("A selected bottle type no longer exists.")
            continue
        kept = previous.get(bottle.pk)
        if not isinstance(line["quantity"], int) or not 1 <= line["quantity"] <= MAX_LINE_QUANTITY:
            errors.append(f"{bottle.code}: quantity must be between 1 and {MAX_LINE_QUANTITY}.")
        if not bottle.is_active and kept is None:
            errors.append(f"{bottle.code} is retired and cannot be added to a kit template.")
        chosen = sorted({t.pk for t in line["tests"]})
        if not chosen:
            errors.append(f"{bottle.code}: choose the tests this bottle is for.")
        for pk in chosen:
            test = tests.get(pk)
            if test is None:
                errors.append(f"{bottle.code}: a selected test no longer exists.")
            elif pk not in (kept or ()):
                if not test.is_available:
                    errors.append(f"{bottle.code}: {_unavailable(test)}")
                if pk not in served.get(bottle.pk, ()):
                    errors.append(
                        f"{bottle.code} is not recorded as serving {test_label(test)}. "
                        "An administrator can add it to the bottle type in the catalog."
                    )
        rows.append((bottle, line["quantity"], chosen))
    return errors, rows


@transaction.atomic
def save_kit_template(
    *,
    actor,
    template=None,
    project=None,
    name,
    notes="",
    is_active=True,
    lines,
    reason="",
    expected_revision=None,
):
    """Create a kit template for `project`, or change `template`. Returns (template, changed).

    `lines` is a list of {"bottle_type": BottleType, "quantity": int, "tests": [TestDefinition]}
    in kit order. Every change adds one audit event with the whole template before and after."""
    require_role(actor, *TEMPLATE_ROLES)
    name = " ".join((name or "").split())
    notes = (notes or "").strip()
    reason = (reason or "").strip()
    errors = {}
    if not name:
        errors["name"] = "Enter a name for the kit template."
    elif len(name) > KitTemplate._meta.get_field("name").max_length:
        errors["name"] = "The name is too long."
    previous, before = {}, {}
    if template is not None:
        template = (
            KitTemplate.objects.select_for_update(of=("self",))
            .select_related("project")
            .get(pk=template.pk)
        )
        if expected_revision is not None and template.revision != expected_revision:
            raise ValidationError(STALE)
        before = template_state(template)
        previous = {line["bottle_type"]: set(line["tests"]) for line in before["lines"]}
        project = template.project
        project_row = project
    else:
        client, project_row = _lock_client_and_project(project.pk)
        if not project_row.is_active or not client.is_active:
            raise ValidationError(
                {"project": "Kit templates can only be created for an active project."}
            )
    clash = KitTemplate.objects.filter(project=project_row, name__iexact=name)
    if template is not None:
        clash = clash.exclude(pk=template.pk)
    if name and clash.exists():
        errors["name"] = "This project already has a kit template with this name."
    line_errors, rows = _line_errors(lines, previous)
    if line_errors:
        errors["__all__"] = line_errors
    if errors:
        raise ValidationError(errors)

    if template is None:
        template = KitTemplate(project=project_row, name=name)
    template.name, template.notes, template.is_active = name, notes, bool(is_active)
    candidate = {
        "project": project_row.pk,
        "name": name,
        "notes": notes,
        "is_active": template.is_active,
        "lines": [
            {"bottle_type": bottle.pk, "quantity": quantity, "tests": chosen}
            for bottle, quantity, chosen in rows
        ],
    }
    if before and {k: v for k, v in before.items() if k != "revision"} == candidate:
        return template, False
    if before and not reason:
        raise ValidationError({"reason": "Give the reason for this change."})
    if before:
        template.revision += 1
    try:
        with transaction.atomic():  # a savepoint: two renames can still collide on the name
            template.save()
    except IntegrityError as exc:
        raise ValidationError(
            {"name": "This project already has a kit template with this name."}
        ) from exc
    if before:
        template.lines.all().delete()
    for position, (bottle, quantity, chosen) in enumerate(rows, 1):
        line = KitTemplateLine.objects.create(
            template=template, position=position, bottle_type=bottle, quantity=quantity
        )
        line.tests.set(chosen)
    if not before:
        action = "created"
    elif template.is_active != before["is_active"]:
        action = "reactivated" if template.is_active else "retired"
    else:
        action = "updated"
    record_event(
        actor=actor,
        action=f"receipt.kittemplate.{action}",
        obj=template,
        before=before,
        after=template_state(template),
        reason=reason,
    )
    return template, True


def _unavailable(test):
    """Why a test cannot be used for new work, naming the test and, or its method."""
    if not test.is_active:
        return f"test {test_label(test)} is inactive."
    return f"test {test_label(test)} is unavailable because its method {test.method} is inactive."


def _packing_problems(template, project, client, lines, served):
    problems = []
    if not template.is_active:
        problems.append(f"Kit template “{template.name}” is inactive.")
    if not project.is_active:
        problems.append(f"Project “{project.name}” is inactive.")
    if not client.is_active:
        problems.append(f"Client “{client.name}” is inactive.")
    if not lines:
        problems.append(f"Kit template “{template.name}” has no bottles.")
    for line in lines:
        code = line.bottle_type.code
        if not line.bottle_type.is_active:
            problems.append(f"Bottle type {code} is retired.")
        for test in line.tests.all():
            if test.pk not in served.get(line.bottle_type_id, ()):
                problems.append(f"{code} is no longer recorded as serving test {test_label(test)}.")
            if not test.is_available:
                problems.append(f"{code}: {_unavailable(test)}")
    return problems


def _packed_tests(line):
    packed = []
    for test in sorted(line.tests.all(), key=lambda t: (t.analyte.name, t.method.code, t.pk)):
        data = test_option_data(test)
        packed.append(
            {
                "id": test.pk,
                # Durable identity of what was packed: the analyte and the method version rows.
                # The names below can be edited later; these cannot be pointed elsewhere
                # unnoticed. A kit packed before these two keys existed has neither.
                "analyte_id": test.analyte_id,
                "method_id": test.method_id,
                "analyte": data["analyte"],
                "method_code": data["method_code"],
                "method_version": data["method_version"],
                "unit": data["unit"],
                "matrix": test.matrix,
                "label": data["text"],
            }
        )
    return packed


def kit_state(kit):
    return {
        "project": kit.project_id,
        "template": kit.template_id,
        "template_name": kit.template_name,
        "template_revision": kit.template_revision,
        "order_reference": kit.order_reference,
        "bottle_codes": [b.code for b in kit.bottles.order_by("sequence")],
        "lines": [
            {
                "bottle_code": line.bottle_code,
                "container_type": line.container_type,
                "preservative": line.preservative,
                "nominal_volume": str(line.nominal_volume),
                "volume_unit": line.volume_unit,
                "quantity": line.quantity,
                "tests": [test["id"] for test in line.tests],
            }
            for line in kit.lines.order_by("position")
        ],
    }


@transaction.atomic
def pack_kit(*, actor, template, order_reference="", expected_revision=None):
    """Pack one kit from `template`: copy its lines, make the planned bottle codes and audit it.

    The template, project, bottle types and tests are locked and checked again, so a bottle
    retired or a project deactivated a moment earlier refuses the kit by name."""
    require_role(actor, *PACK_ROLES)
    order_reference = " ".join((order_reference or "").split())
    if len(order_reference) > MAX_REFERENCE:
        raise ValidationError(
            {"order_reference": f"Use at most {MAX_REFERENCE} characters for the order number."}
        )
    template = (
        KitTemplate.objects.select_for_update().filter(pk=getattr(template, "pk", None)).first()
    )
    if template is None:
        raise ValidationError("This kit template no longer exists.")
    if expected_revision is not None and template.revision != expected_revision:
        raise ValidationError(STALE)
    client, project = _lock_client_and_project(template.project_id)
    stored = list(template.lines.prefetch_related("tests").order_by("position"))
    # Lock the catalog rows the kit copies, then read them fresh.
    _lock_catalog_rows(
        [line.bottle_type_id for line in stored],
        {test.pk for line in stored for test in line.tests.all()},
    )
    lines = list(
        template.lines.select_related("bottle_type")
        .prefetch_related("tests__analyte", "tests__method")
        .order_by("position")
    )
    served = {}
    for row in BottleTypeTest.objects.filter(
        bottle_type_id__in=[line.bottle_type_id for line in lines]
    ):
        served.setdefault(row.bottle_type_id, set()).add(row.test_id)
    problems = _packing_problems(template, project, client, lines, served)
    if problems:
        raise ValidationError(problems)
    kit = Kit.objects.create(
        project=project,
        template=template,
        template_name=template.name,
        template_revision=template.revision,
        order_reference=order_reference,
        packed_by=actor,
    )
    sequence = 0
    bottles = []
    for position, line in enumerate(lines, 1):
        bottle = line.bottle_type
        packed = KitLine.objects.create(
            kit=kit,
            position=position,
            bottle_type=bottle,
            bottle_code=bottle.code,
            bottle_name=bottle.name,
            container_type=bottle.container_type,
            preservative=bottle.preservative,
            nominal_volume=bottle.nominal_volume,
            volume_unit=bottle.volume_unit,
            quantity=line.quantity,
            tests=_packed_tests(line),
        )
        for _ in range(line.quantity):
            sequence += 1
            bottles.append(
                KitBottle(kit=kit, line=packed, sequence=sequence, code=bottle_code(kit, sequence))
            )
    KitBottle.objects.bulk_create(bottles)
    # Seal in the same transaction, after the lines and codes and before the audit event.
    Kit.objects.filter(pk=kit.pk, sealed=False).update(sealed=True)
    kit.sealed = True
    record_event(actor=actor, action="receipt.kit.packed", obj=kit, after=kit_state(kit))
    return kit


def bottle_code(kit, sequence):
    """Printable, uppercase ASCII, at most 40 characters: the shape planned bottle codes take
    wherever a bottle is read back at receipt (receipt.labels.barcode_svg)."""
    return f"{kit.number}-{sequence:03d}"
