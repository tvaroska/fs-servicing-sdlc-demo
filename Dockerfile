FROM ghcr.io/astral-sh/uv:0.6-python3.12-bookworm-slim

WORKDIR /app

COPY pyproject.toml uv.lock LICENSE README.md ./
COPY bank/ bank/
COPY specialists/ specialists/
COPY model_gateway/ model_gateway/
COPY scripts/ scripts/
COPY config/ config/

RUN uv sync --no-dev && mkdir -p /app/secrets/services /app/data/anchors /app/logs

CMD ["uv", "run", "--no-sync", "python", "-m", "bank.control_plane.server"]
