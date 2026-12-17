# syntax=docker/dockerfile:1
#
# relationOs — one image for every program in the package:
#   serve      the HTTP API, sole writer of the SQLite file   (default command)
#   bot        the Telegram bot, a client of the API over HTTP
#   <command>  any `relation-os` CLI command (init-config, calibrate, ...)
#
# All configuration is the mounted config.yaml (no environment variables):
#   docker run --rm relation-os init-config --docker - > config.yaml
# See compose.yaml for the server + bot deployment.

# A different base (a registry mirror, an image carrying a corporate CA) is a
# build argument; the Python minor version must be one pyproject supports.
# Bookworm, not the trixie that bare `-slim` now means: trixie's OpenSSL 3.5
# sends a post-quantum key share (a ~1.8 KB ClientHello) that some networks'
# middleboxes drop, so `pip wheel` timed out on every handshake to PyPI while
# OpenSSL 3.0 (bookworm, and most hosts) got through.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm

# ---- build: the package and every pinned dependency, as wheels ------------
FROM ${PYTHON_IMAGE} AS build
WORKDIR /src
COPY pyproject.toml README.md constraints.txt ./
COPY relation_os ./relation_os
RUN pip wheel --no-cache-dir --disable-pip-version-check \
        --wheel-dir /wheels -c constraints.txt ".[server]"

# ---- runtime: no source tree, no build tools, no network installs ---------
FROM ${PYTHON_IMAGE}
# The service account. Build with --build-arg UID=$(id -u) to make it your own
# uid, so a config.yaml you keep at mode 600 stays readable by the container.
ARG UID=10001
RUN [ "${UID}" != 0 ] || { echo "UID=0 would run the service as root;" \
        "keep the default and chown config.yaml to 10001 instead" >&2; exit 1; } \
 && useradd --system --uid "${UID}" --user-group --no-create-home \
        --home-dir /data relation \
 && mkdir -p /data /config \
 && chown relation:relation /data
RUN --mount=type=bind,from=build,source=/wheels,target=/wheels \
    pip install --no-cache-dir --disable-pip-version-check --no-index \
        --find-links /wheels "relation-os[server]"
# Interpreter setting, not app config: the bot logs with print(), which a
# container's non-TTY stdout would otherwise hold back from `docker logs`.
ENV PYTHONUNBUFFERED=1
USER relation
WORKDIR /data
# The database (db.path) and photos (db.media_dir) — `init-config --docker`
# points both here. Back this volume up; it is the user's whole graph.
VOLUME ["/data"]
EXPOSE 8321
ENTRYPOINT ["relation-os"]
CMD ["serve", "--config", "/config/config.yaml"]
