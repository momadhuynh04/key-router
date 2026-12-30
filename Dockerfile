# syntax=docker/dockerfile:1
FROM node:22-bookworm-slim AS webui-build
WORKDIR /build/webui
COPY webui/package*.json ./
RUN npm ci
COPY webui/ ./
RUN npm run build

FROM python:3.11-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8082 \
    KEY_ROUTER_RELOAD=0
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY cli ./cli
COPY config ./config
COPY models ./models
COPY provider ./provider
COPY proxy ./proxy
COPY config.json ./
COPY --from=webui-build /build/webui/dist ./webui/dist

RUN mkdir -p .key-router
EXPOSE 8082
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8082/api/health', timeout=3)"

CMD ["python", "-m", "cli.main"]
