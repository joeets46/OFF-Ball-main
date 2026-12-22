# Build from the repository root: the uv workspace and lock file live there.
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv
WORKDIR /app

# uv needs every workspace member's pyproject.toml to read the lock file, but
# installs only the API and its dependencies.
COPY pyproject.toml uv.lock ./
COPY packages/offsim/pyproject.toml packages/offsim/
COPY packages/api packages/api
RUN uv sync --frozen --no-dev --no-editable --no-cache --package offball-api

USER nobody
EXPOSE 8000
# 0.0.0.0 inside the container only; compose publishes it on 127.0.0.1.
CMD ["/app/.venv/bin/uvicorn", "offball_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
