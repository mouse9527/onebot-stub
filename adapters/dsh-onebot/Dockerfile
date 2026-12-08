# dsh PoC runtime image: dsh-onebot bridge + the dsh runtime it drives.
#
# The dsh runtime comes from the official Python runtime wheel (deepseek-harness-runtime-bin), which
# packages the normal `dsh` CLI and its closed Node dependency tree as one native executable, so no
# system Node.js is needed. Its version is pinned exactly through deepseek-harness-sdk==0.2.3a3
# (pyproject.toml) -> runtime 0.2.3a3 = tag dsh-v0.2.3-alpha.3 (841f76d).
#
# Runs as uid 10001 and works with readOnlyRootFilesystem: the only writable paths are
# $DSH_HOME=/data (persistent volume) and /tmp (emptyDir).
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install . \
 && python -c "import deepseek_harness_runtime as r; print('dsh runtime:', r.bundled_runtime_path())" \
 && useradd --uid 10001 --home-dir /tmp --no-create-home --shell /usr/sbin/nologin dsh \
 && rm -rf /src

ENV DSH_HOME=/data \
    DSH_WORKSPACE=/data/workspace \
    DSH_TELEMETRY_DISABLED=1 \
    DSH_PRIMARY_RUNTIME= \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/.cache \
    TZ=Asia/Shanghai \
    ONEBOT_LISTEN=0.0.0.0:6700

USER 10001:10001
WORKDIR /tmp
VOLUME ["/data"]
# 6700: OneBot v11 reverse WebSocket (/onebot/v11/ws) + /livez + /readyz
EXPOSE 6700
ENTRYPOINT ["dsh-onebot"]
