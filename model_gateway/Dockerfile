FROM ghcr.io/astral-sh/uv:0.12-python3.12-trixie-slim

WORKDIR /app

COPY pyproject.toml uv.lock LICENSE README.md ./
COPY bank ./bank
COPY specialists ./specialists
COPY model_gateway ./model_gateway
COPY config ./config

RUN uv sync --locked --no-dev --extra gateway && mkdir -p /app/secrets/services /app/logs

ENV PYTHONPATH=/app \
    NO_DOCS=True \
    NO_OPENAPI=True
EXPOSE 4000

CMD ["uv", "run", "--no-sync", "litellm", "--config", "/app/model_gateway/config.yaml", "--host", "0.0.0.0", "--port", "4000"]
