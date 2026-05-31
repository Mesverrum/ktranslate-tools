# Multi-stage so we can pull just the docker CLI binary from the official
# docker:cli image without dragging in the whole engine.
FROM docker:cli AS docker-cli

FROM python:3.11-slim
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker-cli /usr/local/libexec/docker /usr/local/libexec/docker

# Pull-mode sidecar's only external tool is git. The generator (envsubst,
# yq, bash scripts) no longer runs here — CI renders configs and commits
# them upstream; the sidecar just consumes them.
RUN apt-get update && \
    apt-get install -y --no-install-recommends git ca-certificates && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

# Where the host's repo checkout is bind-mounted at runtime. The sidecar
# runs `git fetch && git reset --hard origin/<branch>` here on each poll,
# then signals matching pollers via docker compose.
ENV WORKSPACE=/workspace

# Container-internal listener for /healthz and /status. Not published to
# the host in examples/compose.yaml — exposed only within the docker
# network for ops visibility.
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
