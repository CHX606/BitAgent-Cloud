FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple pytest==8.3.5 ruff==0.9.9 \
    && groupadd -g 10001 sandbox \
    && useradd -u 10001 -g 10001 -m -s /bin/sh sandbox \
    && mkdir -p /sandbox

WORKDIR /sandbox
CMD ["sleep", "3600"]
