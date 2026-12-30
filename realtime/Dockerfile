# One image for every Python service (key service, decrypt worker, HTTPS ingest, archiver, bootstrap).
# docker-compose.yml picks the command. Nothing secret is baked in: certs and keys are mounted at run time.
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1

WORKDIR /app
# Dependencies first, so code edits do not reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY vyana_rt ./vyana_rt
RUN uv sync --frozen --no-dev

RUN useradd --system --uid 10001 --no-create-home vyana
USER vyana
