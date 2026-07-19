# AWX Job Search

A small Flask app that searches AWX / Ansible Tower jobs by `extra_vars`
key/value pairs **in real time** — every search hits the AWX API live via
`GET /api/v2/jobs/`. Nothing is cached or persisted to a local database.

## How it works

1. **Login**: every user must sign in at `/login` with their own AWX
   username/password. The app exchanges those credentials for a personal
   access token via `POST /api/v2/tokens/` (HTTP Basic Auth on that one
   call only) — no shared service account exists anywhere in this app.
   Each user's AWX-side RBAC applies to everything they see here. The
   login page defaults to the `AWX_HOST` configured for the deployment,
   but each user can optionally check a box to point their own session at
   a different AWX URL instead (e.g. a second AWX cluster) and/or check a
   box to skip TLS certificate validation for that AWX instance — both
   choices apply only to that user's session, are stored server-side
   alongside their token, and never change the deployment-wide default.
2. **Secure session**: on successful login, the AWX-issued token (never the
   password) is encrypted (Fernet, key derived from `SECRET_KEY`) and stored
   in a server-side session (`Flask-Session`, filesystem-backed) — the
   browser only ever receives an opaque session-id cookie, never the token
   or password. Every later AWX API call is made using that same token
   (`Authorization: Bearer <token>`). Sessions are idle-timed-out after
   `SESSION_TIMEOUT_MINUTES` (default 30) and refreshed on every request.
3. **Live paging**: `awx_client.iter_jobs()` pages through
   `GET /api/v2/jobs/` on demand, applying server-side AWX filters
   (`status`, `created__gte`) to narrow the result set before it's even
   downloaded — using the logged in user's own authenticated session.
   `extra_vars` is read directly from each job's list entry (AWX includes it
   there); AWX rejects attempts to *filter* the list by extra_vars with a
   403, so that matching is always done locally. On the rare listed job
   whose entry is missing `extra_vars` outright, its detail
   (`GET /api/v2/jobs/<id>/`) is fetched individually — with bounded
   concurrency (`AWX_DETAIL_FETCH_WORKERS`) — as a fallback.
4. **In-memory parsing**: each job's `extra_vars` (JSON or YAML string) is
   parsed and flattened into dot-notated keys (e.g. `app.name`) purely in
   memory, for the lifetime of that single request.
5. **Search**: `/search` accepts one or more `key`/`value` filter pairs
   (AND'ed together), a match mode (`contains` or `exact`), an AWX `status`
   filter, and a `days` lookback window. It streams jobs from AWX, matching
   each one's flattened extra_vars against your filters, and returns the
   matches — nothing is stored afterward.
6. **Keys/values dropdown**: `/api/keys` and `/api/values` sample recent
   jobs live (bounded by `AWX_KEY_SAMPLE_SIZE`/`days`) to populate the
   search UI's key dropdown and value autocomplete.
7. **Job detail**: `/job/<id>` fetches that single job directly from
   `GET /api/v2/jobs/<id>/` on each page load.

Because there's no cache, every page load and search re-queries AWX. AWX
paginates results (`AWX_PAGE_SIZE` per page) rather than capping the total,
so searches follow every `next` page link until AWX's result set is
exhausted — even past 1000 jobs. Use `AWX_DEFAULT_SCAN_DAYS` and the
`status` filter to keep requests fast on AWX instances with a lot of job
history; set `AWX_MAX_JOBS_SCAN` to a positive number only if you want to
explicitly cap how many jobs a single search will scan.

If AWX rejects a user's stored credentials mid-session (e.g. their AWX
password changed or their token/account was revoked), the app clears that
session and redirects back to `/login` with a flashed message — it never
silently falls back to a different identity.

## Setup

```bash
cd awx_job_search
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# edit .env and set AWX_HOST + SECRET_KEY (per-user credentials are entered
# at runtime via the /login page — no AWX credentials belong in .env)
```

## Run

```bash
python app.py
```

Visit http://localhost:8080, log in with your AWX username/password, then
search — every request queries AWX live, as you.

For production, run with gunicorn:
```bash
gunicorn -w 2 -b 0.0.0.0:8000 app:app
```

## Container image

Build and run with Docker — configuration comes entirely from environment
variables (no `.env` file is baked into the image):

```bash
docker build -t awx-job-search:latest .
docker run -p 8080:8080 \
  -e AWX_HOST=https://awx.example.com \
  -e SECRET_KEY=$(openssl rand -hex 16) \
  awx-job-search:latest
```

Then open the container's URL and log in with your own AWX credentials —
they're never passed as container env vars.

A `GET /healthz` endpoint (independent of AWX connectivity and independent
of login) is exposed for container health checks / k8s probes.

