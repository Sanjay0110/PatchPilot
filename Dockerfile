# One image for every PatchPilot service: the five agents and the orchestrator.
# docker-compose.yml decides which of them a container runs.

FROM python:3.12-slim-bookworm

# uv installs the exact dependency versions recorded in uv.lock.
COPY --from=ghcr.io/astral-sh/uv:0.12.20 /uv /bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

# Dependencies first: this layer is reused until pyproject.toml or uv.lock changes.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

# The code. Secrets are not copied; they arrive as environment variables at run time.
COPY common ./common
COPY providers ./providers
COPY schemas ./schemas
COPY agents ./agents
COPY orchestrator ./orchestrator

# Run as an ordinary user, not root.
RUN useradd --create-home --uid 10001 patchpilot
USER patchpilot

CMD ["python", "-m", "orchestrator", "--help"]
