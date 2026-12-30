#!/usr/bin/env bash
# 一条命令部署：bash deploy/start.sh
# 第一次运行会问几个问题并生成配置 deploy/.env；以后再运行就是更新并重启，数据都保留。
set -euo pipefail
cd "$(dirname "$0")"
export MSYS_NO_PATHCONV=1

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
die() { printf '\n出错了：%s\n' "$*" >&2; exit 1; }
# 不用 source：配置里的值可能带空格、$ 等符号
get() { sed -n "s/^$1=//p" .env 2>/dev/null | tail -n 1; }
secret() { head -c 256 /dev/urandom | LC_ALL=C tr -dc 'A-Za-z0-9' | head -c "$1"; }

command -v docker >/dev/null || die "没有找到 Docker。Linux 上可以按 https://docs.docker.com/engine/install/ 安装"
docker info >/dev/null 2>&1 || die "Docker 没有运行，或者当前用户没有权限（试试 sudo bash deploy/start.sh）"
docker compose version >/dev/null 2>&1 || die "缺少 docker compose，请安装 Docker Compose 插件"

# 没有终端（自动化脚本）时不提问，直接用同名环境变量
ask() { # 变量名 提示 默认值 [密]
  local value="${!1:-}"
  if [ -z "$value" ] && [ -t 0 ]; then
    if [ "${4:-}" ]; then read -r -s -p "$2：" value; echo; else read -r -p "$2${3:+（直接回车用 $3）}：" value; fi
  fi
  printf -v "$1" '%s' "${value:-$3}"
}

if [ ! -f .env ]; then
  say "第一次部署，先填几项配置（以后可以改 deploy/.env）"
  ask BASE_URL "大模型接口地址，例如 https://api.example.com/v1" ""
  ask API_KEY "大模型的密钥（输入时不显示）" "" 密
  ask MODEL "模型名称" ""
  ask DOMAIN "域名，例如 agent.example.com；没有就留空，用 IP 访问" ""
  [ "$BASE_URL" ] && [ "$API_KEY" ] && [ "$MODEL" ] || die "大模型的地址、密钥和名称都要填"
  case "$DOMAIN" in *[!A-Za-z0-9.-]*) die "域名只填 agent.example.com 这样的部分，不要带 https:// 或路径" ;; esac
  umask 077 # 里面有密钥，只有自己能读
  {
    echo "# 由 start.sh 生成。改完重新运行 bash deploy/start.sh 生效。POSTGRES_PASSWORD 建好后不要改。"
    echo "BASE_URL=$BASE_URL"
    echo "API_KEY=$API_KEY"
    echo "MODEL=$MODEL"
    echo "POSTGRES_PASSWORD=$(secret 32)"
    echo "BITAGENT_JWT_SECRET=$(secret 48)"
    echo "SITE_ADDRESS=${DOMAIN:-:80}"
    echo "HTTP_PORT=${HTTP_PORT:-80}"
    echo "HTTPS_PORT=${HTTPS_PORT:-443}"
    if [ "$DOMAIN" ]; then
      echo "BITAGENT_WEB_BASE_URL=https://$DOMAIN"
      echo "BITAGENT_COOKIE_SECURE=1"
    fi
    echo "BITAGENT_WARM_POOL_SIZE=${BITAGENT_WARM_POOL_SIZE:-1}"
    # 国内网络慢时填镜像地址
    echo "PIP_INDEX_URL=${PIP_INDEX_URL:-https://pypi.org/simple}"
    echo "NPM_REGISTRY=${NPM_REGISTRY:-https://registry.npmjs.org}"
  } > .env.tmp
  mv .env.tmp .env
fi
mkdir -p backups

say "1/3 打包（第一次要下载依赖，大约几分钟）"
docker build -q -t bitagent-sandbox:py-node -f ../infra/sandbox.Dockerfile --build-arg "PIP_INDEX_URL=$(get PIP_INDEX_URL)" ..
docker compose build

# 平台能打开不代表 AI 能干活：先确认能建出带资源上限、能联网的隔离容器，建不了就别说部署好了
if ! probe=$(docker run --rm --cpus 1 --memory 512m --pids-limit 256 bitagent-sandbox:py-node \
  sh -c 'curl -s -o /dev/null -m 20 https://pypi.org/simple/ || echo offline' 2>&1); then
  printf '%s\n' "$probe" >&2
  case "$probe" in
    *cgroup*) die "建不了带资源上限的容器，AI 没法干活。这台机器多半不是完整的 Linux 服务器（没有 systemd，或者本身就跑在容器里），处理办法见 deploy/README.md 的“常见问题”" ;;
    *) die "建不了隔离容器，AI 没法干活，原因见上面" ;;
  esac
fi
[ "$probe" != offline ] || echo "提醒：隔离容器连不上外网，AI 装不了项目依赖。内网环境请在 deploy/.env 里设 BITAGENT_SANDBOX_ENV 指向公司的镜像源"

say "2/3 启动数据库和后端"
docker compose up -d --wait --wait-timeout 120 postgres || { docker compose logs --tail 40 postgres; die "数据库没有启动成功，原因见上面的日志"; }
# 防火墙拦住容器之间的通信时，后端只会报一长串连接超时，看不出原因：先单独查一下
docker compose run --rm --no-deps -T app python -c 'import socket; socket.create_connection(("postgres", 5432), 10)' >/dev/null 2>&1 </dev/null ||
  die "后端连不上数据库：多半是这台机器的防火墙拦住了容器之间的通信，处理办法见 deploy/README.md 的“常见问题”"
docker compose up -d --wait --wait-timeout 180 app || { docker compose logs --tail 40 app; die "后端没有启动成功，原因见上面的日志"; }

# 对外开放之前先建好管理员：否则谁先打开网页，谁就成了管理员
export ADMIN_USER="${ADMIN_USER:-admin}" ADMIN_PASSWORD="${ADMIN_PASSWORD:-$(secret 16)}"
made=$(docker compose exec -T -e ADMIN_USER -e ADMIN_PASSWORD app python - <<'PY'
import json, os, urllib.request as u
api = "http://127.0.0.1:18200/api/v1/auth/"
if json.load(u.urlopen(api + "methods"))["needs_setup"]:
    body = {"username": os.environ["ADMIN_USER"], "display_name": "管理员", "password": os.environ["ADMIN_PASSWORD"]}
    u.urlopen(u.Request(api + "setup", json.dumps(body).encode(), {"Content-Type": "application/json"}))
    print("yes")
PY
)

say "3/3 开放网页"
docker compose up -d --wait --wait-timeout 120 web

site=$(get SITE_ADDRESS) port=$(get HTTP_PORT)
if [ "$site" = ":80" ]; then url="http://服务器的IP$([ "$port" = 80 ] || echo ":$port")"; else url="https://$site"; fi
say "部署好了：$url"
if [ "$made" = yes ]; then
  echo "管理员账号：$ADMIN_USER"
  echo "初始密码：$ADMIN_PASSWORD"
  echo "只显示这一次，请马上记下来，登录后在“账号设置”里改掉。"
fi
[ "$site" != ":80" ] || echo "注意：没有配置域名，网页没有加密，密码会明文传输，只适合内网或临时试用。"
echo "每天自动备份到 deploy/backups，请定期复制到别的机器。"
