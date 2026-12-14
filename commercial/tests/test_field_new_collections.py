"""Prepare a project and start an unplanned collection on a registered browser (#213)."""

import json
import re
from html import unescape
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse

from catalog.models import TestDefinition
from commercial import field_devices
from commercial.field_collection_access import (
    GRANT_COOKIE,
    OFFLINE_WINDOW_EXPIRED,
    SCOPE_HEADER,
    STATE_HEADER,
)
from commercial.forms import SubmissionSampleForm
from commercial.models import Submission, SubmissionSample
from core.models import AuditEvent
from receipt.models import Project, Sample
from receipt.vocabulary import CONTAINER_TYPES, PRESERVATIVES

from .conftest import PASSWORD, make_user

pytestmark = pytest.mark.django_db

LIST = reverse("field:new-collections")
DAY_MS = 86_400_000


def form_path(project):
    return reverse("field:new-collection", args=[project.pk])


def register(client, user):
    # A real sign-in sets the browser-visible markers that bind the offline window.
    client.post(reverse("account_login"), {"login": user.username, "password": PASSWORD})
    path = reverse("field:device")
    client.get(path)
    assert client.post(path, {"name": "Field tablet"}).status_code == 302
    page = client.get(path)
    return page.context["device"], page.context["field_scope"]


def test_list_offers_only_the_active_projects_of_the_samplers_client(client, lab):
    account = lab["a"]
    Project.objects.create(client=account["client"], name="Closed lagoon", is_active=False)
    second = Project.objects.create(
        client=account["client"], name="North well field", number="NW-7", site_address="Well 3"
    )
    register(client, account["user"])

    page = client.get(LIST)
    assert page.status_code == 200
    names = [project.name for project in page.context["page_obj"]]
    assert names == sorted([account["project"].name, second.name])
    assert b"Closed lagoon" not in page.content
    assert lab["b"]["project"].name.encode() not in page.content
    assert form_path(second).encode() in page.content
    assert b"data-field-project-preparation" in page.content
    assert b"Prepare for offline use" in page.content
    assert b"data-field-new-recovery" in page.content
    assert "no-store" in page["Cache-Control"]
    # The page carries the registration window that preparation compares with each form.
    content = page.content.decode()
    assert f'data-scope="{page.context["field_scope"]}"' in content
    assert f'data-verified-at="{page.context["field_verified_at"]}"' in content
    assert client.cookies[GRANT_COOKIE].value


def test_both_pages_need_an_active_registration_on_a_client_account(client, lab):
    account = lab["a"]
    client.force_login(account["user"])
    for path in (LIST, form_path(account["project"])):
        response = client.get(path)
        assert response.status_code == 302 and response["Location"] == reverse("field:device")

    device, _scope = register(client, account["user"])
    field_devices.revoke_device(actor=lab["custodian"], pk=device.pk, reason="Lost tablet")
    for path in (LIST, form_path(account["project"])):
        assert client.get(path)["Location"] == reverse("field:device")

    client.force_login(lab["custodian"])
    assert client.get(LIST).status_code == 403
    assert client.get(form_path(account["project"])).status_code == 403
    client.logout()
    assert client.get(LIST)["Location"].startswith(reverse("account_login"))
    assert client.get(form_path(account["project"]))["Location"].startswith(
        reverse("account_login")
    )


def test_form_offers_the_portal_choices_for_one_owned_project(client, lab):
    account = lab["a"]
    retired = TestDefinition.objects.create(
        method=lab["tests"]["lead"].method,
        analyte=lab["tests"]["copper"].analyte,
        matrix="wastewater",
        unit="mg/L",
        is_active=False,
    )
    _device, scope = register(client, account["user"])

    page = client.get(form_path(account["project"]))
    assert page.status_code == 200
    form = page.context["form"]
    portal_tests = SubmissionSampleForm.base_fields["tests"].queryset
    assert list(form.fields["tests"].queryset) == list(portal_tests)
    assert retired not in form.fields["tests"].queryset
    content = unescape(page.content.decode())
    for option in (*CONTAINER_TYPES, *PRESERVATIVES):
        assert f">{option}</option>" in content
    for value, label in Sample.SampleType.choices:
        assert f'value="{value}"' in content and label in content
    assert 'value="composite"' in content and 'value="grab"' in content
    assert f'data-scope="{scope}"' in content
    assert f'data-project-id="{account["project"].pk}"' in content
    assert f'data-prepared-at="{page.context["field_server_now"]}"' in content
    assert "Choices prepared" in content
    assert "The laboratory does not receive it from this form." in content
    sources = re.search(r'data-sources="([^"]*)"', page.content.decode()).group(1)
    assert json.loads(unescape(sources)) == {
        k: list(v) for k, v in Sample.SOURCES_BY_MATRIX.items()
    }
    # Local saving only: no submit button and no destination.
    start = content[content.index("data-field-new-collection ") :]
    entry = start[: start.index("</form>")]
    assert 'type="submit"' not in entry
    assert "action=" not in re.search(r"<form[^>]*>", entry).group(0)
    assert "data-vr-new-uuid" in content
    assert "Save on this device" in content and "data-field-clock-options" in content

    assert client.get(form_path(lab["b"]["project"])).status_code == 404
    account["project"].is_active = False
    account["project"].save(update_fields=["is_active"])
    assert client.get(form_path(account["project"])).status_code == 404


