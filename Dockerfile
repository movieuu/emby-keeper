# syntax=docker/dockerfile:1

# ==============================================================================
# 阶段一: 构建新版 Panel 前端 (Vue 3 + Vite), 供可选的面板模式使用
# ==============================================================================
FROM node:20-alpine AS ui

ARG NPM_REGISTRY=https://registry.npmjs.org

WORKDIR /ui

RUN corepack enable \
    && corepack prepare pnpm@9.15.9 --activate \
    && pnpm config set registry "${NPM_REGISTRY}"

COPY frontend/package.json frontend/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile

COPY frontend/ ./
RUN pnpm run build

# ==============================================================================
# 阶段二: 安装 Python 运行环境 (Python 3.11)
# ==============================================================================
FROM python:3.11 AS builder

ARG PIP_INDEX_URL=https://pypi.org/simple

WORKDIR /src
COPY pyproject.toml README.md LICENSE MANIFEST.in requirements.txt ./
COPY embykeeper ./embykeeper
COPY embykeeperapi ./embykeeperapi
COPY embykeeperweb ./embykeeperweb

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --retries 5 --timeout 60 -U pip setuptools wheel \
    && /opt/venv/bin/pip install --no-cache-dir --retries 5 --timeout 60 \
        --index-url "${PIP_INDEX_URL}" .

# ==============================================================================
# 阶段三: 运行镜像 (默认启动旧版在线控制台 1818, 也可切到新版 Panel 8000)
# ==============================================================================
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    EK_IN_DOCKER=1 \
    HOME=/app \
    EMBYKEEPERAPI_BASEDIR=/app \
    EMBYKEEPERAPI_STATIC_DIR=/opt/embykeeper-panel/static \
    PATH=/opt/venv/bin:$PATH

# ca-certificates / tzdata: 网络与时区; libgomp1: onnxruntime (本地验证码识别)
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates tzdata libgomp1; \
    rm -rf /var/lib/apt/lists/*; \
    ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime; \
    echo "${TZ}" > /etc/timezone

COPY --from=builder /opt/venv /opt/venv
COPY --from=ui /ui/dist /opt/embykeeper-panel/static
COPY scripts/docker-entrypoint.sh /entrypoint.sh

RUN chmod +x /entrypoint.sh \
    && mkdir -p /app \
    && touch /app/.keep

WORKDIR /app
VOLUME ["/app"]

# 1818 = 默认在线控制台 (旧版, 兼容原有使用习惯); 8000 = 新版图形面板 (可选)
EXPOSE 1818 8000

ENTRYPOINT ["/entrypoint.sh"]
