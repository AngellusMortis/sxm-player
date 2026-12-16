# Stages, in the order they share layers:
#   base  the Python image plus the system packages (ffmpeg, build tools)
#   deps  the locked dependencies (all extras), built into the /app virtualenv
#   dev   what the dev container runs: no source, the repo is mounted at /workspaces/sxm-client
FROM ghcr.io/astral-sh/uv:0.13 AS uv

# ECR Public's mirror of the official python image; Docker Hub's auth
# endpoint rejects anonymous metadata requests from CI runner IPs
FROM public.ecr.aws/docker/library/python:3.9-slim AS base
# keeps cache mount ids per-platform; BuildKit fills this in automatically
ARG TARGETPLATFORM
ENV UV_LINK_MODE=copy
ENV UV_COMPILE_BYTECODE=1
ENV UV_PYTHON_DOWNLOADS=never
ENV UV_PROJECT_ENVIRONMENT=/app
ENV PATH=/app/bin:$PATH

# ffmpeg is needed to test the HLS proxy output streams
# the apt lists live in cache mounts, so they never land in the image layer
RUN --mount=type=cache,mode=0755,id=apt-cache-$TARGETPLATFORM,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,mode=0755,id=apt-data-$TARGETPLATFORM,target=/var/lib/apt,sharing=locked \
    apt-get update \
    && apt-get install -y --no-install-recommends git ffmpeg build-essential vim procps curl

FROM base AS deps
# keeps cache mount ids per-platform; BuildKit fills this in automatically
ARG TARGETPLATFORM
COPY pyproject.toml uv.lock /_lock/
# uv is mounted for the build only, so it never lands in an image layer
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=type=cache,mode=0755,id=uv-$TARGETPLATFORM,target=/root/.cache/uv \
    cd /_lock && uv sync --frozen --all-groups --no-install-project

FROM deps AS dev
# the repo is bind mounted here, so only the dependencies are baked in
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONPATH=/workspaces/sxm-client/src:/workspaces/sxm-player/

RUN useradd --create-home --uid 1000 sxm \
    && mkdir -p /workspaces/sxm-client /workspaces/sxm-player \
    && chown -R sxm:sxm /app /workspaces
USER sxm
WORKDIR /workspaces/sxm-client
