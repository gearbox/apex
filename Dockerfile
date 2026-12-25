# Apex API Dockerfile
# Multi-stage build for smaller final image

# ============================================================================
# Build stage - install dependencies
# ============================================================================
FROM python:3.13-slim AS deps

WORKDIR /app

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Install uv for fast dependency management
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Copy dependency files
COPY pyproject.toml uv.lock ./

# Create virtual environment and install dependencies
RUN uv venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
RUN uv sync --frozen --no-dev --no-install-project

# The API builder is the only dependency stage that installs this project.
FROM deps AS builder

# Install the project from the same committed lock after dependency caching.
COPY src/ ./src/
RUN uv sync --frozen --no-dev

# ============================================================================
# Shared runtime base - minimal OS packages and unprivileged user
# ============================================================================
FROM python:3.13-slim AS runtime-base

WORKDIR /app

# Install runtime dependencies only
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    libstdc++6 \
    curl \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash appuser

# ============================================================================
# Pinned Beat This! checkpoint layer
# ============================================================================
FROM scratch AS checkpoints
ADD --checksum=sha256:8c328b45f59d8dd3dff219253ff6a8d6482be57d0133a29140e2febbf8eb8331 https://cloud.cp.jku.at/public.php/dav/files/7ik4RrBKTS273gp/final0.ckpt /final0.ckpt
ADD --checksum=sha256:6074be2c4d490c5f6101fcc374a1ec72ae93456e23bb6019783b849f5dc7d47b https://cloud.cp.jku.at/public.php/dav/files/7ik4RrBKTS273gp/small0.ckpt /small0.ckpt

# ============================================================================
# Analyzer dependencies - PyTorch is installed only in this target's venv
# ============================================================================
FROM deps AS analyzer-builder

RUN uv sync --frozen --no-dev --no-install-project --extra analysis

# ============================================================================
# Analyzer runtime - no HTTP port or health check
# ============================================================================
FROM runtime-base AS analyzer

COPY --from=analyzer-builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
ENV PYTHONPATH="/app"
ENV PYTHONUNBUFFERED=1
COPY --from=checkpoints --chown=appuser:appuser /final0.ckpt /opt/beat_this/final0.ckpt
COPY --from=checkpoints --chown=appuser:appuser /small0.ckpt /opt/beat_this/small0.ckpt

ARG BUILD_SHA=""
ENV BUILD_SHA=${BUILD_SHA}
COPY --chown=appuser:appuser src/ ./src/

USER appuser
CMD ["python", "-m", "src.workers.audio_analysis"]

# ============================================================================
# API runtime - remains the default / last stage
# ============================================================================
FROM runtime-base AS runtime

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
ENV PYTHONPATH="/app"
ENV PYTHONUNBUFFERED=1

# Git SHA of this build, injected by CI (build-args: BUILD_SHA=${{ github.sha }}).
# Promoted from ARG to ENV so it survives into the running container and the
# app can echo it via /health/ready for deploy verification.
ARG BUILD_SHA=""
ENV BUILD_SHA=${BUILD_SHA}

# Copy application code
COPY --chown=appuser:appuser src/ ./src/
COPY --chown=appuser:appuser alembic/ ./alembic/
COPY --chown=appuser:appuser alembic.ini ./
# Versioned legal documents - loaded at startup; a missing copy fails startup.
COPY --chown=appuser:appuser legal/ ./legal/

USER appuser

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -sf http://localhost:8000/health/live || exit 1

EXPOSE 8000
CMD ["python", "-m", "src.main"]
