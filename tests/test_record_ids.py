"""Text becomes a record id in one way (core.record_ids): ASCII digits within the bigint range.
No caller can reach a server error with a malformed or absurd id."""

import pytest
from django import forms
from django.urls import reverse

from commercial.models import Submission
from core.lookups import RemoteSelect
from core.record_ids import MAX_ID, record_id
from receipt.models import Client
from tests.test_dashboard import portal_flow  # noqa: F401

pytestmark = pytest.mark.django_db

ABSURD = ["²", "１２", "٣", "-1", "0", "00", "1.5", " 7", "7 ", "1e3", str(MAX_ID + 1), "9" * 40]


def test_a_record_id_is_ascii_digits_within_the_positive_bigint_range():
    assert record_id("17") == 17 and record_id("0017") == 17
    assert record_id(str(MAX_ID)) == MAX_ID
    assert record_id(17) == 17
    for text in (*ABSURD, "", None, "9" * 4301):
        assert record_id(text) is None, text


def test_the_selected_id_lookup_treats_an_absurd_or_malformed_id_as_absent():
    class Form(forms.Form):
        client = forms.ModelChoiceField(
            Client.objects.all(), required=False, widget=RemoteSelect("clients")
        )

    real = Client.objects.create(name="Present Client")
    for value in (*ABSURD, "9" * 4301, "abc"):
        html = Form(data={"client": value})["client"].as_widget()
        assert "selected" not in html, value
    assert "selected" in Form(data={"client": str(real.pk)})["client"].as_widget()


def test_the_project_form_ignores_an_unusable_client_preset(client, staff):
    pm = staff("pm-preset", "project_manager")
    real = Client.objects.create(name="Preset Client")
    client.force_login(pm)
    for value in (*ABSURD, "9" * 4301):
        assert client.get(reverse("receipt:project-create"), {"client": value}).status_code == 200
    preset = client.get(reverse("receipt:project-create"), {"client": str(real.pk)})
    assert preset.context["form"].initial.get("client") == str(real.pk)


def test_the_portal_like_input_copies_only_an_owned_sample(client, portal_flow):  # noqa: F811
    client.force_login(portal_flow["user_a"])
    draft = Submission.objects.get(number="SUB-P1D")
    for value in (*ABSURD, "9" * 4301):
        response = client.get(
            reverse("client_commercial:sample-create", args=[draft.pk]), {"like": value}
        )
        assert response.status_code == 200, value
