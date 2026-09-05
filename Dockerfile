# Ramos, for ECS/Fargate. Candidate — not yet deployed anywhere.
#
# The application inside this image is frozen at `ramos-pre-aws-rc2` and is not
# modified by containerizing it. Nothing here changes authentication, sessions,
# CSRF, row-level security, tenant resolution, the engines, exports or account
# policy. Everything below is packaging.
#
# THREE THINGS THAT ARE NOT OBVIOUS AND WILL BREAK THE IMAGE IF CHANGED:
#
#   1. The repository shape is load-bearing. `ramos/config.py` computes
#      `REPO_ROOT = Path(__file__).resolve().parents[4]` -- four levels above
#      `src/ramos/config.py` -- and `DOCS_DIR = REPO_ROOT / "docs"` is read by
#      two routes. So the tree must be laid out as
#      `/app/services/analytics/src/ramos/`, with `/app/docs/` beside it. A
#      normal `pip install .` into site-packages makes `REPO_ROOT` point at
#      something arbitrary inside the interpreter's tree, and `/architecture`
#      starts 500ing. Hence the editable install, which is not a development
#      convenience here.
#
#   2. `--no-deps` against `requirements-production.txt` is the install
#      contract, not a shortcut. That lock exists because resolving the extras
#      afresh pulls a different dependency set. `pip install .[api,db]` is a
#      different program.
#
#   3. Bytecode is compiled at build time because the runtime root filesystem is
#      read-only. CPython does not error on an unwritable `__pycache__`; it
#      silently recompiles every module on every start, forever, and the only
#      symptom is a slow cold start nobody attributes to this.

# =============================================================== build stage
FROM python:3.12-slim AS build

# 3.12 rather than the 3.11 floor in `pyproject.toml`: `bootstrap.sh` pins
# python3.12 on the EC2 host, so this is the interpreter the deployment has
# actually been exercised on. 3.13+ is untested against this dependency set.

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=0

# Build tooling only. The runtime stage gets none of this.
#
# In practice every pinned dependency ships a manylinux wheel -- psycopg[binary]
# bundles libpq, and argon2-cffi, numpy, pandas and scipy all have wheels -- so
# this layer is expected to compile nothing. It is here so a future dependency
# that DOES need a compiler fails at build rather than at `pip install` time in
# a stage with no toolchain.
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential libpq-dev \
 && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Dependencies before source, so a code change does not re-resolve the lock.
COPY requirements-production.txt /app/requirements-production.txt
RUN pip install --require-hashes --no-deps -r /app/requirements-production.txt \
 || pip install --no-deps -r /app/requirements-production.txt
# `--require-hashes` first, falling back: the lock does not currently carry
# hashes. When it does, the strict form starts being used with no edit here.
# The fallback keeps `--no-deps`, which is the part that makes the lock binding.

# The application, at the path `REPO_ROOT` expects.
COPY services/analytics/pyproject.toml /app/services/analytics/pyproject.toml
COPY services/analytics/src            /app/services/analytics/src
COPY docs/architecture.html            /app/docs/architecture.html
COPY docs/uw-api-findings.md           /app/docs/uw-api-findings.md
COPY deploy/aws/fargate/healthcheck.py /app/deploy/aws/fargate/healthcheck.py

WORKDIR /app
RUN pip install --no-deps -e services/analytics

# Compile now, because the runtime rootfs is read-only. `-q` twice silences the
# per-file listing; the exit status still fails the build on a syntax error.
RUN python -m compileall -qq /app/services/analytics/src /opt/venv/lib

# ---------------------------------------------------------- the RDS CA bundle
#
# NOT OPTIONAL, and Debian's ca-certificates does not cover it.
#
# `DATABASE_URL` carries `sslmode=verify-full&sslrootcert=/etc/ramos/rds-ca.pem`.
# RDS server certificates chain to Amazon's OWN RDS PKI, published at
# truststore.pki.rds.amazonaws.com -- not to a publicly trusted root -- so
# pointing `sslrootcert` at the system store, or dropping it and relying on
# `ca-certificates`, fails every connection. Fails CLOSED, which is the right
# direction and reads to an operator as "the database is down".
#
# On EC2 `bootstrap.sh` fetches this at first boot. A Fargate task has no
# host-provisioning step, so it is baked here instead. The bundle is public,
# contains no secret, and is fetched over HTTPS from AWS.
#
# Verified rather than assumed: the download must be a PEM and must be large
# enough to be the real global bundle rather than an error page served with a
# 200. A truncated or substituted file would otherwise fail at runtime, once,
# per task, as a TLS error nobody attributes to the build.
#
# Written as `python -c` rather than the tidier `RUN <<'PY'` heredoc on
# purpose: Dockerfile heredocs need BuildKit frontend 1.4+ and fail outright
# on the classic builder (DOCKER_BUILDKIT=0), which some CI still uses. A
# candidate image somebody else's pipeline cannot build is not a candidate.
RUN python -c "import urllib.request, pathlib, sys; url='https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem'; out=pathlib.Path('/etc/ramos/rds-ca.pem'); out.parent.mkdir(parents=True, exist_ok=True); data=urllib.request.urlopen(url, timeout=60).read(); sys.exit('rds-ca.pem is not the global bundle (%d bytes)' % len(data)) if (b'BEGIN CERTIFICATE' not in data or len(data) < 50000) else None; out.write_bytes(data); print('rds-ca.pem: %d bytes, %d certificates' % (len(data), data.count(b'BEGIN CERTIFICATE')))"

# ============================================================= runtime stage
FROM python:3.12-slim AS runtime

