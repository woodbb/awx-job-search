"""
Persistent (PVC-backed) store for background AWX search jobs.

Long AWX searches (many days of history) can take far longer than any
reasonable HTTP request/response cycle should stay open, which is what was
causing gunicorn/ingress timeouts. Instead of blocking a single HTTP request
for the whole scan, `/api/search/start` kicks the scan off on a background
thread and returns immediately with a job id; the browser polls
`/api/search/status/<job_id>` (cheap, near-instant requests) until the scan
finishes, showing a spinner in the meantime.

Kubernetes deployments may run more than one replica/pod behind the
service, and there is no guarantee that the pod which started a search is
the same one that later serves a given `/api/search/status/<job_id>` poll --
the ingress/service load balancer can (and will) route those requests to
different pods. So this store can't just be an in-process dict; each job is
written out as a JSON file on the `awx-job-search-sessions` PVC (mounted
read-write-many by every pod), the same way Flask-Session already persists
login sessions across pods. Writes use the standard write-to-tempfile +
`os.replace` pattern (same approach cachelib's FileSystemCache uses for the
session store on this same PVC) so a poll from another pod never reads a
half-written file.

Only the pod that created a given job ever writes to its file afterwards
(the polling pods only read), so no cross-pod write locking is needed.
"""
import json
import os
import tempfile
import time
import uuid

from config import Config

# How long a finished (done/error) job's result stays available for polling
# before it's swept up, and a hard cap on how long a job can run before it's
# considered abandoned/stale.
RESULT_TTL_SECONDS = 15 * 60
MAX_JOB_AGE_SECONDS = 60 * 60


def _job_dir():
    directory = Config.SEARCH_JOB_DIR
    os.makedirs(directory, exist_ok=True)
    return directory


def _job_path(job_id):
    # job_id is always a uuid4 hex string we generate ourselves, but it
    # also arrives back from the client as a URL path segment
    # (/api/search/status/<job_id>), so guard against path traversal
    # defensively before ever joining it into a filesystem path.
    if not job_id or not all(c in "0123456789abcdefABCDEF" for c in job_id):
        return None
    return os.path.join(_job_dir(), f"{job_id}.json")


def _write_job(job_id, data):
    path = _job_path(job_id)
    if path is None:
        return
    directory = os.path.dirname(path)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp_path, path)
    except OSError:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def _read_job(job_id):
    path = _job_path(job_id)
    if path is None:
        return None
    try:
        with open(path, "r") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        # Could be mid-write on a slow/networked filesystem, or removed by
        # another pod's prune sweep between listing and reading. Treat it
        # like "not there right now" -- the next poll will retry.
        return None


def _prune():
    """Best-effort sweep of expired/abandoned job files. Any pod may run
    this; a file getting removed by one pod while another is mid-read is
    handled by `_read_job` treating a missing/unreadable file as "no job"."""
    now = time.time()
    directory = _job_dir()
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if not name.endswith(".json") or name.startswith(".tmp-"):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, "r") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        finished_at = data.get("finished_at")
        created_at = data.get("created_at", 0)
        stale = (finished_at is not None and now - finished_at > RESULT_TTL_SECONDS) or (
            now - created_at > MAX_JOB_AGE_SECONDS
        )
        if stale:
            try:
                os.remove(path)
            except OSError:
                pass


def create_job(username):
    """Register a new running search job for `username` and return its id."""
    job_id = uuid.uuid4().hex
    _prune()
    _write_job(
        job_id,
        {
            "username": username,
            "status": "running",
            "scanned": 0,
            "jobs": None,
            "error": None,
            "auth_expired": False,
            "created_at": time.time(),
            "finished_at": None,
        },
    )
    return job_id


def update_progress(job_id, scanned):
    job = _read_job(job_id)
    if job is None:
        return
    job["scanned"] = scanned
    _write_job(job_id, job)


def finish_job(job_id, jobs, scanned):
    job = _read_job(job_id) or {"created_at": time.time()}
    job.update(
        {
            "status": "done",
            "jobs": jobs,
            "scanned": scanned,
            "finished_at": time.time(),
        }
    )
    _write_job(job_id, job)


def fail_job(job_id, error, auth_expired=False):
    job = _read_job(job_id) or {"created_at": time.time()}
    job.update(
        {
            "status": "error",
            "error": error,
            "auth_expired": auth_expired,
            "finished_at": time.time(),
        }
    )
    _write_job(job_id, job)


def get_job(job_id, username):
    """Return the job dict if it exists and belongs to `username`, else None."""
    job = _read_job(job_id)
    if job is None or job.get("username") != username:
        return None
    return job
