FROM node:22.21.0-bookworm-slim@sha256:f9f7f95dcf1f007b007c4dcd44ea8f7773f931b71dc79d57c216e731c87a090b AS worker
WORKDIR /app
RUN npm install --global pnpm@12.10.1
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY packages/workspace/agent-worker packages/workspace/agent-worker
RUN pnpm --filter @centaeris/agent-worker install --frozen-lockfile \
    && pnpm --filter @centaeris/agent-worker run build \
    && pnpm --filter @centaeris/agent-worker --prod deploy --legacy /worker

FROM ghcr.io/astral-sh/uv:0.11.6@sha256:b1e699368d24c57cda93c338a57a8c5a119009ba809305cc8e86986d4a006754 AS uv
FROM python:3.12.10-slim-bookworm@sha256:fd95fa221297a88e1cf49c55ec1828edd7c5a428187e67b5d1805692d11588db

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

COPY --from=uv /uv /uvx /bin/
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
COPY packages/workspace/api/pyproject.toml packages/workspace/api/pyproject.toml
COPY packages/workspace/local-compute/pyproject.toml packages/workspace/local-compute/pyproject.toml
COPY packages/workspace/documents/pyproject.toml packages/workspace/documents/pyproject.toml
COPY --from=worker /usr/local/bin/node /usr/local/bin/node
COPY --from=worker /worker packages/workspace/agent-worker
COPY packages/model-catalog/centaeris_model_catalog packages/model-catalog/centaeris_model_catalog
COPY skills/system /opt/centaeris/system-skills
COPY system-skills/inline-visualizations /opt/centaeris/system-skills/inline-visualizations
COPY packages/workspace/api packages/workspace/api
COPY packages/code_preview_languages.json packages/code_preview_languages.json
COPY scripts/workspace scripts/workspace
COPY LICENSE LICENSING.md COPYRIGHT /usr/share/licenses/centaeris-workspace/
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --package api
WORKDIR /app/packages/workspace/api
ENTRYPOINT ["sh", "/app/packages/workspace/api/entrypoint.sh"]
