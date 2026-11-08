FROM ghcr.io/astral-sh/uv:0.6-python3.12-bookworm-slim

WORKDIR /app

COPY pyproject.toml LICENSE README.md ./
COPY agents/ agents/
COPY config/ config/

RUN uv sync --no-dev

CMD ["uv", "run", "--no-sync", "python", "-m", "agents.registry.server"]
