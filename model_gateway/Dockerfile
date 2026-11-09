FROM ghcr.io/berriai/litellm:main-v1.61.15

WORKDIR /app
ENV PYTHONPATH=/app:/app/model_gateway

COPY model_gateway /app/model_gateway
COPY bank/common/keys.py /app/bank/common/keys.py
COPY bank/common/ids.py /app/bank/common/ids.py
RUN mkdir -p /app/secrets/services && touch /app/bank/__init__.py /app/bank/common/__init__.py
COPY config/scripted_model /app/config/scripted_model

EXPOSE 4000
CMD ["--config", "/app/model_gateway/config.yaml", "--port", "4000"]
