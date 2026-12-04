# wine-db

A self-hosted, private database of wines you've tasted. Scan a bottle's label
with your phone camera, let a local vision model read it, and the app fills in
the card for you. Rate, comment, group into favorites, and search your cellar —
all behind a reverse proxy on your own hardware.

- **Private & local-first** — your data stays on your server; AI runs via any
  OpenAI-compatible endpoint (e.g. Ollama locally, or a cloud provider such as DeepSeek).
- **Label scanning** — front *and* back label OCR and web
  enrichment, merged into one card.
- **Secure** — Argon2id passwords, HttpOnlyJWT cookies, CSRF protection,
  per-IP rate limiting, safe image re-encoding (EXIF stripped), strict CSP.
- **Admin-gated management** — no public sign-up; one admin (seeded from env)
  creates users and manages backups.
- **Resilient** — never destroys the database on restart; host-mounted `./data`.

---

## Quick start (Docker)

```bash
cp .env.example .env
# Generate the two secrets and paste them into .env:
openssl rand -base64 48      # -> SECRET_KEY
openssl rand -base64 24      # -> POSTGRES_PASSWORD
# Create the admin password hash and paste it into .env:
python -m app.tools.admin_hash "your-admin-password"   # -> ADMIN_PASSWORD_HASH
# Build & run (the build script stamps the deploy with the git SHA so browsers
# fetch fresh JS after each update):
./scripts/build.sh
docker compose up -d
```

The app serves on `0.0.0.0:8080` inside the container. Put it behind a reverse
proxy (nginx/Caddy) that terminates TLS — the app speaks plain HTTP and relies
on the proxy for HTTPS, `client_max_body_size`/`max_body_size`, and
authentication offload (none here; auth is app-level).

> **Web cam note:** `getUserMedia` only works on a *secure origin* (HTTPS, or
> `localhost`/`127.0.0.1`). Over a plain-HTTP LAN address the live camera is
> disabled — use **"Select photo"** (the OS camera picker) instead, which
> still works.

Open the app through your HTTPS URL, sign in as the admin, and create user
accounts from the **Data** tab.

---

## Podman

The stack is plain Compose and runs rootless on Podman; nothing depends on
Docker. Two host prerequisites:

```bash
podman compose version                      # a Compose-spec provider (docker-compose v2+ recommended)
systemctl --user enable --now podman.socket  # compose talks to the Podman API socket, not the CLI
```

Build and run:

```bash
COMPOSE="podman compose" ./scripts/build.sh
podman compose up -d
```

On an SELinux-enforcing host (Fedora/RHEL) add the overlay so the bind mounts
receive a private label — without it the containers cannot write `/data` or
`./pgdata` even though the file modes look right:

```bash
podman compose -f docker-compose.yml -f compose.podman.yml up -d
```

Notes:

- **Healthchecks need a systemd user session.** `depends_on: service_healthy` is
  implemented as a systemd transient timer, so run Podman from a real login
  session, or enable lingering (`loginctl enable-linger "$USER"`). Where the
  healthcheck exec cannot run, start the app once the database answers:
  `podman start <project>-app-1`.
- **Rootless ownership.** Files under `./data` and `./pgdata` are written by the
  container user (uid 10001) and appear on the host as a subuid from
  `/etc/subuid`, not as your login user. Remap them with
  `podman unshare chown -R 10001:10001 ./data` if you need to edit them directly.
- **Surviving reboots.** `restart: unless-stopped` covers crashes, not host
  reboots. For boot-time startup use a Quadlet unit in
  `~/.config/containers/systemd/`, or `systemctl --user enable podman-restart`.

---

## Configuration

All backend configuration lives in `.env` (see `.env.example`). The web
interface never sees or sets any of it. Highlights:

| Setting | Purpose |
| --- | --- |
| `SECRET_KEY` | Signs session cookies (≥32 chars). |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD_HASH` | Seeds the only admin account. Production refuses to boot without them. |
| `VISION_MODEL` / `VISION_BASE_URL` | Vision model that reads labels (OpenAI-compatible; also covers Ollama's `/v1` shim — point at the host, e.g. `http://192.168.1.222:11434`). |
| `VISION_API_KEY` | Optional API key for the vision endpoint (not needed for local Ollama). |
| `SUMMARY_MODEL` / `SUMMARY_BASE_URL` | Summariser for web-search results (OpenAI-compatible). Can differ from the vision provider; reuses `VISION_BASE_URL` when empty. |
| `SUMMARY_API_KEY` | Optional API key for the summary endpoint. |
| `TEXT_MODEL` | Optional text-only model for "from knowledge" hints (defaults to `VISION_MODEL`). |
### Web search & enrichment
Internet lookups run a general web search and, if that returns nothing (DuckDuckGo's
unauthenticated HTML endpoint is increasingly gated by an anti-bot challenge),
fall back to **Wikipedia's keyless API** for real encyclopedic wine facts. A
`WEB_SEARCH_PROVIDER=searxng` + `SEARXNG_BASE_URL` setup uses your own instance
instead. Set `WEB_SEARCH_ENABLED=false` to disable web enrichment entirely. A
`site:saq.com` scoped query is also attempted, but SAQ has no public API, so it
only contributes when the primary engine is reachable.

