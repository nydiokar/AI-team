# syntax=docker/dockerfile:1
ARG NODE_IMAGE=node:22-bookworm-slim
ARG PYTHON_IMAGE=python:3.12-slim-bookworm

FROM ${NODE_IMAGE} AS node-runtime

FROM node-runtime AS web-build
WORKDIR /build/web
COPY deploy/agent-runtimes/package.json /opt/agent-runtimes/package.json
RUN npm install --global "pnpm@$(node -p 'require("/opt/agent-runtimes/package.json").dependencies.pnpm')"
COPY web/package.json web/pnpm-lock.yaml web/pnpm-workspace.yaml ./
RUN --mount=type=cache,id=ai-team-pnpm,target=/pnpm/store \
    pnpm config set store-dir /pnpm/store \
    && pnpm install --frozen-lockfile
COPY web/ ./
RUN pnpm build

# Python dependencies are keyed only by the project metadata and lockfile, so
# source edits reuse the dependency layer.
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv-bin

FROM ${PYTHON_IMAGE} AS python-base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    UV_NO_DEFAULT_GROUPS=1
WORKDIR /app
COPY --from=uv-bin /uv /uvx /bin/
RUN apt-get update \
    && apt-get install --no-install-recommends -y git tini \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 ai-team \
    && useradd --uid 10001 --gid ai-team --home-dir /app --shell /usr/sbin/nologin ai-team \
    && mkdir -p state logs tasks results summaries \
    && chown ai-team:ai-team /app state logs tasks results summaries

FROM python-base AS runtime
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,id=ai-team-uv,target=/root/.cache/uv \
    uv sync --locked --no-install-project --no-default-groups
COPY --chown=ai-team:ai-team pyproject.toml uv.lock __init__.py ./
COPY --chown=ai-team:ai-team docs/README.md ./docs/README.md
COPY --chown=ai-team:ai-team src/ ./src/
COPY --chown=ai-team:ai-team config/ ./config/
RUN --mount=type=cache,id=ai-team-uv,target=/root/.cache/uv \
    uv sync --locked --no-default-groups --no-editable
COPY --chown=ai-team:ai-team main.py server_main.py worker_main.py ./
COPY --chown=ai-team:ai-team scripts/ ./scripts/
COPY --chmod=755 deploy/docker-entrypoint.sh /usr/local/bin/docker-entrypoint
COPY --chown=ai-team:ai-team --from=web-build /build/web/dist ./web/dist
# Commit this image was built from, reported by /health (src/core/build_info.py).
# Declared last so a new SHA only rebuilds this metadata layer.
ARG AI_TEAM_GIT_SHA=unknown
ENV AI_TEAM_GIT_SHA=${AI_TEAM_GIT_SHA}
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint"]
CMD ["python", "main.py"]

# The controller owns Telegram. Web Push is a required runtime dependency and is
# present in both controller and worker images.
FROM runtime AS controller
RUN --mount=type=cache,id=ai-team-uv,target=/root/.cache/uv \
    uv sync --locked --no-default-groups --extra telegram --no-editable

# The controller image that may be published. claude-agent-sdk bundles a Claude Code
# binary under Anthropic's terms, and the controller never runs it. It is left out of
# the copy, not deleted later: a deleted file still ships in the earlier layer.
FROM python-base AS release-controller
COPY --from=controller --exclude=**/claude_agent_sdk/_bundled /opt/venv /opt/venv
COPY --from=controller --chown=ai-team:ai-team /app /app
COPY --from=controller /usr/local/bin/docker-entrypoint /usr/local/bin/docker-entrypoint
ARG AI_TEAM_GIT_SHA=unknown
ARG AI_TEAM_VERSION=
ENV AI_TEAM_GIT_SHA=${AI_TEAM_GIT_SHA} AI_TEAM_VERSION=${AI_TEAM_VERSION}
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint"]
CMD ["python", "main.py"]

# Optional verification image. Run with a checkout mounted at /workspace and
# --network none: loopback integration works without access to paid APIs or hosts.
# It is never selected by the production Compose targets.
FROM controller AS python-tests
RUN apt-get update \
    && apt-get install --no-install-recommends -y sqlite3 zstd jq curl universal-ctags \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=type=cache,id=ai-team-uv,target=/root/.cache/uv \
    uv sync --locked --group dev --group test --no-default-groups --extra telegram \
    && uv pip check
ENV AI_TEAM_TEST_MODE=1 AI_TEAM_BLOCK_LIVE_CLI=1 MESH_ENABLED=false HOME=/tmp/test-home
WORKDIR /workspace
ENTRYPOINT ["python", "-m", "pytest"]
CMD ["--tb=short", "-n", "2"]

FROM runtime AS worker-agents
COPY --from=node-runtime /usr/local /usr/local
# curl is agent-facing tooling (agents probe the gateway with it); the controller
# image has no use for it (healthchecks use Python).
RUN apt-get update \
    && apt-get install --no-install-recommends -y curl \
    && rm -rf /var/lib/apt/lists/*
# Coding-agent runtimes are pinned in deploy/agent-runtimes/package.json, the single
# source Dependabot updates. Do not add a version literal here: nothing would bump it.
COPY deploy/agent-runtimes/package.json /opt/agent-runtimes/package.json
# Build-time git SHA of the checkout the image was built from (image identity
# for the acceptance inventory). Optional; defaults to "unknown" for a plain
# `docker build` without the harness.
ARG AI_TEAM_GIT_SHA=unknown
ENV AI_TEAM_GIT_SHA=${AI_TEAM_GIT_SHA}
RUN npm install --global --omit=dev $(node -p \
        'Object.entries(require("/opt/agent-runtimes/package.json").dependencies).map((d) => d.join("@")).join(" ")') \
    && chown -R ai-team:ai-team /usr/local/lib/node_modules
CMD ["python", "worker_main.py"]
