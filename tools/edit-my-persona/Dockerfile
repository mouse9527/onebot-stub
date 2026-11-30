FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install . && useradd --uid 10001 --create-home persona

USER 10001
WORKDIR /home/persona
# readOnlyRootFilesystem: nothing is written outside PERSONA_REPO_DIR; HOME/TMPDIR may be an emptyDir.
ENV HOME=/tmp \
    TMPDIR=/tmp \
    PERSONA_MCP_TRANSPORT=http \
    PERSONA_MCP_HOST=0.0.0.0 \
    PERSONA_MCP_PORT=8000 \
    PERSONA_REPO_DIR=/data/persona
# Bearer token comes from PERSONA_MCP_TOKEN (k8s Secret); the server refuses to start without it.
EXPOSE 8000
ENTRYPOINT ["edit-my-persona"]
