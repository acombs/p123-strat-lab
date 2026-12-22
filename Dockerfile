# ── Stage 1: build the React frontend ─────────────────────────────────────────
FROM node:22-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400 AS frontend-build
WORKDIR /frontend

COPY frontend/package*.json ./
RUN npm ci

COPY frontend/ .
RUN npm run build


# ── Stage 2: install Python dependencies with pinned uv (builder only) ────────
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS backend-build
WORKDIR /app

# Pinned uv digest (never copied into the final runtime layer)
COPY --from=ghcr.io/astral-sh/uv:0.13.5@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff /uv /bin/uv

COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project


# ── Stage 3: minimal non-root runtime image ───────────────────────────────────
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS final

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /app

# Apply latest Debian security patches on top of the pinned base digest
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

# Bring over ONLY the built virtualenv (no uv binary or build caches)
COPY --from=backend-build /app/.venv ./.venv

# Copy backend source and built frontend owned by root (read-only to appuser)
COPY backend/ .
COPY --from=frontend-build /frontend/dist ./static

RUN useradd --create-home --uid 1001 appuser \
    && chmod -R a+rX /app

USER appuser

EXPOSE 8080

CMD [".venv/bin/uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]
