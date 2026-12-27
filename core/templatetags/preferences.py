"""Template side of core.preferences: the signed-in user's saved presentation settings.

{% load preferences %}
{% client_preferences %}                  JSON for the page's scripts (<script id="vr-preferences">)
"""

from django import template
from django.utils.html import json_script

from core import preferences

register = template.Library()


@register.simple_tag(takes_context=True)
def client_preferences(context):
    request = context.get("request")
    saved = preferences.for_request(request) if request is not None else {}
    shared = {key: value for key, value in saved.items() if preferences.CLIENT_KEYS.match(key)}
    if "admin" not in context.get("user_roles", ()):
        shared.pop("nav.pinned", None)
    return json_script(shared, "vr-preferences")
