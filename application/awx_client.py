"""
Client for talking to the AWX/Ansible Tower API in real time, always as the
logged-in user.

Nothing here is persisted to a database — every search/keys/values lookup
issues live HTTP requests against AWX (authenticated with that specific
user's own AWX credentials) and parses the results in memory for the
duration of that single request. There is no shared/service-account AWX
credential used anywhere in this module.
"""
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import requests
from requests.auth import HTTPBasicAuth

from config import Config

logger = logging.getLogger(__name__)

AWX_DATE_FMT_VARIANTS = ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ")


class AwxApiError(Exception):
    pass


class AwxAuthError(AwxApiError):
    """Raised when AWX rejects the supplied username/password."""


def _parse_awx_date(value):
    if not value:
        return None
    for fmt in AWX_DATE_FMT_VARIANTS:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _effective_host(host=None):
    """Resolve the AWX host to use: an explicit override, else the
    configured default. Always returned without a trailing slash."""
    return (host or Config.AWX_HOST).rstrip("/")


def _v2_url(path, host=None):
    """
    Build a URL against AWX's /api/v2/ base. Every AWX API call made after
    login (me, jobs list, job detail, etc.) goes through this v2 base --
    only the initial /api/login call is outside of /api/v2/.

    `host`, if given, overrides `Config.AWX_HOST` -- used when a user has
    opted (at login) to point this session at a different AWX instance
    than the deployment's configured default.
    """
    return _effective_host(host) + "/api/v2/" + path.lstrip("/")


def _session_host(session):
    """The AWX host a given (already-built) session is pinned to."""
    return getattr(session, "awx_host", None) or Config.AWX_HOST


def _resolve_verify(verify_ssl):
    """
    Translate a user's boolean "verify TLS?" choice into the actual value
    `requests` should receive for its `verify=` parameter.

    `requests` (via `certifi`) ignores the OS/container trust store, so
    even if a custom root CA was added to the image (see Dockerfile /
    Config.AWX_CA_BUNDLE), passing verify_ssl=True alone would still fail
    against an AWX instance whose cert chains up to that custom CA. When
    verification is wanted and a CA bundle file is configured, point
    `requests` at that file instead of just `True`. When verification is
    turned off, that always wins outright (no bundle can override "skip
    verification").
    """
    if not verify_ssl:
        return False
    return Config.AWX_CA_BUNDLE or True


def build_session(token, host=None, verify_ssl=None):
    """
    Build a requests.Session authenticated as this specific AWX user via
    their token, pinned to `host` / `verify_ssl` for every request made
    through it (falling back to the deployment's configured defaults when
    not given). This is what lets a user's per-session AWX URL / SSL
    verification override (set at login -- see app.py) apply consistently
    to every subsequent AWX API call made as them, from any pod.
    """
    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {token}"
    effective_verify = Config.AWX_VERIFY_SSL if verify_ssl is None else verify_ssl
    session.verify = _resolve_verify(effective_verify)
    session.awx_host = _effective_host(host)
    return session


def authenticate(username, password, host=None, verify_ssl=None):
    """
    Log the user in against AWX by exchanging their username/password for a
    personal access token via `POST /api/v2/tokens/` (HTTP Basic Auth on
    this one call only). AWX's `/api/login` is a browser session-login view
    that doesn't hand back a JSON token — hitting it directly here returned
    empty/cached (304) responses, so token issuance goes through the
    documented `/api/v2/tokens/` endpoint instead. The password is used only
    for this one request; every subsequent request made as this user reuses
    the issued token (never the password). Returns (user_dict, None) on
    success, where user_dict includes the AWX-issued token, or
    (None, error_message) on failure.

    `host` / `verify_ssl` let a user log into a non-default AWX instance
    and/or skip TLS certificate verification for this session, instead of
    always using the deployment's configured `AWX_HOST` / `AWX_VERIFY_SSL`.
    """
    effective_host = _effective_host(host)
    effective_verify = Config.AWX_VERIFY_SSL if verify_ssl is None else verify_ssl

    tokens_url = _v2_url("tokens/", host=effective_host)
    try:
        resp = requests.post(
            tokens_url,
            json={"description": "awx-job-search session token", "scope": "write"},
            auth=HTTPBasicAuth(username, password),
            verify=_resolve_verify(effective_verify),
            timeout=Config.AWX_REQUEST_TIMEOUT,
        )
    except requests.exceptions.RequestException as exc:
        return None, f"Could not reach AWX at {effective_host}: {exc}"

    if resp.status_code == 401:
        return None, "Invalid AWX username or password."
    if not resp.ok:
        return None, f"AWX login failed (HTTP {resp.status_code})."

    try:
        token_data = resp.json()
    except ValueError:
        return None, "Unexpected response from AWX during login."

    token = token_data.get("token")
    if not token:
        return None, "AWX did not return an auth token for these credentials."

    # Use the freshly-issued token (not the password) to look up the user's
    # own profile, so every call from here on is made purely with the token.
    session = build_session(token, host=effective_host, verify_ssl=effective_verify)
    me_url = _v2_url("me/", host=effective_host)
    try:
        me_resp = session.get(me_url, timeout=Config.AWX_REQUEST_TIMEOUT)
    except requests.exceptions.RequestException as exc:
        return None, f"Could not reach AWX at {effective_host}: {exc}"

    if me_resp.status_code == 401:
        return None, "AWX rejected the issued token."
    if not me_resp.ok:
        return None, f"AWX login failed (HTTP {me_resp.status_code})."

    try:
        results = me_resp.json().get("results", [])
    except ValueError:
        return None, "Unexpected response from AWX during login."

    if not results:
        return None, "AWX did not return a user record for these credentials."

    user = results[0]
    return {
        "username": user.get("username", username),
        "first_name": user.get("first_name", ""),
        "last_name": user.get("last_name", ""),
        "is_superuser": user.get("is_superuser", False),
        "token": token,
        "token_url": token_data.get("url"),
        "host": effective_host,
        "verify_ssl": effective_verify,
    }, None


