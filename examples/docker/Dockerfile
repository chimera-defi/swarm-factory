# Minimal image for the local container sandbox provider (src/swarm/boxes/providers/docker.py).
# Build: docker build -t swarm-sandbox:latest -f examples/docker/Dockerfile examples/docker
FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    UV_LINK_MODE=copy \
    UV_CACHE_DIR=/opt/sandbox/.cache/uv \
    PATH=/opt/sandbox/.local/bin:/usr/local/bin:$PATH

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --home-dir /opt/sandbox --uid 1000 --shell /bin/bash sandbox

COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /uvx /usr/local/bin/

RUN mkdir -p /workspace /tmp \
    && chown sandbox:sandbox /workspace \
    && chmod 1777 /tmp

USER sandbox
WORKDIR /workspace

CMD ["sleep", "infinity"]
