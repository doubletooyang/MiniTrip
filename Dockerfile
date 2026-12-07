# Stage 1: Build static Next.js PWA bundle & self-contained MCP App bundle
FROM node:22-alpine AS web-builder
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json* ./
RUN npm ci || npm install
COPY frontend/ ./
RUN npm run build

WORKDIR /mcp-app
COPY mcp-app/package.json mcp-app/package-lock.json* ./
RUN npm ci || npm install
COPY mcp-app/ ./
RUN npm run build

# Stage 2: Single lightweight Python FastAPI + MCP (Apps + Compact) + CLI + Static PWA container
FROM python:3.12-slim
WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

COPY backend/pyproject.toml backend/uv.lock* ./backend/
COPY backend/cli.py ./backend/cli.py
RUN cd backend && uv sync --no-dev && uv run playwright install --with-deps chromium

COPY backend/app ./backend/app
COPY backend/mcp_server.py ./backend/
COPY --from=web-builder /backend/app/mcp_app_dist ./backend/app/mcp_app_dist
COPY SKILL.md bricks.json version.json ./
COPY --from=web-builder /web/out ./frontend/out

ENV DATABASE_PATH=/data/minitrip.db
ENV RECEIPTS_DIR=/data/receipts
ENV BROWSER_PROFILE_DIR=/data/browser_profile
ENV BRICKS_CONFIG_PATH=/app/bricks.json
ENV MCP_TOOL_PROFILE=compact
ENV BACKEND_HOST=0.0.0.0
ENV BACKEND_PORT=8000

EXPOSE 8000

CMD ["uv", "--directory", "/app/backend", "run", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
