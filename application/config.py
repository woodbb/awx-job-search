import os
from datetime import timedelta

from dotenv import load_dotenv

load_dotenv()


class Config:
    # --- AWX connection settings ---
    # NOTE: there is intentionally no global AWX_TOKEN/AWX_USERNAME/AWX_PASSWORD
    # here. Every AWX API call is made using the auth token issued to the
    # logged-in user by AWX's /api/v2/tokens/ endpoint (see awx_client.authenticate
    # / build_session) so that each user accesses AWX as themselves, with
    # their own RBAC permissions.
    AWX_HOST = os.environ.get("AWX_HOST", "https://awx.example.com")
    AWX_VERIFY_SSL = os.environ.get("AWX_VERIFY_SSL", "true").lower() != "false"

    # Python's `requests` library (via `certifi`) ships its own bundled CA
    # certificates and does NOT consult the OS/container trust store, even
    # if custom root/intermediate CAs were added to the image via
    # `update-ca-certificates` (see Dockerfile). So adding a corporate root
    # CA to the image alone is not enough to make verified HTTPS calls to an
    # AWX instance signed by that CA succeed -- `requests` must be told
    # where to find a CA bundle that includes it.
    #
    # AWX_CA_BUNDLE points `requests` at a PEM CA bundle file to trust
    # instead of certifi's bundled one. It normally does not need to be set
    # via the ConfigMap at all -- if unset, and one of the well-known system
    # bundle paths below exists in the running container, it's used
    # automatically, so this keeps working across base image changes (e.g.
    # RHEL/UBI vs Debian/Ubuntu) without needing to update the ConfigMap.
    # `update-ca-trust`/`update-ca-certificates` (see Dockerfile) regenerate
    # that combined system bundle whenever a custom CA is added, so it
    # already includes both the public CAs and any custom ones baked into
    # the image.
    #
    # Only set AWX_CA_BUNDLE explicitly (via the ConfigMap) if you need to
    # point at a non-standard bundle path. Set AWX_CA_BUNDLE="" explicitly to
    # force the certifi default even if a system bundle is present.
    AWX_CA_BUNDLE = os.environ.get("AWX_CA_BUNDLE")
    if AWX_CA_BUNDLE is None:
        for _candidate in (
            "/etc/pki/tls/certs/ca-bundle.crt",  # RHEL / CentOS / UBI (this image)
            "/etc/ssl/certs/ca-certificates.crt",  # Debian / Ubuntu
        ):
            if os.path.isfile(_candidate):
                AWX_CA_BUNDLE = _candidate
                break
    AWX_CA_BUNDLE = AWX_CA_BUNDLE or None  # normalize "" -> None (explicit opt-out)

    AWX_REQUEST_TIMEOUT = int(os.environ.get("AWX_REQUEST_TIMEOUT", "30"))

    # How many results per page to request from AWX (max page_size AWX allows is 200)
    AWX_PAGE_SIZE = int(os.environ.get("AWX_PAGE_SIZE", "200"))

    # Optional cap on how many jobs a single /search request will page
    # through. AWX itself has no hard limit on total results -- it just
    # keeps returning a `next` link until the result set is exhausted --
    # so this only bounds scan time if an admin explicitly opts into one.
    # Default is 0 (unlimited): searches page through every matching job
    # AWX has, even past 1000, rather than silently truncating results.
    AWX_MAX_JOBS_SCAN = int(os.environ.get("AWX_MAX_JOBS_SCAN", "0"))

    # Default lookback window (days) applied to searches/key-scans unless the
    # user overrides it in the UI. Narrowing this drastically speeds up requests.
    AWX_DEFAULT_SCAN_DAYS = int(os.environ.get("AWX_DEFAULT_SCAN_DAYS", "7"))

    # How many recent jobs to sample when just building the "available keys"
    # dropdown (cheaper/faster than a full search scan).
    AWX_KEY_SAMPLE_SIZE = int(os.environ.get("AWX_KEY_SAMPLE_SIZE", "200"))

    # AWX's jobs *list* endpoint already includes `extra_vars` for each job
    # in the common case; this only covers the fallback where a listed
    # job's entry is missing it and its detail must be fetched individually.
    # This caps how many of those fallback detail lookups run in parallel
    # per page, to keep searches responsive without hammering AWX.
    AWX_DETAIL_FETCH_WORKERS = int(os.environ.get("AWX_DETAIL_FETCH_WORKERS", "8"))

    # --- Flask / session settings ---
    SECRET_KEY = os.environ.get("SECRET_KEY", "change-me")

    # Server-side sessions stored on disk (backed by a k8s PersistentVolume in
    # production) rather than in a client-readable cookie, since we store each
    # user's (encrypted) AWX credentials in the session for the duration of
    # their login.
    SESSION_TYPE = "filesystem"
    SESSION_FILE_DIR = os.environ.get("SESSION_FILE_DIR", os.path.join(os.getcwd(), ".flask_session"))
    SESSION_FILE_THRESHOLD = int(os.environ.get("SESSION_FILE_THRESHOLD", "500"))

    # Where background /api/search/start job status/results are persisted
    # (see search_jobs_store.py). This must be its own directory, separate
    # from SESSION_FILE_DIR -- Flask-Session's FileSystemCache "depends on
    # being the only user of the cache_dir" and will happily delete anything
    # else it finds there. In k8s this is a second mountPath onto the same
    # read-write-many PVC as SESSION_FILE_DIR (see manifests/base/deployment.yaml)
    # so job status survives being polled from a different pod than the one
    # that started the search.
    SEARCH_JOB_DIR = os.environ.get("SEARCH_JOB_DIR", os.path.join(os.getcwd(), ".search_jobs"))
    SESSION_PERMANENT = True
    # Idle timeout: sessions expire 30 minutes after the last request.
    PERMANENT_SESSION_LIFETIME = timedelta(minutes=int(os.environ.get("SESSION_TIMEOUT_MINUTES", "30")))
    SESSION_REFRESH_EACH_REQUEST = True
    SESSION_COOKIE_NAME = "awx_job_search_session"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    # Set SESSION_COOKIE_SECURE=false only for plain-HTTP local development.
    SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "true").lower() != "false"
