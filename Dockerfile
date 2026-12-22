# syntax=docker/dockerfile:1

# 1. Web UI
FROM node:22-alpine AS ui
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# 2. Python app
FROM python:3.13-slim AS app
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY --chmod=755 bin/spotify-lossless ./bin/spotify-lossless
COPY --from=ui /build/src/metaphora/web ./src/metaphora/web
RUN uv sync --frozen --no-dev --no-editable

# 3. tiddl (Tidal download CLI) in its own venv so its dependencies stay separate
FROM python:3.13-slim AS tiddl
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
RUN uv venv /opt/tiddl \
    && uv pip install --python /opt/tiddl/bin/python tiddl==3.4.4

# 4. Runtime
FROM python:3.13-slim
LABEL org.opencontainers.image.title="Metaphora" \
      org.opencontainers.image.description="Mirror Spotify playlists, covers and all, into Navidrome"
ENV PATH="/app/.venv/bin:/opt/tiddl/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    METAPHORA_DATA_DIR=/data \
    TIDDL_PATH=/data/tiddl
# spotify-lossless uses ffmpeg to embed tags/cover art into downloaded files.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY --from=app /app/.venv /app/.venv
COPY --from=app /app/bin/spotify-lossless /app/bin/spotify-lossless
COPY --chmod=755 scripts /app/scripts
COPY --from=tiddl /opt/tiddl /opt/tiddl
RUN chmod 755 /app/bin/spotify-lossless \
    && ln -s /opt/tiddl/bin/tiddl /usr/local/bin/tiddl
RUN mkdir -p /data && chmod 777 /data
VOLUME /data
EXPOSE 8484
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8484/api/health', timeout=4)" || exit 1
# Run as the uid/gid that owns your music share: set `user:` in compose.
USER 1000:1000
CMD ["metaphora"]
