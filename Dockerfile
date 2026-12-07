# Stage 1: Build static Next.js PWA bundle & self-contained MCP App bundle
FROM node:22-alpine AS web-builder
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

WORKDIR /mcp-app
COPY mcp-app/package.json mcp-app/package-lock.json ./
RUN npm ci
COPY mcp-app/ ./
RUN npm run build

# Stage 2: Single lightweight Python FastAPI + MCP (Apps + Compact) + CLI + Static PWA container
FROM python:3.12-slim
WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /usr/local/bin/uv

# Install third-party dependencies first for optimal Docker layer caching (without needing app/ yet)
COPY backend/pyproject.toml backend/uv.lock ./backend/
RUN cd backend && uv sync --frozen --no-dev --no-install-project && uv run playwright install --with-deps chromium

# Copy application source & install local project entrypoints (`minitrip` CLI)
COPY backend/app ./backend/app
COPY backend/cli.py backend/mcp_server.py ./backend/
RUN cd backend && uv sync --frozen --no-dev --no-editable
COPY --from=web-builder /backend/app/mcp_app_dist ./backend/app/mcp_app_dist
COPY SKILL.md bricks.json version.json ./
COPY --from=web-builder /web/out ./frontend/out

# Run as dedicated non-root user with writable `/data` volume mount
RUN useradd --create-home --shell /bin/bash minitrip \
    && mkdir -p /data /data/receipts /data/browser_profile \
    && chown -R minitrip:minitrip /app /data

USER minitrip

ENV DATABASE_PATH=/data/minitrip.db
ENV RECEIPTS_DIR=/data/receipts
ENV BROWSER_PROFILE_DIR=/data/browser_profile
ENV BRICKS_CONFIG_PATH=/data/bricks.json
ENV MCP_TOOL_PROFILE=compact
ENV BACKEND_HOST=0.0.0.0
ENV BACKEND_PORT=8000

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)" || exit 1

CMD ["uv", "--directory", "/app/backend", "run", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
