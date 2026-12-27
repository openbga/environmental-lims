"""Per-user presentation preferences (core/preferences.py): kept on the server, never shared."""

import json
import re

import pytest
from django.urls import reverse

from accounts.models import User
from core.models import Lab, UserPreference
from core.preferences import FAVORITES_KEY, clean
from receipt.models import Client

LAYOUT = {"order": ["client", "lab_id"], "hidden": ["project"]}


def post(client, key, value):
    return client.post(
        reverse("preference"),
        json.dumps({"key": key, "value": value}),
        content_type="application/json",
    )


def page_prefs(client, path):
    """The preferences a page hands to its scripts ({% client_preferences %})."""
    response = client.get(path)
    html = response.content.decode()
    start = html.index('<script id="vr-preferences" type="application/json">') + len(
        '<script id="vr-preferences" type="application/json">'
    )
    return json.loads(html[start : html.index("</script>", start)])


@pytest.mark.django_db
def test_grid_layout_is_saved_per_user_and_isolated(client, staff):
    first, second = staff("analyst-a", "analyst"), staff("analyst-b", "analyst")
    client.force_login(first)
    assert post(client, "grid:receipt.samples:v3", LAYOUT).status_code == 204
    assert page_prefs(client, reverse("receipt:sample-list")) == {"grid:receipt.samples:v3": LAYOUT}
    client.force_login(second)
    assert page_prefs(client, reverse("receipt:sample-list")) == {}  # defaults for everyone else
    client.force_login(first)
    assert post(client, "grid:receipt.samples:v3", None).status_code == 204  # reset
    # Only the grid layout is removed; the What's new seen mark (core.changelog) stays.
    assert not UserPreference.objects.filter(user=first).exclude(key="whats_new.seen").exists()


@pytest.mark.django_db
def test_bad_values_are_refused_and_stored_junk_falls_back(client, staff):
    user = staff("custodian-a", "custodian")
    client.force_login(user)
    assert post(client, "grid:receipt.samples:v3", {"order": "lab_id"}).status_code == 400
    assert post(client, "grid:x:v1", {"order": ["<b>"], "hidden": []}).status_code == 400
    assert (
        post(client, "page:receipt:sample-list", {"per_page": 50}).status_code == 400
    )  # server-set
    assert post(client, "theme", "dark").status_code == 400
    assert (
        client.post(reverse("preference"), "not json", content_type="text/plain").status_code == 400
    )
    assert client.get(reverse("preference")).status_code == 405
    # Something stored in an older format is ignored, not trusted (read at the next sign-in).
    UserPreference.objects.create(user=user, key="grid:receipt.samples:v3", value=["lab_id"])
    UserPreference.objects.create(user=user, key="page:receipt:sample-list", value={"per_page": 7})
    client.logout()
    client.force_login(user)
    assert page_prefs(client, reverse("receipt:sample-list")) == {}
    response = client.get(reverse("receipt:sample-list"))
    assert response.context["page_obj"].paginator.per_page == 25


def test_clean_accepts_only_the_declared_shapes():
    assert clean("grid:a.b:v1", LAYOUT) == LAYOUT
    assert clean("grid:a.b:v1", {**LAYOUT, "extra": 1}) is None
    assert clean("page:receipt:sample-list", {"per_page": 100, "sort": "-received"}) == {
        "per_page": 100,
        "sort": "-received",
    }
    assert clean("page:receipt:sample-list", {"per_page": True}) is None
    assert clean("page:receipt:sample-list", {"sort": "x; drop"}) is None
    assert clean("nav.collapsed", True) is True
    assert clean("nav.collapsed", "yes") is None


