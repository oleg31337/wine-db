"""wine-db application factory.

Security posture (TLS itself is terminated by the reverse proxy):
  * strict CSP, no inline scripts, no external origins
  * HttpOnly + SameSite=Strict session cookie, double-submit CSRF
  * per-IP rate limiting, hard request body cap
  * trusted-host filtering, proxy headers honoured for the client IP
  * every response carries hardening headers; API responses are never cached
"""

from __future__ import annotations

import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp

from app.config import Settings, get_settings
from app.db import get_sessionmaker, init_db
from app.ratelimit import RateLimitMiddleware, Rule
from app.routers import auth, backup, favorites, scan, wines

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# Characters allowed in the asset version stamped onto asset URLs.
_SAFE_VERSION_RE = re.compile(r"[^A-Za-z0-9._-]")

CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    # Inline style attributes are used throughout the UI (and created at runtime
    # in JS), so 'unsafe-inline' for styles is required for the layout to render.
    # This is low-risk: style-src cannot execute script, and script-src stays
    # locked to 'self', so no injected style can run JavaScript.
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' blob: data:; "
    "media-src 'self' blob:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    # The PWA's service worker and manifest are same-origin. Both would inherit
    # from default-src/'self' anyway; declaring them makes the requirement
    # explicit so a future CSP edit cannot silently break installation.
    "worker-src 'self'; "
    "manifest-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(self), microphone=(), geolocation=(), payment=()",
    "Content-Security-Policy": CSP,
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
}


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        if request.url.path.startswith("/api/"):
            # API responses are never cached - every read goes to the server so
            # the UI always shows authoritative data after a write.
            response.headers.setdefault("Cache-Control", "no-store")
        elif request.url.path.startswith("/assets/"):
            # Assets carry Last-Modified/ETag from StaticFiles but no explicit
            # Cache-Control, which lets browsers heuristically cache them. Force
            # revalidation so a freshly rebuilt container always ships its JS -
            # otherwise a stale detail.js (with old refresh logic) could keep
            # running after a deploy. Conditional GET keeps it fast.
            response.headers["Cache-Control"] = "no-cache"
        return response


