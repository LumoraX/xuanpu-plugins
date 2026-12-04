# 多阶段硬化独立沙盒镜像：仅含最小运行依赖，以非特权用户运行。
FROM python:3.12-slim AS builder

WORKDIR /build
COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir --prefix=/install .

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLUGIN_HOST=0.0.0.0 \
    PLUGIN_PORT=8765

RUN groupadd --gid 10001 affine \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin affine

COPY --from=builder /install /usr/local
COPY settings.schema.json /app/settings.schema.json

WORKDIR /app
USER 10001:10001

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=3)"]

ENTRYPOINT ["affine-sync-mcp"]
CMD ["--transport", "http"]
