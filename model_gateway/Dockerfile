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

CMD ["sh", "-c", "export LITELLM_MASTER_KEY=\"${LITELLM_MASTER_KEY:-sk-$(uv run --no-sync python -c 'import secrets; print(secrets.token_hex(32))')}\" && exec uv run --no-sync litellm --config /app/model_gateway/config.yaml --host 0.0.0.0 --port 4000"]