def test_another_clients_registration_cannot_read_a_project(client, lab):
    register(client, lab["b"]["user"])
    assert client.get(form_path(lab["a"]["project"])).status_code == 404
    names = [project.name for project in client.get(LIST).context["page_obj"]]
    assert names == [lab["b"]["project"].name]


def test_preparation_request_must_name_the_current_registration(client, lab):
    account = lab["a"]
    device, scope = register(client, account["user"])
    path = form_path(account["project"])

    prepared = client.get(path, headers={SCOPE_HEADER: scope})
    assert prepared.status_code == 200 and b"data-field-new-collection" in prepared.content
    mismatch = client.get(path, headers={SCOPE_HEADER: "0" * 64})
    assert mismatch.status_code == 403 and mismatch[STATE_HEADER] == "scope-mismatch"

    other = Client()
    _other_device, other_scope = register(other, make_user("portal_a2", client=account["client"]))
    assert client.get(path, headers={SCOPE_HEADER: other_scope}).status_code == 403

    field_devices.revoke_device(actor=lab["custodian"], pk=device.pk, reason="Lost tablet")
    revoked = client.get(path, headers={SCOPE_HEADER: scope})
    assert revoked.status_code == 403 and revoked[STATE_HEADER] == "registration-revoked"
    client.logout()
    signed_out = client.get(path, headers={SCOPE_HEADER: scope})
    assert signed_out.status_code == 401 and signed_out[STATE_HEADER] == "sign-in-required"


def test_expired_offline_window_refuses_new_work_until_sign_in(client, lab, settings):
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 1
    account = lab["a"]
    signed_in = 1_750_000_000_000
    with patch("commercial.field_collection_access._current_time_ms", return_value=signed_in):
        _device, scope = register(client, account["user"])
    path = form_path(account["project"])

    with patch(
        "commercial.field_collection_access._current_time_ms", return_value=signed_in + DAY_MS
    ):
        refused = client.get(path, headers={SCOPE_HEADER: scope})
        assert refused.status_code == 409 and refused[STATE_HEADER] == OFFLINE_WINDOW_EXPIRED
        assert refused.cookies[GRANT_COOKIE]["max-age"] == 0
        page = client.get(path)
        assert page.context["form"] is None
        assert b"Offline access has expired. Sign in again to start a new collection." in (
            page.content
        )
        assert b"data-field-new-collection " not in page.content
        listing = client.get(LIST)
        assert b"data-field-project-preparation" not in listing.content
        assert b"Offline access has expired." in listing.content

        client.post(reverse("account_logout"))
        client.post(
            reverse("account_login"), {"login": account["user"].username, "password": PASSWORD}
        )
        renewed = client.get(path, headers={SCOPE_HEADER: scope})
        assert renewed.status_code == 200 and renewed.context["form"] is not None


def test_disabled_offline_capture_shows_why_new_work_is_unavailable(client, lab, settings):
    settings.FIELD_OFFLINE_CAPTURE_DAYS = 0
    _device, scope = register(client, lab["a"]["user"])
    page = client.get(form_path(lab["a"]["project"]))
    assert page.context["form"] is None
    assert b"The laboratory has disabled starting field collections offline." in page.content
    refused = client.get(form_path(lab["a"]["project"]), headers={SCOPE_HEADER: scope})
    assert refused.status_code == 409


def test_new_collection_pages_only_read(client, lab):
    _device, scope = register(client, lab["a"]["user"])
    events = AuditEvent.objects.count()
    for path in (LIST, form_path(lab["a"]["project"])):
        assert client.get(path, headers={SCOPE_HEADER: scope}).status_code == 200
        assert client.post(path, {"client_sample_id": "Synthetic"}).status_code == 405
    assert AuditEvent.objects.count() == events
    assert not Submission.objects.exists() and not SubmissionSample.objects.exists()


def test_field_device_links_new_collections_and_lists_local_saves(client, lab):
    register(client, lab["a"]["user"])
    page = client.get(reverse("field:device"))
    assert LIST.encode() in page.content
    assert b"Saved new collections" in page.content
    assert b"js/field-new-collections.js" in page.content