| `WEB_SEARCH_ENABLED` | Enriches wines with web data (DuckDuckGo → Wikipedia fallback, or SearXNG). |
| `WEB_SEARCH_PROVIDER` | `duckduckgo` (default) or `searxng`. |
| `SEARXNG_BASE_URL` | Your self-hosted SearXNG instance (used when provider is `searxng`). |
| `MAX_UPLOAD_BYTES` | Photo ceiling (default 8 MiB). |
| `DATA_DIR` / `PG_DATA_DIR` | Host folders for app state and the database — **back these up**. |

Generate the admin hash with:

```bash
python -m app.tools.admin_hash "your-admin-password"
```

---

## Scanning a bottle

1. Tap **Scan** — the camera starts **automatically** when your browser supports
   it (secure context). If it can't open, the camera window explains why and
   points you to **"Choose a photo"** instead. Point the camera at the **front
   label** (or choose a photo).
2. The app resizes the photo in your browser, sends it to the vision model, and
   pre-fills the card with what it read.
3. After the front label is read, a *"Scan the back label"* button is offered.
   The back label usually carries the region, grape, alcohol and sugar that the
   front omits. Scanning it **merges** its data into the *same* card (front
   data is never lost) — it does not start over. The camera restarts
   automatically for the back label.
4. Review the merged card, fill anything missing, and **Save wine** — the card
   closes and you land back on **Browse** with the refreshed list.

Prefer to add a wine without the camera? On the **Add Wine** page, choose
**"+ Add manually"** — the new card offers **"Select photo"** so you can pick a
label image from your device; it runs through the same AI reading path.

The raw back-label text is stored with the wine as provenance; the structured
facts (grape, region, country, alcohol, sugar) are merged into the fields.

- **Structure gauges (Acidity, Sweetness, Body, Mouthfeel, Wood/Oak)** use a
  simple **0–3 scale**, shown as little progress bars on the card. `0` means
  *"no such taste"* (e.g. a dry, unoaked wine); leave it blank to mark the
  trait as *not assessed*. The scan pipeline tries to fill these from the label
  **and from a web search** — if the web summariser describes the wine as
  *"full-bodied"* or *"oaked"*, those words are mapped onto the 0–3 scale
  automatically. You can always adjust them on the card.

### Front label is the wine photo
When you scan the **front and back** labels, only the **front** label photo is
saved as the wine's picture. The back label is read for its text (region,
grape, alcohol, sugar) and merged into the card, but its image is never stored
as the wine photo.

### Web search includes SAQ and Vivino
Alongside the general web search, **`site:saq.com`** and **`site:vivino.com`**
scoped queries are also sent (run **in parallel** so they don't add latency).
SAQ and Vivino are large wine catalogues, so their product pages are
considered when the engine supports site-scoping. Neither has a public API, so
if the primary engine (DuckDuckGo/SearXNG) is unavailable, those queries simply
contribute nothing and the general Wikipedia fallback still enriches the wine.

### How images are handled

- **One canonical format & resolution.** *Every* image that enters the system —
  uploaded from a phone, pasted, or fetched from a web page — is re-encoded
  through Pillow to **JPEG** at a single maximum resolution per role:
    - **AI copy** (≤1600px) is sent to the vision model for accurate label OCR.
    - **Stored copy** (≤800px) is persisted and shown in the ~260px detail
      frame and the 62×82 mini-card.
  Because both copies are always JPEG, **all images stored in the database
  share the same format and the same maximum resolution**, regardless of whether
  they arrived as JPEG, PNG, WebP, AVIF, GIF, BMP, TIFF, HEIC, ICO, or MPO.
  Alpha/transparency is flattened and EXIF is stripped on the way through.
- **In the browser:** photos — label scans *and* manual uploads on the wine
  card — are downscaled (≤1600px JPEG) *before* upload so they clear the
  reverse proxy's request-body limit and upload fast. (If the browser can't
  resize, the original is sent, so the proxy limit below is your safety net.)
