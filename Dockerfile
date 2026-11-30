FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install . && useradd --uid 10001 --create-home stub
COPY scenarios ./scenarios
COPY examples ./examples

USER 10001
WORKDIR /home/stub
# 8080: --control (/healthz, /images/*); 3000/3001: forward WS / HTTP API listeners from the targets file
EXPOSE 8080 3000 3001
ENTRYPOINT ["onebot-stub"]
CMD ["--help"]