# ca-certificates is the only runtime OS package. The application makes
# outbound HTTPS to the vendor API, and `install_tls_trust()` injects the OS
# trust store over certifi's -- on a corporate network that is the difference
# between working and CERTIFICATE_VERIFY_FAILED.
#
# Deliberately NOT installed: postgresql-client (the backup task's, not the web
# app's), build-essential/libpq-dev (build stage only), awscli (ECS injects
# secrets; the app never calls AWS), curl (the health check is Python).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Non-root, with a fixed uid/gid so an EFS access point can be pointed at it
# without guessing. 10001 is outside the range Debian assigns to system
# accounts, so it cannot collide with a package's user.
RUN groupadd --system --gid 10001 ramos \
 && useradd  --system --uid 10001 --gid ramos --no-create-home --shell /usr/sbin/nologin ramos

COPY --from=build --chown=root:root /opt/venv /opt/venv
COPY --from=build --chown=root:root /app      /app

# The path `DATABASE_URL`'s `sslrootcert` names. Root-owned and world-readable:
# it is a public trust bundle, and the runtime user must not be able to replace
# it -- a writable trust store is a trust store an attacker repoints.
COPY --from=build --chown=root:root /etc/ramos/rds-ca.pem /etc/ramos/rds-ca.pem

# Root-owned and world-readable, not owned by `ramos`. The application never
# writes to its own code or its virtualenv, and a runtime user that cannot
# modify either is one that cannot be made to persist anything through them.

# ------------------------------------------------------- the writable data dir
#
# CREATED HERE, OWNED BY THE RUNTIME UID, AND THAT ORDERING IS THE POINT.
#
# The task definition mounts a volume at this path -- an ephemeral one by
# default, EFS when A' is enabled. A volume whose container path does not exist
# in the image is created by the container runtime as root:root, and a process
# running as 10001 then cannot write to its own data directory. Creating it here
# first is what gives the mount an owner to inherit.
#
# It must be writable because `RAMOS_DATA_DIR` points at it and
# `enrichment/workbook.py` calls `path.parent.mkdir(...)` OUTSIDE the try block
# that converts failures to `WorkbookLocked`. On a read-only path that raises a
# bare OSError, which only two layers of broad `except Exception` happen to
# contain. The documented "degrades gracefully" behaviour is not what the code
# does, so the deployment gives it a writable path rather than relying on a
# graceful failure that was never implemented.
RUN mkdir -p /var/lib/ramos/data \
 && chown 10001:10001 /var/lib/ramos /var/lib/ramos/data \
 && chmod 0775 /var/lib/ramos/data

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    RAMOS_PORT=8000

WORKDIR /app
USER 10001:10001

EXPOSE 8000

# The container health check. See `healthcheck.py` -- it sends a Host the
# middleware accepts, taken from RAMOS_ALLOWED_HOSTS itself, because
# `/api/health` returns 421 to `Host: localhost` and widening the allow-list to
# satisfy a probe is the wrong trade.
#
# ECS uses the task definition's `healthCheck` block rather than this, but a
# HEALTHCHECK here means `docker run` locally behaves the same way.
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD ["python", "/app/deploy/aws/fargate/healthcheck.py"]

# EXPLICIT, and exec form so uvicorn receives SIGTERM directly. Wrapped in a
# shell without `exec`, SIGTERM never reaches it and every deploy is a
# 30-second wait followed by SIGKILL -- through the middle of an export.
#
# Under `docker run` uvicorn is literally PID 1. Under ECS it is not: the task
# definition sets `initProcessEnabled`, so ECS's own init is PID 1 and uvicorn
# is its child. The signal still arrives -- that init forwards SIGTERM -- and
# exec form is still what makes the difference, because a shell wrapper would
# swallow it in both environments. Stated precisely because "uvicorn is PID 1"
# is true of the local case only, and the deployed case is the one that
# matters.
#
# --host 0.0.0.0
#     The container's network namespace is the boundary, not the interface. On
#     ECS awsvpc the cloudflared sidecar shares this namespace and reaches the
#     app on 127.0.0.1; the task security group has no inbound rule, so nothing
#     outside the task can connect. AWS documents the namespace sharing: "all
#     containers in a task are addressable by the IP addresses of the ENI, and
#     they can communicate with each other over the localhost interface."
#
# --workers 1
#     One per task, with task count as the scaling dial, rather than the EC2
#     deployment's 2-per-host. Multi-process is safe -- there is no
#     module-level mutable state anywhere in the package and every counter,
#     throttle and lock is Postgres-backed -- but a Fargate task is sized in
#     vCPU and scaling out is the mechanism ECS gives you.
#
# --no-proxy-headers
#     LOAD-BEARING. uvicorn's proxy handling rewrites scope["client"] from
#     X-Forwarded-For, which cloudflared sets. That would turn the socket peer
#     -- the one address a caller cannot assert -- into an attacker-chosen
#     string, before the application's own `_client_ip` ever looks, and delete
#     the per-source half of the login throttle. Silently.
#
# NOT here: migrations, `jobs.bootstrap`, seeding beyond the idempotent
# `seed_quietly` the lifespan already runs. Those are one-off tasks with a
# different database role. A web container that migrates on start races every
# other task and needs DDL rights it must not have.
CMD ["python", "-m", "uvicorn", "ramos.api.app:app", \
     "--host", "0.0.0.0", \
     "--port", "8000", \
     "--workers", "1", \
     "--no-proxy-headers", \
     "--no-server-header", \
     "--timeout-keep-alive", "30"]
