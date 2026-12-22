# Build from the repository root: the uv workspace and lock file live there.
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv
WORKDIR /app

# The dependencies first, in a layer of their own: they are most of the
# download, and only a change to one of these files fetches them again.
COPY pyproject.toml uv.lock ./
COPY packages/offlake/pyproject.toml packages/offlake/
RUN uv sync --frozen --no-dev --no-cache --package offlake --no-install-workspace

# Installed editable, at the same path as in the repository. Compose mounts the
# source folder over this copy, so a code change needs no new image.
COPY packages/offlake/src packages/offlake/src
RUN uv sync --frozen --no-dev --no-cache --package offlake

# Unbuffered, so each table reaches the terminal as it is loaded.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER nobody
ENTRYPOINT ["/app/.venv/bin/offlake"]
CMD ["--help"]
