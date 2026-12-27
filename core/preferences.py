"""Per-user presentation preferences, stored on the server (lab workstations are shared).

Keys and the values they accept:
  grid:<grid>:v<version>  {"order": [column id, …], "hidden": [column id, …]}, static/js/grid.js
  page:<view name>        {"per_page": 25 | 50 | 100, "sort": "<-column>"}, the middleware below
  nav.favorites           ordered personal favorites (absent follows role defaults, [] clears)
  nav.pinned              previous administrator Quick access pins, added to starting favorites
  nav.collapsed           legacy sidebar preference, accepted for older open pages
  dashboard.page          "<page key>", the last role dashboard chosen (core.dashboards), written
                          only by that page's view; an unknown or no longer held key is ignored
  notices.off             [notice kind, …] the client notices this user switched off; written by
                          the portal's Email notices page, read by core.notices when sending.
                          Unlike the rest it narrows what is sent rather than how a page looks.
  whats_new.seen          {"date": "YYYY-MM-DD", "ids": [entry id, …]}, set by the What's new
                          page (core.views.whats_new) for its unread indicator (core.changelog)

Every value is checked when written and again when read: a value that no longer fits (an old
format, a column that was removed) is ignored and the page falls back to its defaults.
Presentation only: a preference never widens what a user may see.
"""

import json
import re

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import connection, transaction
from django.http import HttpResponse, HttpResponseBadRequest
from django.views.decorators.http import require_POST

from accounts.roles import assigned_groups, require_role, require_staff
from core.changelog import valid_marker
from core.grids import PAGE_SIZES
from core.menu_defaults import starting_favorites
from core.models import ClientNotice, UserPreference
from core.templatetags.navigation import visible_staff_items

MAX_PREFERENCES = 300  # per user: grids and pages are a bounded set
MAX_BODY = 8_000  # bytes of one request
GRID_KEY = re.compile(r"^grid:[a-z0-9_.-]{1,80}:v\d{1,3}$")
PAGE_KEY = re.compile(r"^page:[a-z0-9_:-]{1,100}$")
COLUMN_ID = re.compile(r"^[a-z0-9_-]{1,40}$")
SORT = re.compile(r"^-?[a-z0-9_]{1,40}$")
DASHBOARD_KEY = "dashboard.page"  # written only by the dashboard pages, never by /preferences/
DASHBOARD_PAGE = re.compile(r"^[a-z]{1,30}$")
WHATS_NEW_KEY = "whats_new.seen"  # written only by the What's new page, never by /preferences/
FAVORITES_KEY = "nav.favorites"
LEGACY_PINS_KEY = "nav.pinned"
CLIENT_KEYS = re.compile(r"^(grid:|nav\.collapsed$)")  # favorites render only in the staff menu


def _columns(value):
    return (
        isinstance(value, list)
        and len(value) <= 60
        and all(isinstance(item, str) and COLUMN_ID.match(item) for item in value)
    )


def clean(key, value):
    """The value if it is valid for the key, else None."""
    if GRID_KEY.match(key):
        if isinstance(value, dict) and set(value) == {"order", "hidden"}:
            if _columns(value["order"]) and _columns(value["hidden"]):
                return value
        return None
    if PAGE_KEY.match(key):
        if not isinstance(value, dict) or not set(value) <= {"per_page", "sort"}:
            return None
        cleaned = {}
        if value.get("per_page") in PAGE_SIZES and not isinstance(value["per_page"], bool):
            cleaned["per_page"] = value["per_page"]
        if isinstance(value.get("sort"), str) and SORT.match(value["sort"]):
            cleaned["sort"] = value["sort"]
        return cleaned or None
    if key in (FAVORITES_KEY, LEGACY_PINS_KEY):
        return value if _columns(value) and len(set(value)) == len(value) else None
    if key == "nav.collapsed":
        return value if isinstance(value, bool) else None
    if key == DASHBOARD_KEY:
        return value if isinstance(value, str) and DASHBOARD_PAGE.match(value) else None
    if key == WHATS_NEW_KEY:
        return value if valid_marker(value) else None
    if key == "notices.off":
        kinds = ClientNotice.Kind.values
        listed = isinstance(value, list) and all(isinstance(item, str) for item in value)
        if listed and value and len(set(value)) == len(value) and set(value) <= set(kinds):
            return value
        return None
    return None


SESSION_KEY = "vr_preferences"


def _preference_session(request):
    # Django saves the whole session. Even a list GET that remembers a new page size
    # could overwrite a later lab switch and its field sign-in marker in another tab.
    if getattr(request, "multi_lab", False):
        return None
    return getattr(request, "session", None)


def for_request(request):
    """Read preferences once per request, also caching them per sign-in in a single lab."""
    if hasattr(request, "_vr_preferences"):
        return request._vr_preferences
    prefs = {}
    user = getattr(request, "user", None)
    session = _preference_session(request)
    if user is not None and user.is_authenticated:
        cached = session.get(SESSION_KEY) if session is not None else None
        if isinstance(cached, dict) and cached.get("user") == user.pk:
            stored = cached.get("prefs", {}).items()
        else:
            stored = UserPreference.objects.filter(user=user).values_list("key", "value")
        for key, value in stored:
            if (valid := clean(key, value)) is not None:
                prefs[key] = valid
        if session is not None and cached != {"user": user.pk, "prefs": prefs}:
            session[SESSION_KEY] = {"user": user.pk, "prefs": prefs}
    request._vr_preferences = prefs
    return prefs


