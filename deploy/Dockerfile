FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev
# The database lives on a mounted volume (ATLAS_DB); build it with `uv run python -m election_atlas.ingest all`.
ENV ATLAS_DB=/data/atlas.db HOST=0.0.0.0 PORT=8080
EXPOSE 8080
CMD ["uv", "run", "--no-sync", "election-atlas", "--http"]
