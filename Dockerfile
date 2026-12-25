# Canonical non-Databricks artifact (ADR 2026-12-21-multi-host-portability, Decision 6).
#
# Stages mirror the bundling in deploy.sh so one image carries the full self-hosted surface:
# the operations SPA, /api and /api/stream, /mcp, /skills/*.md, the client wheel and install
# scripts, the VS Code extension, and build metadata. Runs as non-root with `python -m app`.
#
#   docker build -t partyline:dev .
#   docker run --rm -p 127.0.0.1:8000:8000 -e PARTYLINE_LOCAL=true -e PGHOST=host.docker.internal \
#       -e PGUSER=partyline -e PGDATABASE=partyline -e PGPASSWORD=partyline -e PGSSLMODE=prefer \
#       -e PARTYLINE_DB_ALLOW_INSECURE_NONLOOPBACK=true \
#       partyline:dev
#
# host.docker.internal is not loopback, and the dev Postgres in docker-compose.yml has no TLS,
# so the unverified-sslmode opt-in is required here. Real cloud targets use verified TLS.
#
# The Databricks SDK is not installed in this image (Decision 6). Lakebase mode therefore does
# not work from here; use PARTYLINE_DB_AUTH=password or a cloud mode when its issue lands.

ARG NODE_IMAGE=node:22-bookworm-slim
ARG PY_IMAGE=python:3.12-slim-bookworm

# --- 1. Operations SPA -------------------------------------------------------------------
FROM ${NODE_IMAGE} AS spa
WORKDIR /src/client
COPY covasant-partyline/client/package.json covasant-partyline/client/package-lock.json ./
RUN npm ci --include=dev
COPY covasant-partyline/client/ ./
RUN npm run build

# --- 2. VS Code extension (.vsix) --------------------------------------------------------
FROM ${NODE_IMAGE} AS vsix
WORKDIR /src/vscode
COPY editors/vscode/package.json editors/vscode/package-lock.json ./
RUN npm ci --include=dev
COPY editors/vscode/ ./
RUN npm run compile \
 && mkdir -p /out \
 && npx --yes @vscode/vsce package --allow-missing-repository --skip-license -o /out/partyline-extension-latest.vsix

# --- 3. Client wheel and install scripts -------------------------------------------------
FROM ${PY_IMAGE} AS wheel
WORKDIR /src
COPY partyline-client/ ./partyline-client/
COPY install.sh install.ps1 ./
RUN python -m pip wheel ./partyline-client --no-deps -w /out/dist \
 && basename "$(ls /out/dist/*.whl)" > /out/dist/partyline-client-latest.txt \
 && cp install.sh install.ps1 /out/dist/

# --- 4. Application source, skills and build metadata ------------------------------------
FROM ${PY_IMAGE} AS app-src
ARG BUILD_TS=unknown
ARG GIT_COMMIT=unknown
ARG BUILD_HOST=docker
WORKDIR /src
COPY covasant-partyline/ ./covasant-partyline/
COPY partyline-plugin/skills/ ./partyline-plugin/skills/
RUN set -e; \
    base="$(grep -E '^[[:space:]]*__version__[[:space:]]*=' covasant-partyline/app/__init__.py | head -1 | sed 's/.*"\(.*\)".*/\1/' | sed 's/\.dev.*//')"; \
    { printf '%s\n' '"""Build metadata — auto-generated at image build time. Do not edit."""'; \
      printf '__version__ = "%s"\n' "${base}.dev${BUILD_TS}"; \
      printf '__build_timestamp__ = "%s"\n' "${BUILD_TS}"; \
      printf '__git_commit__ = "%s"\n' "${GIT_COMMIT}"; \
      printf '__build_host__ = "%s"\n' "${BUILD_HOST}"; \
    } > covasant-partyline/app/__version__.py; \
    mkdir -p covasant-partyline/app/skills; \
    for skill_dir in partyline-plugin/skills/*/; do \
      name="$(basename "$skill_dir")"; \
      [ -f "$skill_dir/SKILL.md" ] || continue; \
      cp "$skill_dir/SKILL.md" "covasant-partyline/app/skills/${name}.md"; \
    done

# --- 5. Runtime --------------------------------------------------------------------------
FROM ${PY_IMAGE} AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000
RUN groupadd --system partyline \
 && useradd --system --gid partyline --home-dir /app --shell /usr/sbin/nologin partyline
WORKDIR /app

# Requirements minus databricks-sdk: that package is lazy-loaded for lakebase mode only.
COPY covasant-partyline/requirements.txt /tmp/requirements.txt
RUN grep -v '^databricks-sdk' /tmp/requirements.txt > /tmp/requirements.cloud.txt \
 && pip install -r /tmp/requirements.cloud.txt \
 && rm -f /tmp/requirements.txt /tmp/requirements.cloud.txt

COPY --from=app-src /src/covasant-partyline/app /app/app
# app/__init__.py resolves the SPA as <package>/../client/dist, so this layout is load-bearing.
COPY --from=spa /src/client/dist /app/client/dist
COPY --from=vsix /out/partyline-extension-latest.vsix /app/client/dist/
COPY --from=wheel /out/dist/ /app/client/dist/

USER partyline
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/api/health' % os.environ.get('PORT', '8000'), timeout=4)" || exit 1
CMD ["python", "-m", "app"]
