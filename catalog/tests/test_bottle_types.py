from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, IntegrityError, transaction
from django.urls import reverse

from accounts.roles import ROLES
from catalog.models import BottleType
from catalog.services import save_bottle_type
from core.models import AuditEvent
from core.widgets import OTHER
from receipt.models import Client
from receipt.vocabulary import CONTAINER_TYPES, PRESERVATIVES

pytestmark = pytest.mark.django_db


def specification(**changes):
    return {
        "code": "SYN-1",
        "name": "Synthetic sample bottle",
        "container_type": CONTAINER_TYPES[0],
        "preservative": PRESERVATIVES[0],
        "nominal_volume": "40.12345678",
        "volume_unit": "mL",
        "notes": "Synthetic note",
        "is_active": True,
    } | changes


def test_admin_changes_are_exact_attributed_and_reversible(client, admin_user):
    client.force_login(admin_user)
    listing = reverse("catalog:bottle-type-list")
    create = reverse("catalog:bottle-type-create")
    assert b"No bottle types defined yet" in client.get(listing).content
    fragment = client.get(create, HTTP_X_VR_FORM="1")
    assert b'data-vr-documentation-id="catalog-bottle-type-form"' in fragment.content
    for field, vocabulary in (("container_type", CONTAINER_TYPES), ("preservative", PRESERVATIVES)):
        choices = dict(fragment.context["form"].fields[field].widget.choices)
        assert set(vocabulary) <= choices.keys() and OTHER in choices
    data = specification(container_type=OTHER, container_type_other="Synthetic carboy")
    assert client.post(create, data).url == listing
    bottle = BottleType.objects.get()
    assert bottle.nominal_volume == Decimal("40.12345678")
    assert bottle.container_type == "Synthetic carboy"
    edit = reverse("catalog:bottle-type-edit", args=[bottle.pk])
    assert f'class="vr-row-link" href="{edit}"' in client.get(listing).content.decode()

    def submit(**changes):
        data.update(changes)
        form = client.get(edit).context["form"]
        data["original_state"] = form["original_state"].value()
        data["original_tests"] = form["original_tests"].value()
        return client.post(edit, data)

    assert "reason" in submit(is_active=False).context["form"].errors
    assert (
        submit(
            preservative=OTHER,
            preservative_other="Synthetic buffer",
            is_active=True,
            nominal_volume="125.5",
            reason="Changed supply specification",
        ).url
        == listing
    )
    assert submit(is_active=False, reason="Supply discontinued").url == listing
    duplicate = client.post(create, specification(code="  syn-1  "))
    assert duplicate.status_code == 200 and "code" in duplicate.context["form"].errors
    assert b"code already exists" in duplicate.content
    assert BottleType.objects.get(pk=bottle.pk).is_active is False
    assert submit(is_active=True, reason="Supply restored").url == listing
    assert submit(nominal_volume="125.500", reason="").url == listing
    bottle.refresh_from_db()
    assert bottle.is_active and bottle.preservative == "Synthetic buffer"
    assert bottle.nominal_volume == Decimal("125.5")
    events = list(
        AuditEvent.objects.filter(
            object_type="catalog.bottletype", object_id=str(bottle.pk)
        ).order_by("occurred_at")
    )
    assert [event.action for event in events] == [
        "catalog.bottle_type.created",
        "catalog.bottle_type.updated",
        "catalog.bottle_type.retired",
        "catalog.bottle_type.reactivated",
    ]
    assert all(event.actor == admin_user for event in events)
    assert events[0].before == {} and events[0].after["nominal_volume"] == "40.12345678"
    assert events[1].after["nominal_volume"] == "125.50000000"
    assert events[1].after["preservative"] == "Synthetic buffer"
    assert events[2].after["is_active"] is False and events[3].after["is_active"] is True
    for previous, following in zip(events, events[1:], strict=False):
        assert previous.after == following.before
    assert [event.reason for event in events[1:]] == [
        "Changed supply specification",
        "Supply discontinued",
        "Supply restored",
    ]


@pytest.mark.parametrize("role", [role for role in ROLES if role != "admin"] + ["client"])
def test_bottle_access_checks_views_and_service(client, make_user, role):
    if role == "client":
        user = make_user("portal", "admin", client=Client.objects.create(name="Synthetic client"))
    else:
        user = make_user("staff-user", role)
    bottle = BottleType.objects.create(**specification())
    create = reverse("catalog:bottle-type-create")
    edit = reverse("catalog:bottle-type-edit", args=[bottle.pk])
    listing = reverse("catalog:bottle-type-list")
    assert client.get(listing).status_code == 302
    client.force_login(user)
    response = client.get(listing)
    assert response.status_code == (403 if role == "client" else 200)
    assert (
        edit not in response.content.decode()
        and f'href="{create}"' not in response.content.decode()
    )
    for url in (create, edit):
        assert client.get(url).status_code == 403
        assert client.post(url, specification(is_active=False)).status_code == 403
    with pytest.raises(PermissionDenied):
        save_bottle_type(actor=user, instance=bottle, reason="Attempted edit")
    assert BottleType.objects.get().is_active and not AuditEvent.objects.exists()


