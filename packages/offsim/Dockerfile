# Build from the repository root: the uv workspace and lock file live there.
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv
WORKDIR /app

# The same layout as the repository, installed editable: offsim finds the
# tracking DDL relative to its own source files. Only the DDL that `run` reads
# is here, so `backfill --reset` cannot rebuild a database from this image.
COPY pyproject.toml uv.lock ./
COPY packages/api/pyproject.toml packages/api/
COPY packages/offsim packages/offsim
COPY models/physical/tracking/ddl models/physical/tracking/ddl
RUN uv sync --frozen --no-dev --no-cache --package offsim

# Unbuffered, so each tick reaches the logs as it happens.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER nobody
ENTRYPOINT ["/app/.venv/bin/offsim"]
CMD ["run"]
