# syntax=docker/dockerfile:1
# =============================================================================
# CROS runtime image.
#
# Multi-stage: dependencies are resolved once in the builder and the resulting
# virtualenv is copied into a clean runtime layer. Build tools never ship.
#
# FFmpeg is installed here rather than at M3. It is the media backbone for
# every content type, and adding it later would force a rebuild of the base
# layer at exactly the moment the pipeline work starts.
# =============================================================================

FROM python:3.11-slim-bookworm AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        libpq-dev \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /build
COPY pyproject.toml README.md ./
COPY src/ ./src/
RUN pip install --upgrade pip && pip install .


# -----------------------------------------------------------------------------

FROM python:3.11-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PATH="/opt/venv/bin:$PATH"

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        libpq5 \
        postgresql-client \
        curl \
        tini \
    && rm -rf /var/lib/apt/lists/*

# Non-root. A container that does not need to be root should not be able to be.
RUN groupadd --gid 1000 cros \
    && useradd --uid 1000 --gid cros --create-home --shell /bin/bash cros

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY --chown=cros:cros pyproject.toml alembic.ini README.md ./
COPY --chown=cros:cros src/ ./src/
COPY --chown=cros:cros migrations/ ./migrations/
COPY --chown=cros:cros scripts/ ./scripts/
COPY --chown=cros:cros docker/entrypoint.sh /usr/local/bin/entrypoint.sh

RUN chmod +x /usr/local/bin/entrypoint.sh /app/scripts/*.sh \
    && mkdir -p /app/tmp /app/backups \
    && chown -R cros:cros /app

USER cros

# tini reaps zombies: ffmpeg subprocesses would otherwise accumulate in a
# long-lived worker until the PID table is full.
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
CMD ["api"]
