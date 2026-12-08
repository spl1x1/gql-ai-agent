ARG PYTHON_VERSION=3.12
ARG PYTHON_VARIANT=slim-bookworm
FROM docker:27-cli AS docker_cli

FROM python:${PYTHON_VERSION}-${PYTHON_VARIANT}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/app \
    WORKSPACE_DIR=/workspace \
    MEMORY_DIR=/data/memory \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

COPY requirements.txt ./
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 git \
    && python -m pip install --upgrade pip \
    && python -m pip install --no-cache-dir -r requirements.txt \
    && python -m playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/*

COPY --from=docker_cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker_cli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
COPY --from=docker_cli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx

COPY main.py context.py models_config.py observability.py instructions.md ./
COPY toolsets ./toolsets

RUN mkdir -p /workspace /data/memory /app/.cache \
    && groupadd --system app \
    && useradd --system --gid app --home-dir /app --no-create-home --shell /usr/sbin/nologin app \
    && chown -R app:app /app /workspace /data/memory

USER app

EXPOSE 7932

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:7932/', timeout=3)" || exit 1

CMD ["python", "main.py", "--web", "--host", "0.0.0.0", "--port", "7932", "--workspace", "/workspace"]
