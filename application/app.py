import logging
import os
import re
import threading
from functools import wraps

from flask import (
    Flask,
    render_template,
    request,
    jsonify,
    flash,
    redirect,
    url_for,
    session,
    current_app,
)
from flask_session import Session

from config import Config
from session_cache import SafeFileSystemCache
import awx_client
import crypto_utils
import search_jobs_store
from awx_client import AwxApiError, AwxAuthError

logging.basicConfig(level=logging.INFO)

SESSION_USERNAME_KEY = "awx_username"
SESSION_TOKEN_KEY = "awx_token_enc"
SESSION_TOKEN_URL_KEY = "awx_token_url"
SESSION_DISPLAY_NAME_KEY = "awx_display_name"
# Per-user AWX connection overrides, set at login time (see the login route)
# and persisted in the same server-side session file as everything else.
# Absent unless the user explicitly opted into overriding the deployment's
# configured defaults.
SESSION_AWX_HOST_KEY = "awx_host_override"
SESSION_AWX_VERIFY_SSL_KEY = "awx_verify_ssl_override"


def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)

    os.makedirs(app.config["SESSION_FILE_DIR"], exist_ok=True)
    os.makedirs(Config.SEARCH_JOB_DIR, exist_ok=True)

    # Use the "cachelib" session type with our own SafeFileSystemCache
    # instead of Flask-Session's built-in SESSION_TYPE="filesystem" backend
    # -- the latter is hardwired to cachelib's stock FileSystemCache, whose
    # set() has a benign but noisy TOCTOU race under concurrent requests for
    # the same session (see session_cache.py). Everything else about the
    # on-disk format/layout is unchanged, so this is a drop-in swap.
    app.config["SESSION_TYPE"] = "cachelib"
    app.config["SESSION_CACHELIB"] = SafeFileSystemCache(
        cache_dir=app.config["SESSION_FILE_DIR"],
        threshold=app.config["SESSION_FILE_THRESHOLD"],
    )
    Session(app)

    register_routes(app)
    return app


def _current_username():
    return session.get(SESSION_USERNAME_KEY)


def _awx_host():
    """The AWX host this user's session is pinned to: their per-session
    override if they set one at login, else the deployment default."""
    return session.get(SESSION_AWX_HOST_KEY) or Config.AWX_HOST


def _awx_verify_ssl():
    """Whether to verify TLS certs for this user's session: their
    per-session override if they set one at login, else the deployment
    default."""
    return session.get(SESSION_AWX_VERIFY_SSL_KEY, Config.AWX_VERIFY_SSL)


def _awx_session_from_flask_session(app):
    """
    Rebuild an authenticated requests.Session using this user's AWX auth
    token, which is stored (encrypted) in their server-side Flask session
    after logging in via AWX's /api/v2/tokens/ endpoint. Also pins the
    session to whatever AWX host / SSL-verification setting this user
    chose at login time (see the login route below).
    """
    username = session.get(SESSION_USERNAME_KEY)
    enc_token = session.get(SESSION_TOKEN_KEY)
    if not username or not enc_token:
        return None
    token = crypto_utils.decrypt(app.config["SECRET_KEY"], enc_token)
    if token is None:
        return None
    return awx_client.build_session(token, host=_awx_host(), verify_ssl=_awx_verify_ssl())


def login_required(view_func):
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        awx_session = _awx_session_from_flask_session(current_app)
        if awx_session is None:
            session.clear()
            flash("Please log in with your AWX credentials to continue.", "error")
            return redirect(url_for("login", next=request.full_path))
        return view_func(*args, awx_session=awx_session, **kwargs)

    return wrapped


