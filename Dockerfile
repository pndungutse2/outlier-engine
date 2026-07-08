# Milestone 0 Dockerfile — uv-based install, slim runtime.
FROM python:3.12-slim

# uv: same tool you use locally on Windows, same lockfile, same result.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

# Install dependencies first (cached layer — rebuilds are fast when only code changes)
COPY pyproject.toml uv.lock* ./
RUN uv sync --no-dev --no-install-project || uv sync --no-dev --no-install-project --no-cache

# Then copy application code + migration/seed assets (needed at runtime)
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini seeds.yaml ./

# Railway injects $PORT; default 8000 for local/compose.
EXPOSE 8000
# Auto-run migrations on deploy (idempotent — no-op when already at head), then serve.
CMD ["sh", "-c", "uv run --no-dev alembic upgrade head && uv run --no-dev uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