@pytest.mark.parametrize(
    "changes,field",
    [
        ({"nominal_volume": "0"}, "nominal_volume"),
        ({"nominal_volume": "-1"}, "nominal_volume"),
        ({"nominal_volume": "0.123456789"}, "nominal_volume"),
        ({"nominal_volume": "1000000000000"}, "nominal_volume"),
        ({"nominal_volume": "NaN"}, "nominal_volume"),
        ({"volume_unit": " "}, "volume_unit"),
        ({"code": ""}, "code"),
        ({"name": ""}, "name"),
        ({"preservative": OTHER, "preservative_other": " "}, "preservative"),
        ({"container_type": OTHER, "container_type_other": ""}, "container_type"),
    ],
)
def test_validation_keeps_the_form_and_writes_nothing(client, admin_user, changes, field):
    client.force_login(admin_user)
    page = client.post(reverse("catalog:bottle-type-create"), specification(**changes))
    assert page.status_code == 200 and field in page.context["form"].errors
    assert not BottleType.objects.exists() and not AuditEvent.objects.exists()


def test_database_enforces_uniqueness_and_retention_and_audit_failure_rolls_back(admin_user):
    bottle = BottleType.objects.create(**specification())
    with pytest.raises(IntegrityError), transaction.atomic():
        BottleType.objects.create(**specification(code="syn-1"))
    with pytest.raises(DatabaseError, match="cannot be updated or deleted"), transaction.atomic():
        BottleType.objects.filter(pk=bottle.pk).delete()
    bottle.is_active = False
    with patch("catalog.services.record_event", side_effect=RuntimeError("Audit unavailable")):
        with pytest.raises(RuntimeError, match="Audit unavailable"):
            save_bottle_type(actor=admin_user, instance=bottle, reason="Discontinued")
    assert BottleType.objects.get().is_active and not AuditEvent.objects.exists()
    with pytest.raises(ValidationError):
        save_bottle_type(actor=admin_user, instance=BottleType(**specification(nominal_volume=0.1)))


def test_stale_edit_cannot_undo_retirement(client, admin_user):
    client.force_login(admin_user)
    bottle = BottleType.objects.create(**specification())
    edit = reverse("catalog:bottle-type-edit", args=[bottle.pk])
    token = client.get(edit).context["form"]["original_state"].value()
    assert (
        client.post(
            edit,
            specification(
                original_state=token, original_tests="", is_active=False, reason="Discontinued"
            ),
        ).status_code
        == 302
    )
    for original in (token, "", "forged"):
        page = client.post(
            edit,
            specification(
                name="Pending correction",
                reason="Rename",
                original_state=original,
                original_tests="",
            ),
        )
        assert page.status_code == 200 and page.context["form"].errors
        assert page.context["form"]["name"].value() == "Pending correction"
        if original == token:
            assert b"changed after you opened" in page.content
    bottle.refresh_from_db()
    assert not bottle.is_active and bottle.name == "Synthetic sample bottle"
    assert AuditEvent.objects.count() == 1


def test_bottle_grid_search_filter_sort_and_page(client, analyst, django_assert_max_num_queries):
    BottleType.objects.bulk_create(
        [BottleType(**specification(code=f"SYN-{n:02d}")) for n in range(26)]
        + [
            BottleType(
                **specification(
                    code="ZZZ",
                    is_active=False,
                    preservative="Custom buffer",
                    container_type="Custom glass",
                    notes="Seasonal",
                )
            )
        ]
    )
    client.force_login(analyst)
    url = reverse("catalog:bottle-type-list")
    assert client.get(url).context["page_obj"].paginator.count == 27
    with django_assert_max_num_queries(24):
        page = client.get(url, {"page": 2, "sort": "-code"})
        assert [row.code for row in page.context["page_obj"]] == ["SYN-01", "SYN-00"]
    page = client.get(
        url,
        {
            "q": "SEASON",
            "status": "retired",
            "preservative": "Custom buffer",
            "container_type": "Custom glass",
            "per_page": 50,
        },
    )
    assert [row.code for row in page.context["page_obj"]] == ["ZZZ"]
    assert (
        len(page.context["active_filters"]) == 4
        and page.context["page_obj"].paginator.per_page == 50
    )
    assert b"40.12345678 mL" in page.content
    assert b"No bottle types match" in client.get(url, {"q": "absent"}).content
    invalid = client.get(url, {"status": "bogus"})
    assert invalid.context["filter_form"].errors and not invalid.context["page_obj"]