@pytest.mark.django_db
def test_page_size_and_sort_persist_per_user_and_page(client, staff):
    user, other = staff("custodian-b", "custodian"), staff("custodian-c", "custodian")
    client.force_login(user)
    url = reverse("receipt:sample-list")
    assert client.get(url).context["page_obj"].paginator.per_page == 25  # default
    client.get(url, {"per_page": 50, "sort": "lab_id"})
    response = client.get(url)  # no parameters: the saved ones apply
    assert response.context["page_obj"].paginator.per_page == 50
    assert response.context["request"].GET["sort"] == "lab_id"
    assert client.get(url, {"per_page": 100}).context["page_obj"].paginator.per_page == 100
    assert client.get(url).context["page_obj"].paginator.per_page == 100
    for invalid in ("9", "²"):
        assert client.get(url, {"per_page": invalid}).status_code == 400
    assert UserPreference.objects.get(user=user, key="page:receipt:sample-list").value == {
        "per_page": 100,
        "sort": "lab_id",
    }
    client.force_login(other)
    assert client.get(url).context["page_obj"].paginator.per_page == 25


@pytest.mark.django_db
def test_legacy_sidebar_setting_and_anonymous_requests(client, staff):
    assert post(client, "nav.collapsed", True).status_code == 302  # sign in first
    user = staff("reviewer-a", "reviewer")
    client.force_login(user)
    assert post(client, "nav.collapsed", True).status_code == 204
    assert page_prefs(client, reverse("dashboard")) == {"nav.collapsed": True}


@pytest.mark.django_db
def test_settings_are_read_once_per_sign_in(client, staff):
    user = staff("custodian-d", "custodian")
    client.force_login(user)
    assert post(client, "nav.collapsed", True).status_code == 204
    client.get(reverse("dashboard"))
    UserPreference.objects.filter(user=user).delete()  # only the session copy remains
    assert page_prefs(client, reverse("dashboard")) == {"nav.collapsed": True}
    client.logout()
    client.force_login(user)  # a new sign-in reads the database again
    assert page_prefs(client, reverse("dashboard")) == {}


def test_a_first_save_costs_two_queries_and_reads_nothing_more(client, staff):
    """Saving a new preference locks the user's row and inserts, deciding the cap from the
    database in that one statement: two queries, and no separate look-up or count (this keeps a
    first dashboard visit within its query ceiling)."""
    from django.db import connection
    from django.test import RequestFactory
    from django.test.utils import CaptureQueriesContext

    from core import preferences

    user = staff("pref-first", "analyst")
    request = RequestFactory().get("/")
    request.user = user
    request.session = {}
    preferences.for_request(request)
    with CaptureQueriesContext(connection) as captured:
        preferences.save(request, preferences.DASHBOARD_KEY, "bench")
    statements = [q["sql"] for q in captured if not q["sql"].startswith(("SAVEPOINT", "RELEASE"))]
    assert len(statements) == 2, statements
    assert preferences.for_request(request)[preferences.DASHBOARD_KEY] == "bench"
    assert UserPreference.objects.get(user=user, key=preferences.DASHBOARD_KEY).value == "bench"


def test_two_sessions_cannot_store_more_than_the_cap(staff):
    """Each session caches the preferences read at sign-in; the cap is decided from the database
    when a new key is saved, so a second session cannot push the user past it."""
    from django.test import RequestFactory

    from core import preferences

    user = staff("pref-cap", "analyst")
    UserPreference.objects.bulk_create(
        UserPreference(user=user, key=f"page:cap{n}", value={"per_page": 25})
        for n in range(preferences.MAX_PREFERENCES - 1)
    )

    def session():
        request = RequestFactory().get("/")
        request.user = user
        request.session = {}
        assert len(preferences.for_request(request)) == preferences.MAX_PREFERENCES - 1
        return request

    first, second = session(), session()  # both cached 299 preferences
    preferences.save(first, "page:one", {"per_page": 50})
    with pytest.raises(ValueError, match="Too many"):
        preferences.save(second, "page:two", {"per_page": 50})
    assert UserPreference.objects.filter(user=user).count() == preferences.MAX_PREFERENCES
    # A key the database already holds can still be changed from the stale session.
    preferences.save(second, "page:one", {"per_page": 100})
    assert UserPreference.objects.get(user=user, key="page:one").value == {"per_page": 100}
    assert UserPreference.objects.filter(user=user).count() == preferences.MAX_PREFERENCES


