# 部署

一台 Linux 服务器，一条命令：

```bash
git clone <仓库地址> bitagent && cd bitagent
bash deploy/start.sh
```

第一次会问大模型的地址、密钥、名称和域名，然后自动打包、启动数据库、后端和网页，并建好管理员账号。最后打印网址和初始密码（只显示一次）。同事不用装任何东西，打开网址登录就行；在“成员与权限”里生成邀请链接发给他们，自己设密码就能加入。

## 服务器要求

- 装好 Docker 和 Docker Compose，当前用户能运行 `docker`；
- 建议 4 核、8 GB 内存、50 GB 硬盘以上。每个在跑的任务最多占 2 核 2 GB（`BITAGENT_SANDBOX_CPUS`、`BITAGENT_SANDBOX_MEMORY` 可调）；
- 有域名的话先把它解析到这台服务器，并放行 80 和 443 端口，HTTPS 证书会自动申请和续期；没有域名时网页不加密，只适合内网或临时试用；
- 最好专门给它用：平台要用 Docker 给每个任务建隔离容器，等于有这台机器的管理权。

## 日常操作

| 要做什么 | 命令 |
|---|---|
| 更新到新版本 | `git pull && bash deploy/start.sh`（数据保留，正在做的任务会存好进度、重启后接着做） |
| 改配置 | 编辑 `deploy/.env`，再运行 `bash deploy/start.sh` |
| 看日志 | `docker compose -f deploy/docker-compose.yml logs -f app` |
| 停止 | `docker compose -f deploy/docker-compose.yml down`（**不要加 `-v`**，那会删掉全部数据） |
| 立即备份 | 网页“运行环境”里点“立即备份”，或 `docker compose -f deploy/docker-compose.yml exec app python -m bit_agent.cloud.backup create` |

服务器重启后会自动启动。

其他设置（邮件、公司统一登录、备份时间等）见仓库根目录的 `.env.example`，把需要的行加到 `deploy/.env`。下载依赖慢时设 `PIP_INDEX_URL`、`NPM_REGISTRY`；80 端口被占用时设 `HTTP_PORT`。

## 备份与换机器

每天凌晨 3 点自动备份到 `deploy/backups`，保留最近 14 份。请定期复制到别的机器：硬盘坏了，同一台机器上的备份也没了。

换机器时：在新机器上放好代码和 `deploy/.env`（密钥也在里面），然后恢复到空的数据库再启动：

```bash
cp 备份文件.tar.gz deploy/backups/
cd deploy
docker compose build && docker compose up -d --wait postgres
docker compose run --rm app python -m bit_agent.cloud.backup restore /backups/备份文件.tar.gz
cd .. && bash deploy/start.sh
```

## 常见问题

**提示“建不了带资源上限的容器”，报错里有 cgroup**：机器没有 systemd（比如本身就跑在容器里的云电脑），没人划分资源限额。正常的 VPS 不会遇到。临时测试可以在启动 Docker **之前**用 root 运行：

```bash
mkdir -p /sys/fs/cgroup/init
xargs -rn1 < /sys/fs/cgroup/cgroup.procs > /sys/fs/cgroup/init/cgroup.procs || true
sed -e 's/ / +/g' -e 's/^/+/' < /sys/fs/cgroup/cgroup.controllers > /sys/fs/cgroup/cgroup.subtree_control
```

然后启动 Docker，再运行 `bash deploy/start.sh`。Docker 已经启动过的话，先重启机器再做。每次重启机器后都要重做一遍，所以这种机器不适合长期使用。

**提示“防火墙拦住了容器之间的通信”**：多见于同时装了两套防火墙规则（`iptables-legacy` 和 `nftables`），或 ufw、firewalld 默认禁止转发的机器。先看是不是默认拦截：

```bash
sudo iptables-legacy -S FORWARD | head -1    # 显示 -P FORWARD DROP 就是这一套在拦
sudo iptables -S FORWARD | head -1
```

然后只给本平台的容器网络放行（哪一套在拦就用哪个命令，下面以 `iptables-legacy` 为例），再运行 `bash deploy/start.sh`：

```bash
br=br-$(sudo docker network inspect -f '{{slice .Id 0 12}}' bitagent_default)
sudo iptables-legacy -I FORWARD -i "$br" -j ACCEPT
sudo iptables-legacy -I FORWARD -o "$br" -j ACCEPT
```

这样加的规则重启机器后会消失，长期使用要按系统的方式保存（比如装 `iptables-persistent`）。
