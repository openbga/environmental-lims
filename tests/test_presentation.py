"""The public brochure is served without intercepting the protected workspace."""

import json
import re
from pathlib import Path
from urllib.parse import urljoin

import pytest
from django.conf import settings as django_settings

PRESENTATION = Path(django_settings.WHITENOISE_ROOT) / "about"
PUBLISHED_URL = "https://openbga.github.io/environmental-lims/"


# Closing a streamed file runs Django's connection clean-up, which may touch a connection left
# open by an earlier test, so database access is allowed although nothing here queries it.
@pytest.mark.django_db
@pytest.mark.parametrize("debug", [True, False])
def test_public_presentation_and_assets_are_served_by_whitenoise(client, settings, debug):
    settings.DEBUG = debug
    settings.SECURE_SSL_REDIRECT = False
    response = client.get("/about/")
    assert response.status_code == 200
    html = b"".join(response.streaming_content).decode()
    assert "OpenBGA Environmental LIMS" in html and "AGPL-3.0-only" in html
    assert 'href="https://bgasoft.com"' in html
    assert 'href="https://github.com/openbga/environmental-lims"' in html
    for path, content_type in (
        ("/about/assets/site.css", "text/css"),
        ("/about/assets/mark.svg", "image/svg+xml"),
        ("/about/assets/samples-1280.webp", "image/webp"),
        ("/about/assets/labs-1280.webp", "image/webp"),
        ("/about/assets/labs-390.webp", "image/webp"),
        ("/about/assets/og.png", "image/png"),
    ):
        asset = client.get(path)
        assert asset.status_code == 200
        assert asset["Content-Type"].startswith(content_type)
        asset.close()


@pytest.mark.django_db
def test_static_files_are_same_origin_only_and_cannot_be_framed(client):
    for path in ("/about/", "/about/assets/site.css"):
        response = client.get(path)
        assert response["X-Frame-Options"] == "DENY"
        assert response["X-Content-Type-Options"] == "nosniff"
        assert "Access-Control-Allow-Origin" not in response
        response.close()


def test_presentation_references_exactly_the_assets_it_ships():
    """The page is also published as a static site, where a missing file fails silently."""
    html = (PRESENTATION / "index.html").read_text()
    referenced = set(re.findall(r'(?:src|href)="(assets/[^"]+)"', html))
    for srcset in re.findall(r'srcset="([^"]+)"', html):
        referenced.update(candidate.split()[0] for candidate in srcset.split(","))
    # The link-preview image must be an absolute URL, so it points at the published copy.
    referenced.update(
        url.removeprefix(PUBLISHED_URL)
        for url in re.findall(r'property="og:image" content="([^"]+)"', html)
    )
    shipped = {
        path.relative_to(PRESENTATION).as_posix()
        for path in (PRESENTATION / "assets").iterdir()
        if path.is_file()
    }
    assert referenced == shipped


def test_structured_data_parses_and_repeats_the_visible_description():
    """Search engines read the JSON-LD block; it must parse and state what the page states.
    It carries the public Pages URL, like the canonical link, so it stays in the committed
    source (unlike the analytics snippet, which only the Pages workflow adds)."""
    html = (PRESENTATION / "index.html").read_text()
    (block,) = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    data = json.loads(block)
    (description,) = re.findall(r'<meta name="description" content="([^"]+)">', html)
    assert data["@type"] == "SoftwareApplication"
    assert data["description"] == description
    assert data["url"] == PUBLISHED_URL
    assert f'<link rel="canonical" href="{PUBLISHED_URL}">' in html
    assert data["license"] == "https://www.gnu.org/licenses/agpl-3.0.html"
    assert data["offers"] == {"@type": "Offer", "price": 0, "priceCurrency": "USD"}
    assert data["publisher"]["name"] == "BGASoft"
    assert data["operatingSystem"] and data["applicationCategory"]
    assert data["sameAs"] == ["https://github.com/openbga/environmental-lims"]
    assert "aggregateRating" not in data and "review" not in data


@pytest.mark.django_db
def test_roadmap_page_is_linked_served_and_self_consistent(client):
    """The roadmap is a second static page: it shares the presentation's assets, and its
    in-page links must resolve because a static site reports neither kind of miss."""
    home = (PRESENTATION / "index.html").read_text()
    assert 'href="roadmap/"' in home and 'href="roadmap/#built-labs"' in home
    response = client.get("/about/roadmap/")
    assert response.status_code == 200
    html = b"".join(response.streaming_content).decode()
    assert 'href="../"' in html and "AGPL-3.0-only" in html
    assets = set(re.findall(r'(?:src|href)="\.\./(assets/[^"]+)"', html))
    assert assets and all((PRESENTATION / asset).is_file() for asset in assets)
    anchors = set(re.findall(r'href="#([^"]+)"', html))
    assert anchors and anchors <= set(re.findall(r'\bid="([^"]+)"', html))
    assert 'id="built-labs"' in html and 'id="tip-built-labs"' in html
    assert "explore-multi-site" not in html
    built = html.count('id="n-built-')
    assert f"Built · {built} areas" in html


def test_presentation_served_by_deployments_loads_no_analytics():
    """Only the GitHub Pages copy counts visits; .github/workflows/pages.yml adds the tracker
    there. A deployment serves these files at /about/ and must not load it."""
    pages = list(PRESENTATION.rglob("*.html"))
    assert pages
    for page in pages:
        assert "plausible" not in page.read_text().lower(), page


@pytest.mark.parametrize("path", ["/about", "/about/index.html"])
def test_presentation_redirects_to_its_directory_url(client, path):
    response = client.get(path)
    assert response.status_code == 302
    assert urljoin(path, response["Location"]) == "/about/"


def test_public_presentation_does_not_replace_the_authenticated_workspace(client):
    for path in ("/", "/samples/", "/portal/"):
        response = client.get(path)
        assert response.status_code == 302
        assert response["Location"].startswith("/accounts/login/")
