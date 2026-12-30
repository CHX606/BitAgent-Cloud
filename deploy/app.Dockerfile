# 平台后端。隔离容器由它通过宿主机的 Docker 创建，所以镜像里带 docker 命令行和 git。
FROM docker:28-cli AS docker
FROM python:3.12-slim-bookworm

ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/services/agent/src

COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# 先只装依赖：改代码后重新打包不用再装一遍
COPY pyproject.toml deploy/constraints.txt ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > /tmp/req.txt \
    && pip install --no-cache-dir -i "$PIP_INDEX_URL" -r /tmp/req.txt -c constraints.txt

COPY services ./services
EXPOSE 18200
ENTRYPOINT ["tini", "--"]
CMD ["uvicorn", "bit_agent.cloud_api:app", "--host", "0.0.0.0", "--port", "18200", "--timeout-graceful-shutdown", "30"]
