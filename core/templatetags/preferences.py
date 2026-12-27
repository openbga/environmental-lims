"""Template side of core.preferences: the signed-in user's saved presentation settings.

{% load preferences %}
{% client_preferences %}                  JSON for the page's scripts (<script id="vr-preferences">)
"""

from django import template
from django.utils.html import json_script

from accounts.roles import ROLES
from core import menu_defaults, preferences

register = template.Library()


@register.simple_tag(takes_context=True)
def client_preferences(context):
    request = context.get("request")
    saved = preferences.for_request(request) if request is not None else {}
    shared = {key: value for key, value in saved.items() if preferences.CLIENT_KEYS.match(key)}
    return json_script(shared, "vr-preferences")


@register.simple_tag(takes_context=True)
def staff_favorites(context, sections):
    """Use only links in this request's menu, even after a change of role or permission."""
    groups = context.get("user_group_names", ())
    if not set(groups).intersection(ROLES):
        return None
    visible = {key for section in sections for key in section["items"]}
    starting = menu_defaults.starting_favorites(context.get("lab"), groups)
    defaults = [key for key in starting if key in visible]
    prefs = preferences.for_request(context["request"])
    saved = prefs.get(preferences.FAVORITES_KEY)
    if saved is None:
        # Old pins were additional links. An empty Quick access list kept the original bar.
        pins = prefs.get(preferences.LEGACY_PINS_KEY, []) if "admin" in groups else []
        selected = list(dict.fromkeys([*defaults, *(key for key in pins if key in visible)]))
    else:
        selected = [key for key in saved if key in visible]
    return {
        "selected": selected,
        "defaults": defaults,
        "personal": saved is not None or selected != defaults,
    }