## Local dev with Docker

`run-dev.sh` prompts for your AWX URL and whether to skip TLS verification,
builds a `awx-job-search:dev` image if one doesn't exist, bind-mounts the
project directory into the container for live-editing, and starts the app
on the port you choose. AWX login itself happens afterward, through the web
UI at `/login`, as with any other deployment.

```bash
./run-dev.sh
```

## Kubernetes deployment

See [`manifests/README.md`](manifests/README.md) for the Kustomize `base` + `development`/
`main` overlays, including the `awx-job-search.example.com` ingress and the
`PersistentVolume`/`PersistentVolumeClaim` backing session storage.

## Environment variables

| Variable                    | Description                                                          |
|------------------------------|------------------------------------------------------------------------|
| `AWX_HOST`                  | Base URL of your AWX instance (default; users may override per-session at login) |
| `AWX_VERIFY_SSL`            | Set to `false` to skip TLS verification (self-signed certs); default, users may skip verification per-session at login |
| `AWX_CA_BUNDLE`             | Path (inside the container) to a PEM CA bundle `requests` should trust when verifying AWX's TLS cert. Needed because Python's `requests`/`certifi` ignores the OS/container trust store — a custom root CA added to the image via `update-ca-certificates` is *not* automatically trusted by `requests` without this. Defaults to `/etc/ssl/certs/ca-certificates.crt` (Debian/Ubuntu) or `/etc/pki/tls/certs/ca-bundle.crt` (RHEL/UBI) if one of those exists in the image; set to `""` to force certifi's bundled public CAs instead |
| `AWX_REQUEST_TIMEOUT`       | Per-request timeout to AWX, in seconds (default 30)                  |
| `AWX_PAGE_SIZE`             | AWX API page size per request (default 200, max "unlimited" if set to 0)                 |
| `AWX_MAX_JOBS_SCAN`         | Optional cap on jobs paged through per search request; `0` (default) = unlimited, pages through every matching job AWX has |
| `AWX_DEFAULT_SCAN_DAYS`     | Default lookback window in days (default 7); override via UI         |
| `AWX_KEY_SAMPLE_SIZE`       | Recent jobs sampled to build the keys/values dropdowns (default 200) |
| `AWX_DETAIL_FETCH_WORKERS`  | Parallel `GET /api/v2/jobs/<id>/` detail fetches per page, used only as a fallback when a listed job's entry is missing `extra_vars` (default 8) |
| `SECRET_KEY`                | Flask session secret; also used to derive the key that encrypts each user's AWX token at rest in their session. Keep it stable across restarts/replicas, or everyone is logged out when it changes. |
| `SESSION_FILE_DIR`          | Directory where filesystem-backed sessions are stored (default `./.flask_session`) — back this with a PV in k8s |
| `SESSION_FILE_THRESHOLD`    | Max number of session files kept before Flask-Session starts pruning (default 500) |
| `SESSION_TIMEOUT_MINUTES`   | Idle session timeout in minutes (default 30) — resets on every request |
| `SESSION_COOKIE_SECURE`     | Set to `false` only for local plain-HTTP dev; keep `true` behind TLS ingress |

There are **no AWX credential env vars** — every user authenticates with
their own AWX username/password via `/login` against `POST /api/v2/tokens/`,
and the AWX-issued personal access token returned from that call is the only
thing that ever lives (encrypted) in that user's own session; the password
itself is never stored. Logging out revokes that token in AWX.

## Files

- `app.py` — Flask routes (login/logout, search UI, job detail, JSON APIs) — all live AWX queries, all requiring an authenticated per-user session
- `awx_client.py` — AWX API pagination, per-user auth (`authenticate` against `/api/v2/tokens/`, `build_session` from the issued token), extra_vars parsing/flattening, live search/keys/values logic
- `config.py` — Environment-based configuration (AWX connection + Flask-Session settings)
- `crypto_utils.py` — Encrypts/decrypts the AWX token stored in each user's session, keyed off `SECRET_KEY`
- `templates/` — `base.html` (shared layout, dark-mode toggle, user menu/logout), `login.html`, `index.html` (search UI), `job_detail.html`
- `static/` — `style.css` (theme-token based design, login page, user menu), `app.js` (dynamic filter rows + autocomplete), `theme.js` (dark/light mode persistence)
- `Dockerfile`, `.dockerignore` — env-var-only container image
- `run-dev.sh` — local Docker dev launcher (AWX URL/TLS prompts only; login happens via the web UI)
- `manifests/` — Kustomize base + `development`/`main` overlays, including session-storage PV/PVC (see `k8s/README.md`)