def register_routes(app):
    @app.route("/healthz")
    def healthz():
        """Lightweight liveness/readiness probe target — does not call AWX, no login required."""
        return jsonify({"status": "ok"})

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "GET":
            if _awx_session_from_flask_session(app) is not None:
                return redirect(url_for("index"))
            return render_template("login.html", awx_host=Config.AWX_HOST)

        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        next_url = request.form.get("next") or url_for("index")

        # Per-user AWX connection overrides -- both optional and independent
        # of each other. "override_host" reveals/enables a custom AWX URL
        # for this login only; "skip_ssl_verify" disables TLS certificate
        # verification for this login only. Neither touches the deployment's
        # configured AWX_HOST/AWX_VERIFY_SSL defaults, and both are re-shown
        # (re-checked) on any re-render so a failed login doesn't lose them.
        override_host_enabled = request.form.get("override_host") == "on"
        host_override_raw = (request.form.get("awx_host_override") or "").strip()
        skip_ssl_verify = request.form.get("skip_ssl_verify") == "on"

        form_state = {
            "awx_host": Config.AWX_HOST,
            "username": username,
            "override_host_enabled": override_host_enabled,
            "host_override_raw": host_override_raw,
            "skip_ssl_verify": skip_ssl_verify,
        }

        if not username or not password:
            flash("Username and password are required.", "error")
            return render_template("login.html", **form_state)

        host_override = None
        if override_host_enabled:
            if not host_override_raw:
                flash("Enter an AWX URL to override, or uncheck the override option.", "error")
                return render_template("login.html", **form_state)
            if not re.match(r"^https?://", host_override_raw, re.IGNORECASE):
                flash("The AWX URL override must start with http:// or https://.", "error")
                return render_template("login.html", **form_state)
            host_override = host_override_raw

        verify_ssl_override = False if skip_ssl_verify else None

        user, error = awx_client.authenticate(
            username, password, host=host_override, verify_ssl=verify_ssl_override
        )
        if error:
            flash(error, "error")
            return render_template("login.html", **form_state)

        # Store the username and the AWX-issued token server-side only
        # (filesystem session backed by a PersistentVolume in k8s) — the
        # token is encrypted at rest and the session cookie itself only
        # ever contains an opaque session id. The plaintext password is
        # never stored or reused; only the token is used for later calls.
        session.clear()
        session.permanent = True
        session[SESSION_USERNAME_KEY] = user["username"]
        session[SESSION_TOKEN_KEY] = crypto_utils.encrypt(app.config["SECRET_KEY"], user["token"])
        if user.get("token_url"):
            session[SESSION_TOKEN_URL_KEY] = user["token_url"]
        display_name = f"{user['first_name']} {user['last_name']}".strip() or user["username"]
        session[SESSION_DISPLAY_NAME_KEY] = display_name
        # Only persist an override if the user actually asked for one --
        # absent means "use the deployment default", forever (until they
        # log in again with a different choice).
        if host_override:
            session[SESSION_AWX_HOST_KEY] = user["host"]
        if skip_ssl_verify:
            session[SESSION_AWX_VERIFY_SSL_KEY] = user["verify_ssl"]

        flash(f"Logged in as {display_name}.", "success")
        return redirect(next_url)

    @app.route("/logout", methods=["POST"])
    def logout():
        awx_session = _awx_session_from_flask_session(app)
        token_url = session.get(SESSION_TOKEN_URL_KEY)
        if awx_session is not None and token_url:
            # Best-effort: revoke the personal access token we issued at
            # login so it doesn't linger in AWX after the user logs out.
            # AWX returns `url` as a host-relative path (e.g. /api/v2/tokens/5/).
            absolute_token_url = (
                token_url if token_url.startswith("http") else _awx_host().rstrip("/") + token_url
            )
            try:
                awx_session.delete(absolute_token_url, timeout=Config.AWX_REQUEST_TIMEOUT)
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).warning("Could not revoke AWX token at %s", absolute_token_url)
        session.clear()
        flash("You have been logged out.", "success")
        return redirect(url_for("login"))

    @app.route("/")
    @login_required
    def index(awx_session):
        keys, error = [], None
        try:
            keys = awx_client.collect_keys(awx_session)
        except AwxAuthError:
            return _handle_auth_expired()
        except AwxApiError as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001
            error = f"Could not reach AWX: {exc}"
        return render_template(
            "index.html",
            keys=keys,
            error=error,
            default_days=Config.AWX_DEFAULT_SCAN_DAYS,
            current_user=session.get(SESSION_DISPLAY_NAME_KEY),
            current_awx_host=_awx_host(),
        )

    @app.route("/search")
    @login_required
    def search(awx_session):
        """Search AWX jobs live by one or more extra_var key/value pairs.

        Query params:
          key / value (repeatable)  -> filter pairs, AND'ed together
          match = exact|contains    -> comparison mode (default: contains)
          status                    -> AWX job status filter
          days                      -> lookback window in days (blank = all)

        NOTE: this endpoint runs the whole scan synchronously and is kept
        only as a no-JavaScript fallback / for the JSON API contract below.
        The normal UI flow instead uses /api/search/start + /api/search/status
        (see below) so a large lookback window can't time out an open HTTP
        request/response.
        """
        match_mode, status, days_raw, days, pairs = _parse_search_params(request.args)

        jobs, error, scanned = [], None, 0
        try:
            jobs, scanned = awx_client.search_jobs(
                awx_session, pairs, match_mode=match_mode, status=status, days=days
            )
        except AwxAuthError:
            return _handle_auth_expired()
        except AwxApiError as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001
            error = f"AWX request failed: {exc}"

        if request.headers.get("Accept") == "application/json":
            return jsonify(
                {
                    "jobs": [_job_json(j) for j in jobs],
                    "scanned": scanned,
                    "error": error,
                }
            )

        keys, keys_error = [], None
        try:
            keys = awx_client.collect_keys(awx_session, days=days)
        except AwxAuthError:
            return _handle_auth_expired()
        except Exception as exc:  # noqa: BLE001
            keys_error = f"Could not load keys: {exc}"

        return render_template(
            "index.html",
            keys=keys,
            jobs=jobs,
            scanned=scanned,
            search_pairs=pairs,
            match_mode=match_mode,
            status=status,
            days=days_raw,
            default_days=Config.AWX_DEFAULT_SCAN_DAYS,
            error=error or keys_error,
            current_user=session.get(SESSION_DISPLAY_NAME_KEY),
            current_awx_host=_awx_host(),
        )

    @app.route("/api/search/start")
    @login_required
    def api_search_start(awx_session):
        """
        Kick off a live AWX search on a background thread and return
        immediately with a job id. This is what lets a large lookback window
        (many days of AWX job history) run to completion without holding an
        HTTP request open long enough to hit a gunicorn/ingress timeout --
        the browser polls /api/search/status/<job_id> instead of waiting on
        one long request.
        """
        match_mode, status, _days_raw, days, pairs = _parse_search_params(request.args)
        username = _current_username()
        job_id = search_jobs_store.create_job(username)

        def _run_search():
            try:
                def _progress(scanned):
                    search_jobs_store.update_progress(job_id, scanned)

                jobs, scanned = awx_client.search_jobs(
                    awx_session,
                    pairs,
                    match_mode=match_mode,
                    status=status,
                    days=days,
                    progress_cb=_progress,
                )
                search_jobs_store.finish_job(job_id, [_job_json(j) for j in jobs], scanned)
            except AwxAuthError as exc:
                search_jobs_store.fail_job(job_id, str(exc), auth_expired=True)
            except AwxApiError as exc:
                search_jobs_store.fail_job(job_id, str(exc))
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).exception("Background AWX search failed")
                search_jobs_store.fail_job(job_id, f"AWX request failed: {exc}")

        threading.Thread(target=_run_search, name=f"awx-search-{job_id}", daemon=True).start()
        return jsonify({"job_id": job_id})

    @app.route("/api/search/status/<job_id>")
    @login_required
    def api_search_status(awx_session, job_id):
        """Poll the status/result of a search started via /api/search/start."""
        job = search_jobs_store.get_job(job_id, _current_username())
        if job is None:
            return jsonify({"status": "error", "error": "That search has expired or does not exist."}), 404

        if job["status"] == "error" and job.get("auth_expired"):
            session.clear()
            return jsonify({"status": "error", "error": job["error"], "auth_expired": True}), 401

        return jsonify(
            {
                "status": job["status"],
                "scanned": job["scanned"],
                "jobs": job["jobs"],
                "error": job["error"],
            }
        )

    @app.route("/api/keys")
    @login_required
    def api_keys(awx_session):
        """Live-sample recent AWX jobs and return distinct extra_var keys found."""
        days = request.args.get("days", type=int)
        try:
            return jsonify(awx_client.collect_keys(awx_session, days=days))
        except AwxAuthError as exc:
            return jsonify({"error": str(exc)}), 401
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": str(exc)}), 502

    @app.route("/api/values")
    @login_required
    def api_values(awx_session):
        """Live-sample recent AWX jobs and return distinct values for a key."""
        key = request.args.get("key", "")
        q = request.args.get("q", "")
        days = request.args.get("days", type=int)
        if not key:
            return jsonify([])
        try:
            return jsonify(awx_client.collect_values(awx_session, key, q=q, days=days))
        except AwxAuthError as exc:
            return jsonify({"error": str(exc)}), 401
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": str(exc)}), 502

    @app.errorhandler(404)
    @app.errorhandler(405)
    def not_found(_exc):
        """
        Any unrecognized/invalid URL (404), or a URL hit with an
        unsupported HTTP method (405, e.g. a stray POST/PUT against a
        GET-only route), is sent back to the search home page rather than
        showing a raw error page.
        """
        return redirect(url_for("index"))

    @app.route("/job/<int:job_id>")
    @login_required
    def job_detail(awx_session, job_id):
        try:
            job = awx_client.get_job(job_id, awx_session)
        except AwxAuthError:
            return _handle_auth_expired()
        except Exception as exc:  # noqa: BLE001
            flash(f"Could not fetch job {job_id} from AWX: {exc}", "error")
            return render_template(
                "job_detail.html", job=None, job_id=job_id, current_user=session.get(SESSION_DISPLAY_NAME_KEY)
            )
        if job is None:
            flash(f"Job {job_id} not found in AWX.", "error")
        return render_template(
            "job_detail.html",
            job=job,
            job_id=job_id,
            current_user=session.get(SESSION_DISPLAY_NAME_KEY),
            awx_host=_awx_host(),
        )


def _handle_auth_expired():
    session.clear()
    flash("Your AWX session is no longer valid. Please log in again.", "error")
    return redirect(url_for("login"))


def _parse_search_params(args):
    """Parse the shared /search + /api/search/start query params."""
    match_mode = args.get("match", "contains")
    status = args.get("status") or None
    days_raw = args.get("days", "")
    days = int(days_raw) if days_raw.strip().isdigit() else None
    pairs = [(k, v) for k, v in zip(args.getlist("key"), args.getlist("value")) if k]
    return match_mode, status, days_raw, days, pairs


def _job_json(job):
    return {
        "id": job["id"],
        "kind": job["kind"],
        "name": job["name"],
        "job_template_name": job["job_template_name"],
        "status": job["status"],
        "job_type": job["job_type"],
        "launch_type": job["launch_type"],
        "created": job["created"].isoformat() if job["created"] else None,
        "started": job["started"].isoformat() if job["started"] else None,
        "finished": job["finished"].isoformat() if job["finished"] else None,
        "extra_vars": job["extra_vars"],
    }


app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug)
