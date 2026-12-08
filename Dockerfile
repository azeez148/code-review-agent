# syntax=docker/dockerfile:1
#
# One image, several roles (ADR-0020):
#   api      (default)  uvicorn serving the FastAPI app
#   migrate             docker run <image> alembic upgrade head
#   relay               python -m review_agent.runs.relay
#   worker              dramatiq review_agent.runs.worker:setup_worker
#
# Base images are pinned by digest so a rebuild cannot silently pick up different
# bytes; update the digest deliberately (a dependency-update bot can automate it).

ARG PYTHON_IMAGE=python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f

FROM ${UV_IMAGE} AS uv

# --- Build stage: resolve and install dependencies into /app/.venv -----------------
FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Dependencies first: this layer is reused until pyproject.toml or uv.lock change,
# so editing source code rebuilds in seconds. --locked fails if the lock is stale.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --locked --no-dev --no-install-project

# Then the project itself, installed non-editable so the runtime needs no source tree.
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

# --- Runtime stage: only what is needed to run ------------------------------------
FROM ${PYTHON_IMAGE} AS runtime

# Unprivileged user with a fixed UID, no home directory and no login shell.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app

WORKDIR /app
COPY --from=build --chown=app:app /app/.venv /app/.venv
COPY --chown=app:app alembic.ini ./
COPY --chown=app:app migrations ./migrations

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER app
EXPOSE 8000

# --no-access-log: uvicorn's access log includes query strings (which can carry
# tokens); RequestContextMiddleware logs a safe request_finished line instead.
CMD ["uvicorn", "review_agent.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