def shortcuts(client, route="dashboard"):
    html = client.get(reverse(route)).content.decode()
    return re.findall(r'data-shortcut="([^"]+)"', html)


def test_favorites_are_ordered_personal_and_resettable(client, staff):
    first = staff("favorites-first", "analyst")
    second = staff("favorites-second", "analyst")
    defaults = ["dashboard", "worklist", "batches"]
    client.force_login(first)
    assert shortcuts(client) == defaults
    assert post(client, FAVORITES_KEY, ["training", "worklist"]).status_code == 204
    # A later change in the lab only reaches someone following the defaults.
    updated = ["batches", "dashboard"]
    Lab.objects.create(name="Example lab", menu_defaults={"analyst": updated})
    client.force_login(second)
    assert shortcuts(client) == updated
    client.force_login(first)
    assert shortcuts(client) == ["training", "worklist"]
    assert post(client, FAVORITES_KEY, []).status_code == 204
    assert shortcuts(client) == []
    reset = post(client, FAVORITES_KEY, None)
    assert reset.status_code == 204
    assert reset["X-VR-Default-Favorites"].split() == updated
    assert shortcuts(client) == updated
    assert not UserPreference.objects.filter(user=first, key=FAVORITES_KEY).exists()


def test_legacy_admin_pins_add_to_defaults_until_reset(client, staff):
    admin = staff("pin-owner", "admin")
    client.force_login(admin)
    defaults = ["dashboard", "samples", "clients"]
    assert post(client, "nav.pinned", []).status_code == 204
    assert shortcuts(client) == defaults
    assert post(client, "nav.pinned", ["samples", "catalog"]).status_code == 204
    for route in ("dashboard", "receipt:client-list", "receipt:sample-list"):
        assert shortcuts(client, route) == [*defaults, "catalog"]
    assert post(client, FAVORITES_KEY, ["catalog"]).status_code == 204
    assert shortcuts(client) == ["catalog"]
    assert post(client, FAVORITES_KEY, None).status_code == 204
    assert shortcuts(client) == defaults


def test_favorites_are_checked_on_save_and_after_access_changes(client, staff):
    admin = staff("favorite-owner", "admin")
    client.force_login(admin)
    assert post(client, FAVORITES_KEY, ["catalog", "training"]).status_code == 204
    assert shortcuts(client) == ["catalog", "training"]
    analyst = staff("analyst-favorites", "analyst")
    admin.groups.set(analyst.groups.all())
    assert shortcuts(client) == ["training"]
    assert FAVORITES_KEY not in page_prefs(client, reverse("dashboard"))
    html = client.get(reverse("dashboard")).content.decode()
    assert 'data-favorite="catalog"' not in html
    assert 'data-shortcut="catalog"' not in html
    assert post(client, "nav.pinned", ["training"]).status_code == 403
    for value in (["catalog"], ["worklist", "worklist"], ["<b>"], ["unknown"], "training"):
        assert post(client, FAVORITES_KEY, value).status_code == 400
    assert shortcuts(client) == ["training"]


@pytest.mark.django_db
def test_clients_and_unassigned_accounts_cannot_change_staff_favorites(client):
    assert post(client, FAVORITES_KEY, []).status_code == 302
    for account in (None, Client.objects.create(name="Example account")):
        name = f"favorites-{bool(account)}"
        client.force_login(
            User.objects.create_user(name, f"{name}@example.invalid", client=account)
        )
        for value in ([], ["dashboard"], None):
            assert post(client, FAVORITES_KEY, value).status_code == 403
    assert b"data-favorite=" not in client.get(reverse("portal:home")).content
