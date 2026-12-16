import hashlib
import json
from urllib.parse import urlsplit

import pytest
from django.urls import reverse


@pytest.mark.django_db
def test_offline_resources_are_public_even_when_requested_by_a_signed_in_sampler(
    client, lab, settings
):
    shell_url = reverse("field:offline-shell")
    worker_url = reverse("field:service-worker")
    anonymous_shell = client.get(shell_url, secure=True)
    anonymous_worker = client.get(worker_url, secure=True)

    client.get(reverse("account_login"), secure=True)
    csrf = client.cookies[settings.CSRF_COOKIE_NAME].value
    client.force_login(lab["a"]["user"])
    session = client.cookies[settings.SESSION_COOKIE_NAME].value
    for url, public in [(shell_url, anonymous_shell), (worker_url, anonymous_worker)]:
        signed_in = client.get(url, secure=True)
        assert signed_in.status_code == public.status_code == 200
        assert signed_in.content == public.content
        assert not public.cookies
        assert set(signed_in.cookies) <= {settings.SESSION_COOKIE_NAME}
        assert all(cookie.value == session for cookie in signed_in.cookies.values())
        assert csrf.encode() not in public.content and session.encode() not in public.content
        assert "no-store" in signed_in["Cache-Control"]

    assert b"data-field-offline" in anonymous_shell.content
    assert b"Prepared direct handovers" in anonymous_shell.content
    assert b"Prepared projects" in anonymous_shell.content
    assert b"Saved new collections" in anonymous_shell.content
    assert b"form-action 'none'" in anonymous_shell.content
    assert "geolocation=(self)" in anonymous_shell["Permissions-Policy"]
    assert "camera=(self)" in anonymous_shell["Permissions-Policy"]
    assert "microphone=()" in anonymous_shell["Permissions-Policy"]
    csrf_cookie_setting = f'data-csrf-cookie-name="{settings.CSRF_COOKIE_NAME}"'.encode()
    assert csrf_cookie_setting in anonymous_shell.content
    assert b"csrfmiddlewaretoken" not in anonymous_shell.content
    assert b"data-vr-user" not in anonymous_shell.content
    assert b"data-scope" not in anonymous_shell.content
    assert b"data-capture-window" not in anonymous_shell.content
    assert b"data-sign-in" not in anonymous_shell.content


def test_worker_cache_resources_are_bound_to_the_public_shell_and_static_assets(client):
    shell_url = reverse("field:offline-shell")
    worker_url = reverse("field:service-worker")
    shell = client.get(shell_url, secure=True)
    worker = client.get(worker_url, secure=True)
    assert shell["Content-Type"].startswith("text/html")
    assert worker["Content-Type"].startswith("text/javascript")
    assert "Service-Worker-Allowed" not in worker  # This script stays scoped to /field/.
    config_line = worker.content.decode().split("const config = ", 1)[1].split(";\n", 1)[0]
    config = json.loads(config_line)
    assert config["launch"] == reverse("field:device")
    assert config["shell"] == shell_url
    assert config["shellDigest"] == shell[config["shellHeader"]]
    assert config["shellDigest"] == hashlib.sha256(shell.content).hexdigest()
    for asset in config["assets"]:
        parts = urlsplit(asset)
        assert not parts.netloc and not parts.scheme
        assert parts.path.startswith("/static/")
    assert "/static/js/bottle-camera.js" in config["assets"]
    assert "/static/vendor/quagga2-1.14.1/quagga.min.js" in config["assets"]
    assert "/static/js/field-offline.js" in config["assets"]
    assert "/static/js/field-handover-photo.js" in config["assets"]
    assert "/static/js/field-collection-photo.js" in config["assets"]
    assert "/static/js/field-handover-print.js" in config["assets"]
    assert "/static/js/field-carrier-handovers.js" in config["assets"]
    assert "/static/js/field-direct-handovers.js" in config["assets"]
    assert "/static/js/field-collections.js" in config["assets"]
    # Starting an unplanned collection offline needs the test picker and its own module,
    # loaded before the collection script that wires them into the shell.
    assets = config["assets"]
    assert (
        assets.index("/static/js/test-picker.js")
        < assets.index("/static/js/field-new-collections.js")
        < assets.index("/static/js/field-collections.js")
    )


@pytest.mark.parametrize("route", ["field:offline-shell", "field:service-worker"])
def test_offline_resources_are_read_only(client, route):
    url = reverse(route)
    assert client.head(url, secure=True).status_code == 200
    assert client.post(url, secure=True).status_code == 405