- **Sent to the AI:** the high-resolution JPEG copy above.
- **Stored on disk:** the smaller display copy. All images are re-encoded
  through Pillow, which rejects non-image payloads (SVG/HTML/polyglots).

---

## Accounts & permissions

- There is **no public registration**. The admin is the only account that can
  create/remove users and manage database import/export.
- **Non-admin users** can add wines, rate, comment, and manage favorites, and
  change their *own* password (gear ⚙ → *Change password*). They do **not** get
  the Data/backup/user-management screens.
- **Display name** — every user can set an optional display name shown next to
  their ratings and comments and in the user list. Admins edit it on the **Data**
  tab (*Account* card → *Display name*); non-admins use gear ⚙ → *Change display
  name*. Leaving it blank falls back to the username.
- **Admins** can reset any user's password from the user list (invalidates that
  user's existing sessions) and export/import the whole database as a ZIP.
- New accounts are **not** forced to change the initial password.

---

## Backup & restore

Admin → **Data** tab → **Export** downloads a ZIP (wines, ratings, comments,
photos, users). **Import** can *replace* or *merge* into the current database.
Backups are admin-only.

---

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt requirements-dev.txt
pytest                 # or: scripts/run_tests.sh  (CI-parity, isolated per file)
```

The backend is FastAPI + SQLAlchemy (SQLite for dev, Postgres in Docker).
Frontend is vanilla JS under `static/` (no build step). Run the dev server with
`uvicorn app.main:app --reload` (set `ENVIRONMENT=development` and a dev
`SECRET_KEY`/`ADMIN_PASSWORD_HASH`, or let it auto-generate).

---

## Deploy notes

- Terminate TLS at the reverse proxy; the app expects plain HTTP behind it.
  `deploy/nginx-wine-db.conf` is a hardened sample: spoof-proof
  `X-Forwarded-For`, rate-limit zones for login/password and the AI endpoints,
  an ACME `/.well-known/acme-challenge/` location (without it renewals fail
  silently), TLS session/cipher hygiene, slowloris timeouts, a per-client
  connection cap, `444`/`ssl_reject_handshake` drops for names the box does not
  serve, and no duplicate security headers (the app owns the CSP).
- **Set `TRUSTED_HOSTS` to your public hostname** in an exposed deployment. It is
  a second line of defence: with `*` the app answers any `Host:` header, so a
  misconfigured (or replaced) proxy would forward host-confusion traffic to it.
  With the hostname set the app answers `421` to anything else.
- Raise the proxy body limit to comfortably exceed `MAX_UPLOAD_BYTES`
  (e.g. nginx `client_max_body_size 12m;` or Caddy `max_body_size 12M`) — the
  app already shrinks photos client-side, but the limit is a safety net. The
  backup-restore route needs `MAX_BACKUP_BYTES` on its own location only.
- `data/` and `pgdata/` are host state — never commit them (see `.gitignore`).
  Back them up regularly.
- The container runs as a non-root user with a read-only root filesystem,
  dropped capabilities, and bind-mounted `./data` + `./pgdata`.

---

## Install as an app (PWA)

The web UI is a proper PWA: it can be added to a phone's home screen and then
runs full-screen, without browser chrome.

**iPhone / iPad (Safari — must be Safari, not Chrome or Firefox):**
1. Open the app's HTTPS URL.
2. Tap the **Share** button (square with an up arrow).
3. **Add to Home Screen** → **Add**.
4. Launch it from the new 🍷 icon.

**Android (Chrome):** menu → **Install app** / **Add to Home screen**.
**Desktop (Chrome/Edge):** the install icon at the right of the address bar.

Everything the app needs is served by the app itself — there is **no extra
reverse-proxy configuration, no build step and no new dependency**:

| URL | Served by | Notes |
|---|---|---|
| `/manifest.webmanifest` | `app/main.py` → `static/manifest.webmanifest` | `application/manifest+json`, `Cache-Control: no-cache` |
| `/sw.js` | `app/main.py` → `static/sw.js` | at the ROOT so its scope is `/`; `no-cache` so updates land |
| `/offline.html` | `app/main.py` → `static/offline.html` | precached by the worker |
| `/assets/icon-192.png`, `/assets/icon-512.png`, `/assets/icon-maskable-512.png`, `/assets/apple-touch-icon.png` | the `/assets` static mount | generated by `scripts/make_icons.py` |

All four are public (no session) — the browser fetches them before, and
independently of, any login.

### What the service worker caches (and what it refuses to)

- **Navigations (`/`) — network first.** HTML is never cached: the document always
  comes from the server, so a deploy can never be masked by a stale shell. If the
  origin can't be reached (offline, server down, or no answer within 8 s) the
  worker returns `offline.html`.
- **`/assets/*` — network first, cache only as an offline fallback.** Every load
  revalidates the asset (a conditional GET; typically a bodyless `304`), so an
  edit or deploy shows up on the *next page load* instead of whenever a cache
  entry happens to expire. This deliberately trades a little speed for freshness —
  it is the same guarantee the server's `Cache-Control: no-cache` asks for. (It
  was cache-first briefly; that silently kept serving old JS/CSS whenever the
  `?v=` stamp didn't change, which is the classic "my change isn't showing up"
  trap.)
- **`/api/*` — not intercepted at all.** Authenticated JSON is never cached,
  replayed or served from a previous session; the worker stays out of the path
  of logins, CSRF-protected writes and the `no-store` API responses.
- **Third-party origins — untouched.** The app loads no external resources.
- Cache names are versioned (`wine-db-static-v2`); old versions are deleted on
  activation and the asset cache is capped at 80 entries (oldest evicted first).

### Making a change appear

Both layers are automatic — there is nothing to click or clear:

1. **The HTML is never cached**, so every launch fetches the current document.
2. **Every asset link carries `?v=<deploy version>`** (`app/main.py` `index()`):
   `scripts/build.sh` stamps the git SHA, and a build with no SHA (plain
   `docker compose build`, APP_VERSION=`local`) falls back to the **process start
   time**, so restarting the container also changes every URL.
3. **The worker revalidates assets**, and `app.js` calls
   `registration.update()` on every boot so a new `sw.js` is picked up without
   waiting for the browser's 24 h update check.

Because a `?v=` change also means the asset is a cache miss, even a hard `?v=`
reuse still gets fresh bytes from the revalidation. If you *do* need to force a
client to drop everything, removing the home-screen icon and re-adding it clears
the installed app's storage.

**Bump `VERSION` in `static/sw.js`** when you change its caching logic or
`static/offline.html` — that is what refreshes the precached offline page. Asset
changes need nothing: their URLs are already version-stamped.

### Sessions in an installed app

Nothing changes. Sessions are stateless JWT cookies (`HttpOnly`, `SameSite=Strict`)
and iOS shares its cookie store with a home-screen app, so the session survives
quitting and relaunching. Logout/session expiry behave exactly as in a tab, and
the offline page deliberately does **not** resurrect a logged-out session (no HTML
or API response is cached). No tokens are stored in `localStorage`.

### Web Push (not implemented — future work)

Deliberately absent: no subscriptions, no VAPID keys, no permissions prompts. The
current design does not block it; adding it needs:

1. `push` and `pushsubscriptionchange` listeners in `static/sw.js` (the worker
   already exists, so no new file).
2. A subscriptions table + endpoints (`POST /api/push/subscribe`, delete on
   logout) and a sender using a VAPID keypair
   (`pip install pywebpush` → one new dependency).
3. `VAPID_PUBLIC_KEY`/`VAPID_PRIVATE_KEY` in `.env` + the `.env.example` and
   compose `environment:` mapping.
4. **CSP**: add the push endpoint to `connect-src` in `app/main.py` (currently
   `'self'` only).
5. iOS 16.4+ only supports Web Push for apps **added to the Home Screen**, and
   only after a user gesture requests permission.

### Rolling the PWA layer back

Delete `static/sw.js` and `static/offline.html`, revert the `/sw.js` and
`/offline.html` routes in `app/main.py`, and drop the `<link rel="manifest">` +
`apple-*` meta tags from `static/index.html`. The app falls back to exactly its
previous behaviour (the `manifest.webmanifest`, icons and safe-area CSS are inert
without the worker). A browser that already installed the old worker keeps it
until it next fetches `/sw.js` (a 404 unregisters it on the following visit);
users can clear it instantly by removing the home-screen icon.

---

## Security model

- Passwords hashed with **Argon2id**; sessions are JWT in HttpOnly,
  SameSite cookies; CSRF tokens on every state-changing request.
- Per-IP rate limiting on login, API, and AI endpoints.
- Uploaded images are validated and re-encoded server-side (EXIF stripped,
  non-images rejected, polyglot/SVG blocked, path traversal refused).
- `ENVIRONMENT=production` refuses to boot with a placeholder `SECRET_KEY` or
  missing admin credentials.
