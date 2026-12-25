# Mornye 2.3.7. Pin the image index so BuildKit can select the AMD64 or ARM64 image of this revision.
ARG MORNYE_IMAGE=ghcr.io/mornyeapp/mornye-python:sha-0c31287@sha256:f1f479b6d128c3497b79636ea2fbea9c5f45f62e40c3b1202e83b8ca0a9e8bfa

FROM python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS python-base

FROM python-base AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/app \
    BEETLIST_BEET_EXECUTABLE=beet

WORKDIR /app
COPY requirements.txt constraints-release.txt ./
RUN pip install --no-cache-dir -c constraints-release.txt -r requirements.txt 'beets[discogs,fetchart,lyrics]' \
    && pip check \
    && groupadd --gid 1000 beetlist \
    && useradd --uid 1000 --gid beetlist --create-home beetlist \
    && install -d -m 0700 -o 1000 -g 1000 /exchange /exchange/staging
COPY app/ ./app/

USER beetlist
CMD ["python", "app/monitor.py"]

FROM base AS smoke
COPY tests/compose_smoke.py ./tests/compose_smoke.py
COPY --chmod=755 tests/stub_downloader.py /usr/local/bin/beetlist-fixture-downloader
CMD ["python", "tests/compose_smoke.py"]

FROM base AS playlist-capture
COPY tests/compose_download_pilot.py tests/compose_playlist_pilot.py ./tests/

FROM ${MORNYE_IMAGE} AS mornye-base

FROM mornye-base AS download-pilot

USER root
COPY requirements.txt /beetlist/requirements.txt
RUN python -m venv /opt/beetlist \
    && /opt/beetlist/bin/pip install --no-cache-dir -r /beetlist/requirements.txt beets==2.14.1 \
    && install -d -m 0700 -o 1000 -g 1000 /beetlist/staged \
    && install -m 0600 -o 1000 -g 1000 /dev/null /beetlist/staged/.reconcile.lock
COPY app/ /beetlist/app/
COPY tests/compose_download_pilot.py tests/compose_playlist_pilot.py /beetlist/tests/

ENV PYTHONPATH=/beetlist/app \
    BEETLIST_BEET_EXECUTABLE=/opt/beetlist/bin/beet \
    BEETLIST_DOWNLOADER_EXECUTABLE=/beetlist/app/mornye_download.py

USER 1000:1000
ENTRYPOINT ["/usr/bin/tini", "--"]

FROM mornye-base AS downloader

USER root
RUN install -d -m 0700 -o 1000 -g 1000 /exchange /exchange/staging
COPY app/mornye_bundles.py app/mornye_download.py app/mornye_version.py app/mornye_worker.py app/provider_outcomes.py /beetlist/app/
ENV PYTHONPATH=/beetlist/app

USER 1000:1000
ENTRYPOINT ["/usr/bin/tini", "--"]

FROM python-base AS mornye-headless-wheel

WORKDIR /build
ADD --checksum=sha256:f7cd99f4f97deb72836e3eaee1a9906ec926965bdec5ff25ec5cc736688c3189 https://codeload.github.com/mornyeapp/Mornye-Python/tar.gz/0c312873c1dc470dda980d35994b861f2a57a0b5 /tmp/mornye.tar.gz
# Mornye declares pywebview for its desktop mode. Keep the rest of its dependency metadata.
RUN tar -xzf /tmp/mornye.tar.gz --strip-components=1 \
    && test "$(grep -Fxc '    "pywebview>=5.0.0",' pyproject.toml)" = 1 \
    && sed -i '/^    "pywebview>=5\.0\.0",$/d' pyproject.toml \
    && python -m pip wheel --no-deps --wheel-dir /wheels .

FROM python-base AS downloader-headless

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/beetlist/app \
    HOME=/home/mornye \
    DISPLAY=:99

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates chromium ffmpeg flac fonts-liberation nodejs procps tini xvfb \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 mornye \
    && useradd --uid 1000 --gid 1000 --create-home --home-dir /home/mornye mornye \
    && install -d -m 0700 -o 1000 -g 1000 /exchange /exchange/staging
RUN --mount=type=bind,from=mornye-headless-wheel,source=/wheels,target=/wheels \
    python -m pip install --no-cache-dir /wheels/mornye-*.whl \
    && python -m pip check
COPY app/mornye_bundles.py app/mornye_download.py app/mornye_version.py app/mornye_worker.py app/provider_outcomes.py /beetlist/app/

USER 1000:1000
ENTRYPOINT ["/usr/bin/tini", "--"]

FROM base AS dashboard
USER root
COPY requirements-dashboard.txt ./
RUN pip install --no-cache-dir -c constraints-release.txt -r requirements-dashboard.txt \
    && pip check
ENV DJANGO_SETTINGS_MODULE=dashboard_auth.settings
USER beetlist
CMD ["gunicorn", "--bind", "0.0.0.0:8766", "--threads", "8", "--worker-tmp-dir", "/tmp", "--control-socket", "/tmp/beetlist-gunicorn.ctl", "dashboard_auth.wsgi:application"]

FROM base AS runtime

# The monitor measures staged audio. The dashboard only reads the saved results.
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
USER beetlist
