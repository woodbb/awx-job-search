# AWX Job Search — container image
#
# Configuration is provided entirely via environment variables at runtime
# (see README.md / k8s ConfigMap+Secret) — no .env file is baked into or
# expected inside this image.
FROM registry.access.redhat.com/ubi10/ubi AS base

# Optional build-time proxy (e.g. for pip install behind a corporate proxy).
# Passed via `docker build --build-arg HTTP_PROXY=... run-dev.sh` when set.
ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG http_proxy
ARG https_proxy
ARG NO_PROXY
ARG no_proxy
ENV HTTP_PROXY=${HTTP_PROXY} \
    HTTPS_PROXY=${HTTPS_PROXY} \
    http_proxy=${http_proxy} \
    https_proxy=${https_proxy} \
    NO_PROXY=${NO_PROXY} \
    no_proxy=${no_proxy}

# Prevent Python from writing .pyc files / buffering stdout, keep pip lean
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1


ENV TZ=America/Chicago

# UBI10 already ships python3 (3.12) / ca-certificates / shadow-utils by
# default -- only pip itself needs adding.
RUN dnf -y update && \
    dnf -y install python3-pip && \
    dnf clean all

# Copy Mercy certificates
#
# Unlike Debian's `update-ca-certificates` (which only recognizes files
# ending in exactly `.crt`), RHEL/UBI's `update-ca-trust` picks up every
# regular file dropped into /etc/pki/ca-trust/source/anchors/ regardless of
# its extension (.pem, .cer, .crt, etc), so no extension juggling is needed
# here -- just copy them in and re-extract the trust store.
COPY certificates/root/ /etc/pki/ca-trust/source/anchors/
RUN update-ca-trust extract


WORKDIR /app

# Install dependencies first for better layer caching
COPY application/requirements.txt .
RUN pip3 install -r requirements.txt

# Copy only the application source — no .env, no venv, no local sqlite db
COPY application/app.py .
COPY application/awx_client.py .
COPY application/config.py .
COPY application/crypto_utils.py .
COPY application/search_jobs_store.py .
COPY application/session_cache.py .

RUN mkdir -p templates
RUN mkdir -p static
COPY application/templates/* templates/
COPY application/static/* static/

# Run as a non-root user. The home directory is also made group-writable
# and owned by group 0 so the container still works if the runtime
# overrides the UID with an arbitrary one from group 0 (e.g. OpenShift's
# default "restricted" SCC) -- without this, such a UID has no matching
# /etc/passwd entry, $HOME resolves to "/" and gunicorn's control socket
# (see CMD below) fails with "Permission denied: '/.gunicorn'".
RUN useradd --create-home --uid 1000 appuser \
    && chown -R appuser:root /app /home/appuser \
    && chmod -R g=u /app /home/appuser
ENV HOME=/home/appuser
USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)" || exit 1

# Gunicorn reads no config file; all app config comes from environment
# variables injected by the container runtime (docker run -e / k8s env).
#
# gthread workers (threads within each process) give per-pod request
# concurrency. The background search-job store (search_jobs_store.py) is
# persisted to the shared PVC rather than kept in-process, so unlike an
# earlier version of this file, worker count here is no longer constrained
# to 1 -- job status is visible across worker processes *and* across pods
# when running multiple replicas behind the k8s Service.
# --timeout is bumped well above gunicorn's 30s default as a safety net --
# actual searches run on a background thread and return via cheap polling
# requests, but this still protects any slow synchronous call (login,
# /search JSON fallback, keys/values sampling) from being killed early.
#
# --no-control-socket disables gunicorn's control-socket feature (default
# path $HOME/.gunicorn/gunicorn.ctl), which this app never uses -- leaving
# it enabled is a needless failure point if $HOME isn't writable at
# whatever UID the container actually runs as (see USER/HOME setup above).
CMD ["gunicorn", "--workers", "2", "--threads", "4", "--worker-class", "gthread", \
     "--timeout", "120", "--graceful-timeout", "30", "--no-control-socket", \
     "--bind", "0.0.0.0:8080", "app:app"]
