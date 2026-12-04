

# ------------------------------------------------ DoS / bounded-state hardening


def _limiter(limit, window=60):
    """A middleware instance with a single catch-all rule, for unit testing."""
    import app.ratelimit as rl

    rule = rl.Rule(limit=limit, window=window, name="test")
    return rl.RateLimitMiddleware(app=None, rules=[], default=rule), rule


def test_client_ip_collapses_ipv6_to_its_64():
    """One subscriber owns a whole IPv6 /64 and can bind addresses freely.

    Keying the limiter on the full address would let a single attacker mint a
    fresh bucket per request (unbounded map AND no rate limit at all), so the
    key must be the /64.
    """
    import app.ratelimit as rl

    def key(ip):
        return rl.RateLimitMiddleware._client_ip({"type": "http", "client": (ip, 1234)})

    same_subnet = [key("2001:db8:aaaa:bbbb::1"), key("2001:db8:aaaa:bbbb:ffff::9"),
                   key("2001:db8:aaaa:bbbb:1234:5678:9abc:def0")]
    assert len(set(same_subnet)) == 1, same_subnet
    assert key("2001:db8:aaaa:cccc::1") not in same_subnet
    # IPv4 stays verbatim: one address, one bucket.
    assert key("10.0.0.1") == "10.0.0.1"
    assert key("10.0.0.2") != key("10.0.0.1")


def test_client_ip_unwraps_ipv4_mapped_ipv6():
    """::ffff:a.b.c.d must not collapse every IPv4 client into one /64 bucket."""
    import app.ratelimit as rl

    def key(ip):
        return rl.RateLimitMiddleware._client_ip({"type": "http", "client": (ip, 1)})

    assert key("::ffff:203.0.113.7") == "203.0.113.7"
    assert key("::ffff:203.0.113.7") != key("::ffff:203.0.113.8")


def test_rate_limit_bucket_map_is_bounded():
    """Many distinct clients must not grow the bucket map without limit."""
    import app.ratelimit as rl

    mw, rule = _limiter(1000)
    for i in range(rl.MAX_BUCKETS + 250):
        mw._consume((f"203.0.113.{i}", "test"), rule)
    assert len(mw._state.buckets) <= rl.MAX_BUCKETS


def test_csp_declares_worker_and_manifest_sources(client):
    """The PWA needs a same-origin worker and manifest; say so explicitly so a
    later CSP edit cannot silently break installation."""
    csp = client.get("/").headers["content-security-policy"]
    assert "worker-src 'self'" in csp
    assert "manifest-src 'self'" in csp


async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b""})


def _run_body_limit(middleware, path, content_length):
    """Drive the ASGI middleware with a declared Content-Length; return status."""
    import asyncio

    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "path": path,
        "headers": [(b"content-length", str(content_length).encode())],
    }
    asyncio.run(middleware(scope, receive, send))
    return sent[0]["status"] if sent else None


def test_backup_import_body_limit_follows_settings():
    """MAX_BACKUP_BYTES must actually bound the restore upload.

    It used to be hardcoded to 512 MB, so lowering the setting did nothing.
    """
    from app.main import BodySizeLimitMiddleware

    mw = BodySizeLimitMiddleware(_ok_app, max_bytes=1_000, backup_bytes=5_000)
    assert _run_body_limit(mw, "/api/backup/import", 4_000) == 200
    assert _run_body_limit(mw, "/api/backup/import", 6_000) == 413
    assert _run_body_limit(mw, "/api/wines", 4_000) == 413
    assert _run_body_limit(mw, "/api/wines", 500) == 200


def test_asset_version_cannot_inject_markup(settings):
    """APP_VERSION is interpolated into HTML attributes.

    It is build input rather than user input, but an unvalidated value there is a
    markup-injection primitive for anyone who can influence the build, so it is
    filtered to a conservative character set.
    """
    import app.db as db_module
    from fastapi.testclient import TestClient

    from app.main import create_app

    db_module.reset_engine()
    hostile = settings.model_copy(update={"app_version": 'x"><script>alert(1)</script>'})
    try:
        with TestClient(create_app(hostile)) as c:
            html = c.get("/").text
    finally:
        db_module.reset_engine()

    assert "<script>alert(1)</script>" not in html
    assert "?v=" in html


def test_oversized_body_rejection_still_carries_security_headers(settings):
    """Middleware-generated errors must not bypass the header layer.

    SecurityHeadersMiddleware is registered last so it wraps the body-size and
    trusted-host guards; before that, a 413 came back without CSP/nosniff.
    """
    import app.db as db_module
    from fastapi.testclient import TestClient

    from app.main import create_app

    db_module.reset_engine()
    small = settings.model_copy(update={"max_upload_bytes": 1024})
    # The guard allows max_upload_bytes + 512 KB of multipart headroom.
    oversized = b"x" * (600 * 1024)
    try:
        with TestClient(create_app(small)) as c:
            resp = c.post("/api/wines", content=oversized,
                          headers={"Content-Type": "application/json"})
    finally:
        db_module.reset_engine()

    assert resp.status_code == 413
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert "content-security-policy" in resp.headers