def test_served_tests_are_saved_audited_and_need_a_reason_to_change(admin_user, catalog_rows):
    lead, copper = catalog_rows["tests"]["lead"], catalog_rows["tests"]["copper"]
    bottle, changed = save_bottle_type(
        actor=admin_user, instance=BottleType(**specification()), tests=[lead]
    )
    assert changed and list(bottle.served.values_list("test_id", flat=True)) == [lead.pk]
    created = AuditEvent.objects.get(action="catalog.bottle_type.created")
    assert created.after["tests"] == [lead.pk]
    # The set is the only change: a reason is needed and the audit shows both sets.
    with pytest.raises(ValidationError) as caught:
        save_bottle_type(actor=admin_user, instance=bottle, tests=[lead, copper])
    assert "reason" in caught.value.message_dict
    save_bottle_type(
        actor=admin_user, instance=bottle, tests=[copper, lead], reason="Also serves copper"
    )
    event = AuditEvent.objects.get(action="catalog.bottle_type.updated")
    assert event.before["tests"] == [lead.pk] and event.after["tests"] == sorted(
        [lead.pk, copper.pk]
    )
    # The same set again, in another order, changes nothing and records nothing.
    _, changed = save_bottle_type(
        actor=admin_user, instance=bottle, tests=[lead, copper], reason="Same"
    )
    assert not changed and AuditEvent.objects.count() == 2
    # Omitting the set keeps it.
    save_bottle_type(
        actor=admin_user, instance=bottle, tests=None, reason="Retired", expected_tests=None
    )
    assert bottle.served.count() == 2


def test_inactive_tests_cannot_be_added_but_a_served_one_can_stay_or_go(admin_user, catalog_rows):
    lead, copper = catalog_rows["tests"]["lead"], catalog_rows["tests"]["copper"]
    bottle, _ = save_bottle_type(
        actor=admin_user, instance=BottleType(**specification()), tests=[lead]
    )
    type(lead).objects.filter(pk=lead.pk).update(is_active=False)
    type(copper).objects.filter(pk=copper.pk).update(is_active=False)
    with pytest.raises(ValidationError, match="inactive"):
        save_bottle_type(actor=admin_user, instance=bottle, tests=[lead, copper], reason="Add")
    lead.refresh_from_db()
    save_bottle_type(actor=admin_user, instance=bottle, tests=[lead], reason="Keep as is")
    save_bottle_type(actor=admin_user, instance=bottle, tests=[], reason="Drop it")
    assert not bottle.served.exists()


def test_served_tests_form_is_stale_checked_and_listed(client, admin_user, catalog_rows):
    lead, copper = catalog_rows["tests"]["lead"], catalog_rows["tests"]["copper"]
    client.force_login(admin_user)
    bottle, _ = save_bottle_type(
        actor=admin_user, instance=BottleType(**specification()), tests=[lead]
    )
    edit = reverse("catalog:bottle-type-edit", args=[bottle.pk])
    form = client.get(edit).context["form"]
    token, tests_token = form["original_state"].value(), form["original_tests"].value()
    assert tests_token == str(lead.pk) and form["tests"].value() == [lead.pk]
    post = specification(
        original_state=token,
        original_tests=tests_token,
        tests=[lead.pk, copper.pk],
        reason="Add copper",
    )
    save_bottle_type(
        actor=admin_user,
        instance=bottle,
        tests=[copper],
        reason="Someone else",
        expected_tests=None,
    )
    stale = client.post(edit, post)
    assert stale.status_code == 200 and b"changed after you opened" in stale.content
    assert list(bottle.served.values_list("test_id", flat=True)) == [copper.pk]
    fresh = client.get(edit).context["form"]
    post |= {
        "original_state": fresh["original_state"].value(),
        "original_tests": fresh["original_tests"].value(),
    }
    assert client.post(edit, post).status_code == 302
    assert sorted(bottle.served.values_list("test_id", flat=True)) == sorted([lead.pk, copper.pk])
    listing = client.get(reverse("catalog:bottle-type-list"))
    assert listing.context["page_obj"][0].test_total == 2
    assert b"Tests served" in listing.content
