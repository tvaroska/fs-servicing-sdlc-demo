FROM ghcr.io/berriai/litellm:main-v1.61.15

WORKDIR /app
COPY model_gateway /app/model_gateway
COPY bank/common /app/bank/common
COPY config/scripted_model /app/config/scripted_model

EXPOSE 4000
CMD ["--config", "/app/model_gateway/config.yaml", "--port", "4000"]
