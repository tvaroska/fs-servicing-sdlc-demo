FROM ghcr.io/astral-sh/uv:0.12-python3.12-trixie-slim

WORKDIR /app

COPY pyproject.toml uv.lock LICENSE README.md ./
COPY bank ./bank
COPY specialists ./specialists
COPY model_gateway ./model_gateway
COPY vendor/__init__.py ./vendor/__init__.py
COPY vendor/phone_simulator ./vendor/phone_simulator
COPY scripts ./scripts
COPY config ./config

RUN uv sync --locked --no-dev && mkdir -p /app/secrets/services /app/data/anchors /app/data/db /app/logs

CMD ["uv", "run", "--no-sync", "python", "-m", "bank.control_plane.server"]