def flatten_extra_vars(data, parent_key="", sep="."):
    """
    Flatten a (possibly nested) dict of extra_vars into dot-notated
    key/value pairs so nested vars are still searchable.

    e.g. {"app": {"name": "foo"}} -> {"app.name": "foo"}
    Lists are stored as their JSON string representation.
    """
    items = {}
    if not isinstance(data, dict):
        return items

    for key, value in data.items():
        new_key = f"{parent_key}{sep}{key}" if parent_key else str(key)
        if isinstance(value, dict):
            items.update(flatten_extra_vars(value, new_key, sep=sep))
        elif isinstance(value, list):
            items[new_key] = json.dumps(value)
        else:
            items[new_key] = "" if value is None else str(value)
    return items


def parse_extra_vars_raw(raw):
    """AWX stores extra_vars as either a JSON string or a YAML-ish string."""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        try:
            import yaml

            parsed = yaml.safe_load(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            logger.warning("Could not parse extra_vars payload: %r", str(raw)[:200])
            return {}


def _job_to_summary(job_data, kind="job"):
    parsed_vars = parse_extra_vars_raw(job_data.get("extra_vars") or "{}")
    summary_fields = job_data.get("summary_fields") or {}
    if kind == "workflow_job":
        template = summary_fields.get("workflow_job_template") or {}
    else:
        template = summary_fields.get("job_template") or {}
    return {
        "id": job_data["id"],
        "kind": kind,
        "name": job_data.get("name"),
        "job_template_name": template.get("name"),
        "status": job_data.get("status"),
        "job_type": job_data.get("job_type"),
        "launch_type": job_data.get("launch_type"),
        "created": _parse_awx_date(job_data.get("created")),
        "started": _parse_awx_date(job_data.get("started")),
        "finished": _parse_awx_date(job_data.get("finished")),
        "extra_vars_raw": json.dumps(parsed_vars, indent=2, sort_keys=True),
        "extra_vars": flatten_extra_vars(parsed_vars),
    }


def _fetch_job_detail(session, job_id, endpoint="jobs/"):
    """
    Fetch a single job's full detail. Used as a fallback for the (rare/older
    AWX) case where a listed job's `extra_vars` isn't present on the list
    response, since the detail endpoint always includes it.
    Returns the raw AWX job detail dict, or None if the job can no longer
    be read (404/403) by this user.
    """
    url = _v2_url(f"{endpoint}{job_id}/", host=_session_host(session))
    resp = session.get(url, timeout=Config.AWX_REQUEST_TIMEOUT)
    if resp.status_code == 401:
        raise AwxAuthError("AWX rejected the stored credentials. Please log in again.")
    if resp.status_code in (403, 404):
        return None
    resp.raise_for_status()
    return resp.json()


def _has_usable_extra_vars(job_data):
    """
    AWX's job *list* serializer truncates `extra_vars` down to a placeholder
    (typically "---") instead of the real payload, to keep list responses
    small -- only the job *detail* endpoint returns the actual extra_vars.
    A list entry is only "usable" as-is if it carries a real (non-placeholder)
    value; everything else (including jobs missing the key outright) needs
    an individual detail fetch to get the real extra_vars.
    """
    if "extra_vars" not in job_data:
        return False
    value = job_data.get("extra_vars")
    return value not in (None, "", "---")


def iter_jobs(session, endpoint="jobs/", kind="job", extra_params=None, max_items=None, page_size=None):
    """
    Generator that pages through GET /api/v2/<endpoint> live (as the user
    owning `session`), yielding parsed job summary dicts (with flattened
    extra_vars) until either AWX runs out of pages or max_items is reached.

    `endpoint` selects which AWX unified-job listing to page through --
    "jobs/" for regular playbook jobs or "workflow_jobs/" for workflow jobs
    -- and `kind` tags each yielded summary accordingly.

    AWX's list endpoints truncate each job's `extra_vars` down to a
    placeholder value (rather than omitting the key), so list results alone
    are not usable for real extra_vars. Any job whose list entry doesn't
    carry a genuine extra_vars value falls back to an individual
    `GET /api/v2/<endpoint><id>/` detail fetch (bounded concurrency) to get
    the real payload.
    """
    page_size = page_size or Config.AWX_PAGE_SIZE

    params = {"page_size": page_size, "order_by": "-created"}
    if extra_params:
        params.update({k: v for k, v in extra_params.items() if v not in (None, "")})

    url = _v2_url(endpoint, host=_session_host(session))
    fetched = 0

    with ThreadPoolExecutor(max_workers=Config.AWX_DETAIL_FETCH_WORKERS) as pool:
        while url:
            resp = session.get(
                url,
                params=params if "page=" not in url else None,
                timeout=Config.AWX_REQUEST_TIMEOUT,
            )
            if resp.status_code == 401:
                raise AwxAuthError("AWX rejected the stored credentials. Please log in again.")
            resp.raise_for_status()
            data = resp.json()

            page_results = data.get("results", [])
            remaining = max_items - fetched if max_items else None
            if remaining is not None:
                page_results = page_results[:remaining]

            # Only jobs whose list entry already carries real (non-truncated)
            # extra_vars can skip the detail fetch.
            needs_detail = [job_data["id"] for job_data in page_results if not _has_usable_extra_vars(job_data)]
            fetched_details = {}
            if needs_detail:
                for job_id, job_detail in zip(
                    needs_detail,
                    pool.map(lambda jid: _fetch_job_detail(session, jid, endpoint=endpoint), needs_detail),
                ):
                    if job_detail is not None:
                        fetched_details[job_id] = job_detail

            for job_data in page_results:
                if _has_usable_extra_vars(job_data):
                    job_detail = job_data
                else:
                    job_detail = fetched_details.get(job_data["id"])
                if job_detail is None:
                    continue
                yield _job_to_summary(job_detail, kind=kind)
                fetched += 1
                if max_items and fetched >= max_items:
                    return

            next_page = data.get("next")
            if not next_page:
                return
            # `next` from AWX is a relative path already containing query params
            url = next_page if next_page.startswith("http") else _session_host(session) + next_page
            params = None


# AWX unified-job listings we search across. Regular playbook jobs live at
# `jobs/`; workflow jobs (which orchestrate other jobs/templates) live at
# their own `workflow_jobs/` endpoint and are not included in `jobs/`.
JOB_ENDPOINTS = (
    {"endpoint": "jobs/", "kind": "job"},
    {"endpoint": "workflow_jobs/", "kind": "workflow_job"},
)


def iter_all_jobs(session, extra_params=None, max_items=None, page_size=None):
    """
    Page through both AWX job listings (`jobs/` and `workflow_jobs/`) live,
    yielding parsed summaries from each so search/keys/values all consider
    workflow jobs alongside regular playbook jobs. `max_items` is a shared
    budget across both endpoints (regular jobs are consumed first), matching
    the single-endpoint behavior this replaces.
    """
    fetched = 0
    for spec in JOB_ENDPOINTS:
        remaining = None if max_items is None else max(0, max_items - fetched)
        if max_items is not None and remaining == 0:
            return
        for job in iter_jobs(
            session,
            endpoint=spec["endpoint"],
            kind=spec["kind"],
            extra_params=extra_params,
            max_items=remaining,
            page_size=page_size,
        ):
            yield job
            fetched += 1


def get_job(job_id, session):
    """
    Fetch a single job's full detail live from AWX, as the given user.
    Tries the regular `jobs/` endpoint first, then falls back to
    `workflow_jobs/` since a job id may belong to either listing.
    """
    for spec in JOB_ENDPOINTS:
        url = _v2_url(f"{spec['endpoint']}{job_id}/", host=_session_host(session))
        resp = session.get(url, timeout=Config.AWX_REQUEST_TIMEOUT)
        if resp.status_code == 404:
            continue
        if resp.status_code == 401:
            raise AwxAuthError("AWX rejected the stored credentials. Please log in again.")
        resp.raise_for_status()
        return _job_to_summary(resp.json(), kind=spec["kind"])
    return None


def _since_param(days):
    if not days:
        return None
    since = datetime.utcnow() - timedelta(days=int(days))
    return since.strftime("%Y-%m-%dT%H:%M:%SZ")


def collect_keys(session, days=None, sample_size=None):
    """
    Sample recent jobs live from AWX (as the given user) and return the
    sorted set of distinct flattened extra_vars keys found — used to
    populate the search dropdown.
    """
    sample_size = sample_size or Config.AWX_KEY_SAMPLE_SIZE
    extra_params = {}
    since = _since_param(days if days is not None else Config.AWX_DEFAULT_SCAN_DAYS)
    if since:
        extra_params["created__gte"] = since

    keys = set()
    for job in iter_all_jobs(session, extra_params=extra_params, max_items=sample_size):
        keys.update(job["extra_vars"].keys())
    return sorted(keys)


def collect_values(session, key, q="", days=None, sample_size=None):
    """Sample recent jobs live (as the given user) and return distinct values seen for `key`."""
    sample_size = sample_size or Config.AWX_KEY_SAMPLE_SIZE
    extra_params = {}
    since = _since_param(days if days is not None else Config.AWX_DEFAULT_SCAN_DAYS)
    if since:
        extra_params["created__gte"] = since

    values = set()
    for job in iter_all_jobs(session, extra_params=extra_params, max_items=sample_size):
        value = job["extra_vars"].get(key)
        if value is None:
            continue
        if q and q.lower() not in value.lower():
            continue
        values.add(value)
    return sorted(values)[:50]


def search_jobs(session, pairs, match_mode="contains", status=None, days=None, max_items=None, progress_cb=None):
    """
    Live-search AWX jobs and workflow jobs (as the given user) for the given
    [(key, value), ...] extra_vars filters.

    AWX's job list endpoints support server-side filters like `status` and
    `created__gte`, which we push down to reduce how much we have to page
    through. Extra_vars matching always happens locally (against each job's
    `extra_vars`, read straight from the list response or, if missing, from
    an individual detail fetch) since AWX does not allow filtering job lists
    by extra_vars. Both `jobs/` and `workflow_jobs/` are scanned so workflow
    jobs show up in results alongside regular playbook jobs.

    AWX itself paginates jobs/workflow_jobs in pages of `page_size` (see
    `iter_jobs`), not a fixed total -- it keeps handing back a `next` link
    until every matching job has been returned, however many that is. This
    keeps following those `next` links (well past 1000 results) unless
    `max_items` is given explicitly or `Config.AWX_MAX_JOBS_SCAN` is set to
    a positive value to bound scan time.

    `progress_cb`, if given, is invoked periodically (throttled) with the
    running `scanned` count so a caller running this in a background thread
    (see app.py's /api/search/start) can report live progress to the UI
    without holding the HTTP request open for the whole scan.
    """
    if max_items is None:
        max_items = Config.AWX_MAX_JOBS_SCAN if Config.AWX_MAX_JOBS_SCAN > 0 else None
    extra_params = {}
    if status:
        extra_params["status"] = status
    since = _since_param(days if days is not None else Config.AWX_DEFAULT_SCAN_DAYS)
    if since:
        extra_params["created__gte"] = since

    # NOTE: AWX explicitly forbids filtering the jobs list by extra_vars
    # (`extra_vars__icontains` -> 403 Forbidden) since extra_vars isn't
    # part of the list *filter* fields, even though it is returned in the
    # list *response*. All extra_vars matching happens locally below.

    matches = []
    scanned = 0
    progress_every = 25
    for job in iter_all_jobs(session, extra_params=extra_params, max_items=max_items):
        scanned += 1
        if _job_matches(job, pairs, match_mode):
            matches.append(job)
        if progress_cb and scanned % progress_every == 0:
            progress_cb(scanned)
    if progress_cb:
        progress_cb(scanned)
    return matches, scanned


def _job_matches(job, pairs, match_mode):
    if not pairs:
        return True
    extra_vars = job["extra_vars"]
    for key, value in pairs:
        if not key:
            continue
        actual = extra_vars.get(key)
        if actual is None:
            return False
        if value:
            if match_mode == "exact":
                if actual != value:
                    return False
            else:
                if value.lower() not in actual.lower():
                    return False
    return True