class BodySizeLimitMiddleware:
    """Reject oversized bodies before they are buffered anywhere."""

    def __init__(self, app: ASGIApp, max_bytes: int, backup_bytes: int | None = None) -> None:
        self.app = app
        self.max_bytes = max_bytes
        # The backup-restore route needs its own (larger) ceiling. This used to be
        # hardcoded to 512 MB, which silently ignored a lowered MAX_BACKUP_BYTES.
        self.backup_bytes = backup_bytes if backup_bytes is not None else max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        limit = self.backup_bytes if path.startswith("/api/backup/import") else self.max_bytes

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        declared = headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            await JSONResponse(
                {"detail": "Request body too large"},
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )(scope, receive, send)
            return

        seen = 0
        too_large = False

        async def guarded_receive():
            nonlocal seen, too_large
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    too_large = True
                    return {"type": "http.disconnect"}
            return message

        await self.app(scope, guarded_receive, send)
        if too_large:  # pragma: no cover - client already disconnected
            logger.info("rejected oversized body on %s", path)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Make sure the persistent data directory exists before anything writes
        # to it (DB file, uploads). Never destructive - init_db only creates
        # tables that are missing; it never drops data.
        Path(settings.data_dir).mkdir(parents=True, exist_ok=True)
        Path(settings.uploads_dir).mkdir(parents=True, exist_ok=True)
        init_db()
        # Provision the admin account from the environment. In production this
        # hard-fails if ADMIN_USERNAME/ADMIN_PASSWORD_HASH are missing.
        SessionLocal = get_sessionmaker()
        with SessionLocal() as db:
            from app.security import bootstrap_admin

            bootstrap_admin(db, settings, logger.info)
        if settings.environment == "production" and len(settings.secret_key) < 32:
            raise RuntimeError("SECRET_KEY must be at least 32 characters in production")
        logger.info("wine-db ready (env=%s)", settings.environment)
        yield

    app = FastAPI(
        title="wine-db",
        description="Private tasting database",
        version="1.0.0",
        lifespan=lifespan,
        # No interactive docs on an internet-exposed surface.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    # Deploy version stamped onto every static asset URL so a fresh build always
    # ships its JS/CSS. A long-lived SPA tab only loads scripts once; without
    # this, a rebuild could leave the tab running a stale asset until a manual
    # reload. APP_VERSION is set at build time (scripts/build.sh passes the git
    # SHA). "local" is the Dockerfile's ARG default, i.e. a build that never got a
    # SHA: treating it as unset and falling back to the process start time means
    # such a deploy still busts caches on every restart instead of freezing one
    # stamp forever (which silently pinned old JS in browsers).
    asset_version = settings.app_version
    if not asset_version or asset_version == "local":
        asset_version = str(int(time.time()))
    else:
        # It is interpolated into HTML attributes. It comes from the build (not
        # from a request), but an unvalidated value here is a markup-injection
        # primitive for anyone who can influence the build env, so keep it to a
        # conservative character set.
        asset_version = _SAFE_VERSION_RE.sub("", asset_version)[:64] or str(int(time.time()))

    rate_rules = [
        Rule(
            limit=settings.rate_limit_login_per_minute,
            prefixes=("/api/auth/login", "/api/auth/password"),
            methods=("POST",),
            name="auth",
        ),
        Rule(limit=settings.rate_limit_ai_per_minute, prefixes=("/api/scan/",), name="ai"),
        Rule(limit=6, window=300, prefixes=("/api/backup/",), name="backup"),
    ]
    app.add_middleware(
        RateLimitMiddleware,
        rules=rate_rules,
        default=Rule(limit=settings.rate_limit_api_per_minute, name="default"),
    )
    app.add_middleware(
        BodySizeLimitMiddleware,
        max_bytes=settings.max_upload_bytes + 512 * 1024,
        # A multipart body is slightly larger than the archive it carries.
        backup_bytes=settings.max_backup_bytes + 1024 * 1024,
    )
    if settings.trusted_host_list != ["*"]:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_host_list)
    # Registered LAST, so it is the OUTERMOST layer: Starlette wraps middleware in
    # reverse registration order, and this way the headers also cover responses
    # produced by the layers inside it (a 400 bad Host, a 413 oversized body, a
    # 429 rate-limit rejection) - not just the app's own responses.
    app.add_middleware(SecurityHeadersMiddleware)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        """Return field-level errors without echoing back raw input."""
        errors = [
            {"field": ".".join(str(p) for p in err.get("loc", [])[1:]), "message": err.get("msg", "")}
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"detail": "Validation failed", "errors": errors},
        )

    app.include_router(auth.router)
    app.include_router(wines.router)
    app.include_router(favorites.router)
    app.include_router(scan.router)
    app.include_router(backup.router)

    @app.get("/api/health", include_in_schema=False)
    @app.get("/healthz", include_in_schema=False)
    async def health() -> dict:
        """Liveness probe for docker/compose. Deliberately reveals nothing."""
        return {"status": "ok"}

    if STATIC_DIR.is_dir():
        app.mount("/assets", StaticFiles(directory=STATIC_DIR / "assets"), name="assets")

        # Build the deploy-version-stamped HTML once at startup and serve it from
        # memory. We deliberately do NOT write a temp file per request (as the
        # old mkstemp path did): the container runs a read-only rootfs with a
        # small /tmp tmpfs, and per-request files that are never deleted would
        # slowly fill it — and let a traffic flood DoS the app. In-memory is both
        # faster and leak-free.
        _index_html = re.sub(
            r'(src|href)="/assets/([^"?]+)"',
            lambda m: f'{m.group(1)}="/assets/{m.group(2)}?v=' + asset_version + '"',
            (STATIC_DIR / "index.html").read_text(encoding="utf-8"),
        ).encode("utf-8")

        @app.get("/", include_in_schema=False)
        async def index() -> Response:
            return Response(
                content=_index_html,
                media_type="text/html",
                headers={"Cache-Control": "no-store"},
            )

        @app.get("/manifest.webmanifest", include_in_schema=False)
        async def manifest() -> FileResponse:
            # Explicit media type: browsers only treat the response as a web app
            # manifest with application/manifest+json (a sniffed text/plain is
            # rejected). Revalidated rather than cached indefinitely so a changed
            # manifest is picked up on the next launch.
            return FileResponse(
                STATIC_DIR / "manifest.webmanifest",
                media_type="application/manifest+json",
                headers={"Cache-Control": "no-cache"},
            )

        @app.get("/sw.js", include_in_schema=False)
        async def service_worker() -> FileResponse:
            # Served from the root (not /assets) so the worker's default scope is
            # the whole app. `no-cache` = revalidate every time: a service worker
            # script that is cached indefinitely can never be updated, which is
            # the classic way to brick an installed PWA.
            worker = STATIC_DIR / "sw.js"
            if not worker.is_file():
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            return FileResponse(
                worker,
                media_type="text/javascript",
                headers={"Cache-Control": "no-cache"},
            )

        @app.get("/offline.html", include_in_schema=False)
        async def offline_page() -> FileResponse:
            # Offline fallback, precached by sw.js. Public like the manifest: it
            # is fetched by the worker, not by an authenticated session.
            page = STATIC_DIR / "offline.html"
            if not page.is_file():
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            return FileResponse(
                page, media_type="text/html", headers={"Cache-Control": "no-cache"}
            )

        @app.get("/favicon.ico", include_in_schema=False)
        async def favicon() -> FileResponse:
            # Browsers request /favicon.ico by default (and again after any 404),
            # independently of the <link rel="icon"> tags in the HTML. Serving it
            # here means that implicit request resolves instead of filling the
            # access log with 404s.
            icon = STATIC_DIR / "assets" / "favicon.ico"
            if not icon.is_file():
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            return FileResponse(icon)

    return app


app = create_app()
