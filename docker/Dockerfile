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
COPY pyproject.toml README.md constraints.txt ./

# No ``[llm]`` extra any more: the paid provider was deleted on 2026-10-05
# (c8d9266) and the only model is ollama, reached over httpx, which is a core
# dependency. The extra itself was removed from the package on 2026-10-22.
#
# ``[transcription]`` is in, since 2026-10-22. It was left out so that
# transcription ran on the host, "where the GPU is" - and measured that day,
# the host GPU was never used: its NVIDIA driver (442.23, CUDA 10.2) is too old
# for anything current, so the split bought nothing and cost the one thing the
# operator asked for, a montage driven end to end from the dashboard. In the
# image it runs on the CPU with int8 weights; the weights download once, into
# the ``whisper-models`` volume (see ``HF_HOME`` below and docker-compose.yml).
#
# ``constraints.txt`` holds the versions the gate last passed with. Without it
# the image resolved whatever was newest on the day it was built, which is how
# SQLAlchemy 2.1 reached the running worker before any test had run against it
# (found 2026-10-21). Constraints cap versions and add nothing.
#
# setuptools is upgraded with pip: the version bundled with the base image has
# known advisories, and it is build-stage code that runs over this project's
# own source.
# ``[vision]`` joins it: opencv-python-headless plus numpy, about 35MB, and it
# is what lets a crop follow the person speaking instead of sitting in the
# middle of the frame. ``headless`` and not plain ``opencv-python``, which
# pulls GTK and X11 into an image that will never open a window.
#
# **The dependencies are installed before the source is copied, and that is the
# whole point of the empty package below.** This layer's cache key is
# ``pyproject.toml``; the source arrives after it. Copying ``src/`` first meant
# every one-line change to a card re-resolved and re-downloaded
# opencv and numpy before the image could be rebuilt - minutes, and a few
# hundred megabytes of churn on a disk that is 97% full, to ship a changed
# string. Now a code change rebuilds only the two cheap layers under it.
RUN mkdir -p src/cros \
    && touch src/cros/__init__.py \
    && pip install --upgrade pip setuptools wheel \
    && pip install -c constraints.txt ".[vision,transcription]"

# And now the real source, installed over the placeholder without touching the
# dependency solve. ``--no-deps`` says exactly that: everything this package
# needs is already in the venv above, and if it is not, this line must fail
# rather than quietly reach for the network at build time.
COPY src/ ./src/
RUN pip install --no-deps --force-reinstall .


# -----------------------------------------------------------------------------

FROM python:3.11-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PATH="/opt/venv/bin:$PATH" \
    HF_HOME=/var/lib/cros-models

# fonts-dejavu-core is named explicitly rather than left to arrive with ffmpeg.
# Burned text needs a .ttf by path, and a transitive dependency is a path that
# can move without anything here changing - which shows up as a clip parked
# with "the configured font cannot be read" rather than as a build failure.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        fonts-dejavu-core \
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
# The face-detection weights, baked in rather than downloaded. 232KB, and the
# alternative is a worker that fetches a model on first use - which fails the
# first clip after every deploy, and fails it differently behind a proxy.
COPY --chown=cros:cros models/ ./models/
COPY --chown=cros:cros docker/entrypoint.sh /usr/local/bin/entrypoint.sh

# `/var/lib/cros` is where beat keeps its schedule and `/var/lib/cros-models`
# where the transcription weights land (HF_HOME). Both are created here
# rather than by the entrypoint so that the *named volume* mounted over it
# inherits this ownership. Docker copies an image directory's contents and its
# owner into an empty volume on first mount; a directory the container only
# makes at start-up gets a root-owned volume instead, and beat - which runs as
# `cros` - dies with `Permission denied` on its own schedule file.
RUN chmod +x /usr/local/bin/entrypoint.sh /app/scripts/*.sh \
    && mkdir -p /app/tmp /app/backups /var/lib/cros /var/lib/cros-models \
    && chown -R cros:cros /app /var/lib/cros /var/lib/cros-models

USER cros

# tini reaps zombies: ffmpeg subprocesses would otherwise accumulate in a
# long-lived worker until the PID table is full.
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
CMD ["api"]
