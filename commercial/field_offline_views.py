"""Public resources used to reopen prepared field work without a connection."""

import hashlib
import json
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .dispatch_photos import MAX_PHOTO_BYTES
from .field_collection_access import allow_field_capture
from .field_device_forms import FieldPreparedBottleLookupForm
from .models import DispatchPhoto

_STYLES = (
    "vendor/bootstrap-5.3.8/css/bootstrap.min.css",
    "vendor/tom-select/tom-select.bootstrap5.css",
    "vendor/vanilla-calendar-pro-3.4.0/layout.css",
    "css/app.css",
)
_SCRIPTS = (
    "vendor/bootstrap-5.3.8/js/bootstrap.bundle.min.js",
    "js/app.js",
    "vendor/tom-select/tom-select.complete.min.js",
    "vendor/vanilla-calendar-pro-3.4.0/index.js",
    "js/controls.js",
    "js/field-identity.js",
    "vendor/quagga2-1.14.1/quagga.min.js",
    "js/bottle-camera.js",
    "js/field-offline.js",
    "js/field-handover-photo.js",
    "js/field-collection-photo.js",
    "js/field-handover-print.js",
    "js/field-carrier-handovers.js",
    "js/field-direct-handovers.js",
    "js/field-sampler-transfers.js",
    "js/test-picker.js",
    "js/field-new-collections.js",
    "js/field-collections.js",
)
_THEME = "js/theme-init.js"
_OTHER = (
    _THEME,
    "img/mark.svg",
    "img/icons.svg",
    "vendor/overpass-5.3.0/overpass-latin-wght-normal.woff2",
    "vendor/overpass-5.3.0/overpass-latin-ext-wght-normal.woff2",
)
_SHELL_MARKER = "X-Field-Offline-Shell"


def _shell():
    # Always render without a request so the public bytes do not vary by session or account.
    return render_to_string(
        "commercial/portal/field_offline.html",
        {
            "bottle_lookup_form": FieldPreparedBottleLookupForm(),
            "handover_photo_kinds": DispatchPhoto.Kind.choices,
            "handover_photo_max_bytes": MAX_PHOTO_BYTES,
            "launch_url": reverse("field:device"),
            "status_url": reverse("field:collection-status"),
            "csrf_cookie_name": settings.CSRF_COOKIE_NAME,
            "styles": [static(name) for name in _STYLES],
            "scripts": [static(name) for name in _SCRIPTS],
            "theme_url": static(_THEME),
        },
    ).encode()


@never_cache
@require_safe
def field_offline_shell(request):
    content = _shell()
    response = HttpResponse(
        content,
        content_type="text/html; charset=utf-8",
        headers={_SHELL_MARKER: hashlib.sha256(content).hexdigest()},
    )
    return allow_field_capture(response, bottle_camera=True)


@never_cache
@require_safe
def field_service_worker(request):
    names = (*_STYLES, *_SCRIPTS, *_OTHER)
    urls = [static(name) for name in names]
    shell_digest = hashlib.sha256(_shell()).hexdigest()
    version = hashlib.sha256(json.dumps([shell_digest, urls]).encode())
    if settings.DEBUG:
        # The development static URLs have no content hash.
        for name in names:
            path = finders.find(name)
            if path:
                version.update(Path(path).read_bytes())
    config = {
        "launch": reverse("field:device"),
        "shell": reverse("field:offline-shell"),
        "shellHeader": _SHELL_MARKER,
        "shellDigest": shell_digest,
        "version": version.hexdigest(),
        "assets": urls,
    }
    return HttpResponse(
        render_to_string("commercial/field_service_worker.js", {"config": json.dumps(config)}),
        content_type="text/javascript; charset=utf-8",
    )
