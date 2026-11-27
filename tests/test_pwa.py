"""PWA surface: web app manifest, service worker, offline page, iOS metadata.

Everything here is checked over HTTP against the real app (via the `client`
fixture), because these are the bytes an installed home-screen app consumes.
The manifest, the worker script and the offline page must all be reachable
WITHOUT a session: the worker is fetched by the browser before - and
independently of - any login, and the offline page is by definition rendered
when the backend cannot be reached.
"""

from __future__ import annotations

import io
import json
import math
import re

from PIL import Image

# The worker is served from the root (not /assets) so its default scope covers
# the whole origin; /offline.html is what it falls back to.
PUBLIC_PWA_URLS = ["/manifest.webmanifest", "/sw.js", "/offline.html"]


def test_pwa_surfaces_are_public(client):
    for url in PUBLIC_PWA_URLS:
        resp = client.get(url)
        assert resp.status_code == 200, f"{url} -> {resp.status_code}"


def test_manifest_is_a_valid_web_app_manifest(client):
    resp = client.get("/manifest.webmanifest")
    assert resp.headers["content-type"].startswith("application/manifest+json")

    manifest = json.loads(resp.text)
    assert manifest["id"] == "/"
    assert manifest["start_url"] == "/"
    assert manifest["scope"] == "/"
    assert manifest["display"] == "standalone"
    assert manifest["orientation"] == "any"
    assert manifest["name"] and manifest["short_name"]
    assert manifest["background_color"].startswith("#")
    assert manifest["theme_color"].startswith("#")


def test_manifest_icons_exist_and_match_their_declared_size(client):
    manifest = json.loads(client.get("/manifest.webmanifest").text)
    declared = set()
    for icon in manifest["icons"]:
        resp = client.get(icon["src"])
        assert resp.status_code == 200, icon["src"]
        assert resp.headers["content-type"] == "image/png"
        with Image.open(io.BytesIO(resp.content)) as im:
            width, height = (int(n) for n in icon["sizes"].split("x"))
            assert im.size == (width, height), f"{icon['src']} is {im.size}"
        declared.add((icon["sizes"], icon.get("purpose", "any")))

    # iOS/Android install requires both sizes; the maskable variant must exist
    # as its own artwork, not a reused standard icon.
    assert ("192x192", "any") in declared
    assert ("512x512", "any") in declared
    assert ("512x512", "maskable") in declared


def test_maskable_icon_is_opaque_and_inside_the_safe_zone(client):
    """Launchers crop a maskable icon to their own shape.

    Requirements: fully opaque (no transparency anywhere) and the artwork inside
    the centred safe circle of 80% diameter, or the crop eats the glass.
    """
    resp = client.get("/assets/icon-maskable-512.png")
    assert resp.status_code == 200

    with Image.open(io.BytesIO(resp.content)) as im:
        im = im.convert("RGBA")
        alpha = im.getchannel("A").getextrema()
        lowest_alpha = alpha[0] if isinstance(alpha, tuple) else alpha
        assert lowest_alpha == 255, "maskable icon has transparency"

        width, height = im.size
        pixels = im.load()
        background = pixels[0, 0][:3]
        ink = [
            (x, y)
            for y in range(0, height, 2)
            for x in range(0, width, 2)
            if any(abs(pixels[x, y][i] - background[i]) > 6 for i in range(3))
        ]

    assert ink, "maskable icon contains no artwork"
    radius = max(math.hypot(x - width / 2, y - height / 2) for x, y in ink) / width
    assert radius < 0.4, f"artwork leaves the maskable safe zone ({radius:.0%})"


def test_service_worker_is_served_from_the_root_and_always_revalidated(client):
    resp = client.get("/sw.js")
    assert resp.status_code == 200
    # Browsers only accept a worker with a JavaScript MIME type.
    assert resp.headers["content-type"].startswith("text/javascript")
    # A worker script cached indefinitely can never be updated in the field.
    assert resp.headers["cache-control"] == "no-cache"


def test_frontend_registers_the_url_the_server_actually_serves(client):
    """The registration call in the browser bundle and the route that serves the
    worker are two separately deployed artifacts; they must agree."""
    body = client.get("/assets/app.js").text
    # Tolerate formatting: the call is chained/wrapped in the source.
    assert re.search(r'serviceWorker\s*\.\s*register\(\s*"/sw\.js"\s*\)', body), \
        "app.js does not register /sw.js"
    assert client.get("/sw.js").status_code == 200


def test_offline_page_needs_no_scripts_and_links_back_to_the_app(client):
    resp = client.get("/offline.html")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")

    body = resp.text.lower()
    # The app's CSP is script-src 'self'; an offline page must not rely on
    # JavaScript at all (it may be shown before anything is cached).
    assert "<script" not in body
    assert "<style>" in body, "styles must be inline - app.css may not be cached yet"
    assert 'href="/"' in body, "the offline page must offer a way back to the app"


def test_html_declares_the_ios_install_metadata(client):
    body = client.get("/").text
    assert 'rel="manifest" href="/manifest.webmanifest"' in body
    assert 'name="apple-mobile-web-app-capable" content="yes"' in body
    assert 'name="apple-mobile-web-app-title"' in body
    assert 'name="apple-mobile-web-app-status-bar-style"' in body
    assert 'name="theme-color"' in body
    assert 'rel="apple-touch-icon"' in body
    # Required for env(safe-area-inset-*) to report anything but 0.
    assert "viewport-fit=cover" in body


def test_apple_touch_icon_is_the_size_ios_expects(client):
    resp = client.get("/assets/apple-touch-icon.png")
    assert resp.status_code == 200
    with Image.open(io.BytesIO(resp.content)) as im:
        assert im.size == (180, 180)
