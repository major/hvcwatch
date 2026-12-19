# 🏗️ Stage 1: build the virtual environment with uv
FROM docker.io/library/python:3.15-slim@sha256:edf7a1601bb0a16398470e692a3461bd80d83507b1ca2b7a2715382d867478b4 AS builder
COPY --from=ghcr.io/astral-sh/uv:latest@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /uvx /bin/

# ⚙️ Compile bytecode, copy files instead of linking, and never download a Python
# The venv links to the base image's Python, so the runtime stage must use the same image
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# 📦 Install dependencies first so this layer stays cached until the lock file changes
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

# 🔨 Add the source and install the project non-editable so the venv is self-contained
COPY README.md ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

# 🚀 Stage 2: runtime image with no uv and no build tools
FROM docker.io/library/python:3.15-slim@sha256:edf7a1601bb0a16398470e692a3461bd80d83507b1ca2b7a2715382d867478b4

# 🏷️ Capture git commit info at build time (final stage only, so it does not bust the cache)
ARG GIT_COMMIT=unknown
ARG GIT_BRANCH=unknown
ENV GIT_COMMIT=${GIT_COMMIT}
ENV GIT_BRANCH=${GIT_BRANCH}

# 🛤️ Run hvcwatch and its dependencies from the venv
ENV PATH="/app/.venv/bin:$PATH"
WORKDIR /app

# 📥 Copy only the venv; the project is installed inside it, so no source or data is needed
COPY --from=builder /app/.venv ./.venv

CMD ["hvcwatch"]
