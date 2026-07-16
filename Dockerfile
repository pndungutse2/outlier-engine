# Milestone 0 Dockerfile — uv-based install, slim runtime.
FROM python:3.12-slim

# uv: same tool you use locally on Windows, same lockfile, same result.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Deno: yt-dlp's tier 3 (app/transcribe.py) needs an external JS runtime to
# solve YouTube's "n" signature challenge — without one, YouTube silently
# narrows the available formats and yt-dlp fails with "Requested format is
# not available" even on a plain bestaudio/best selector. Deno is yt-dlp's
# default, auto-detected runtime (no extra yt-dlp config needed) as long as
# it's on PATH.
#
# fonts-liberation: Arial/Courier-metric-compatible, open-licensed TTFs —
# needed by app/social.py's Pillow-based share-card renderer (real text,
# not PIL's tiny built-in bitmap font). A plain font package, not a full
# headless-browser dependency, on purpose: the card is a handful of text
# blocks and lines, not a real web page, so Pillow direct-to-PNG is enough.
#
# ffmpeg: app/shorts.py assembles the same share-card PNGs into a silent
# vertical slideshow (YouTube Short) — a plain concat-demuxer image-to-video
# encode, not transcoding/merging real video streams, so the slim system
# ffmpeg build here is enough (yt-dlp's tier 3 never needed it: a raw
# single-stream audio download has nothing to merge).
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates unzip fonts-liberation ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh
ENV PATH="/usr/local/bin:${PATH}"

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
COPY scripts ./scripts

# Run as a non-root user — everything above (apt-get, the Deno install,
# uv sync) needs root, but the actual running process doesn't. Create the
# user last and chown /app in one layer, rather than earlier, so none of
# the cached build layers above have to change.
RUN useradd --create-home --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser /app
USER appuser

# Railway injects $PORT; default 8000 for local/compose.
EXPOSE 8000
# Auto-run migrations on deploy (idempotent — no-op when already at head), then serve.
CMD ["sh", "-c", "uv run --no-dev alembic upgrade head && uv run --no-dev uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