def _remember(request, prefs):
    if (session := _preference_session(request)) is not None:
        session[SESSION_KEY] = {"user": request.user.pk, "prefs": dict(prefs)}


def _store(user, key, value):
    """Insert or update one preference, deciding the cap from the database: refused (False) when
    the key is new and the user already holds MAX_PREFERENCES rows. The copy kept in the session
    can be stale (another session may have saved since sign-in), so it is not trusted for this.
    The user's row is locked for the statement's transaction so two sessions cannot both pass the
    count; two queries in all."""
    table = UserPreference._meta.db_table
    with transaction.atomic():
        get_user_model().objects.select_for_update(no_key=True).filter(pk=user.pk).first()
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO {table} (user_id, key, value, updated_at)
                SELECT %s, %s, %s::jsonb, now()
                WHERE (SELECT COUNT(*) FROM {table} WHERE user_id = %s) < %s
                   OR EXISTS (SELECT 1 FROM {table} WHERE user_id = %s AND key = %s)
                ON CONFLICT (user_id, key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
                """,
                [user.pk, key, json.dumps(value), user.pk, MAX_PREFERENCES, user.pk, key],
            )
            return cursor.rowcount == 1


def save(request, key, value):
    """Store (or, for None, remove) one preference of the signed-in user. Raises ValueError."""
    prefs = for_request(request)
    if value is None:
        keys = [key, LEGACY_PINS_KEY] if key == FAVORITES_KEY else [key]
        UserPreference.objects.filter(user=request.user, key__in=keys).delete()
        for name in keys:
            prefs.pop(name, None)
        _remember(request, prefs)
        return
    if clean(key, value) != value:
        raise ValueError(f"Not a valid value for {key!r}.")
    # The session's copy of the notice opt-out can be older than storage (another session may have
    # changed it), so that key is always written: delivery reads storage.
    if prefs.get(key) == value and key != "notices.off":
        return
    if not _store(request.user, key, value):
        raise ValueError("Too many saved preferences.")
    prefs[key] = value
    _remember(request, prefs)


@login_required
@require_POST
def preference(request):
    """POST {"key": …, "value": …} (value null removes it): the signed-in user's own setting."""
    if len(request.body) > MAX_BODY:
        return HttpResponseBadRequest("Too large.")
    try:
        data = json.loads(request.body)
        key, value = data["key"], data["value"]
        if not isinstance(key, str) or not (
            GRID_KEY.match(key) or key in ("nav.collapsed", FAVORITES_KEY, LEGACY_PINS_KEY)
        ):
            raise ValueError("Unknown preference.")
        if key in (FAVORITES_KEY, LEGACY_PINS_KEY):
            if key == LEGACY_PINS_KEY:
                require_role(request.user, "admin")
            else:
                require_staff(request.user)
            if value is not None and (
                clean(key, value) is None or not set(value) <= visible_staff_items(request.user)
            ):
                raise ValueError("Choose destinations from the staff menu.")
        save(request, key, value)
    except (ValueError, KeyError, TypeError) as error:
        return HttpResponseBadRequest(str(error))
    response = HttpResponse(status=204)
    if key == FAVORITES_KEY and value is None:
        # The defaults may have changed while this page was open. Send the current
        # ordered keys with the normal empty response so the user can keep editing.
        defaults = starting_favorites(request.lab, assigned_groups(request.user))
        response["X-VR-Default-Favorites"] = " ".join(defaults)
    return response


class GridPreferenceMiddleware:
    """Remember each user's page size and sort per list, and apply them when the URL has none.

    Lists follow the shared grid contract (core.grids): `per_page` and `sort` in the query string.
    A valid value in the URL is saved for this page; without one, the saved value is added to the
    request, so the view, its pagination and its links all see it. The view still validates both.
    """

    PARAMS = ("per_page", "sort")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        user = getattr(request, "user", None)
        match = request.resolver_match
        if request.method != "GET" or user is None or not user.is_authenticated or match is None:
            return None
        key = f"page:{match.view_name}"
        if not PAGE_KEY.match(key):
            return None
        stored = for_request(request).get(key, {})
        given = {}
        try:
            page_size = int(request.GET.get("per_page", 0))
        except ValueError:
            page_size = None
        if page_size in PAGE_SIZES:
            given["per_page"] = page_size
        if SORT.match(request.GET.get("sort", "")):
            given["sort"] = request.GET["sort"]
        if given and {**stored, **given} != stored:
            save(request, key, {**stored, **given})
        missing = {
            name: stored[name] for name in self.PARAMS if name in stored and name not in request.GET
        }
        if missing:
            params = request.GET.copy()
            for name, value in missing.items():
                params[name] = str(value)
            request.GET = params
            request.vr_saved_params = set(missing)  # links may leave these out (core.grids)
        return None
