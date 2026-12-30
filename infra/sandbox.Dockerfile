# Agent 跑命令、装依赖、跑测试用的环境：Python + Node + 常用编译工具。
# 别的语言（Go、Rust、Java）在项目第一次装依赖时用 apt 现装，装好的环境会缓存。
FROM node:22-bookworm-slim AS node
FROM python:3.12-slim-bookworm

ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && ln -s ../lib/node_modules/corepack/dist/corepack.js /usr/local/bin/corepack \
    && apt-get update \
    && apt-get install -y --no-install-recommends git curl ca-certificates build-essential pkg-config procps \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -i "$PIP_INDEX_URL" -U pip \
    && pip install --no-cache-dir -i "$PIP_INDEX_URL" pytest==8.3.5 ruff==0.9.9 uv \
    && groupadd -g 10001 sandbox \
    && useradd -u 10001 -g 10001 -m -s /bin/sh sandbox \
    && mkdir -p /sandbox

WORKDIR /sandbox
CMD ["sleep", "3600"]
