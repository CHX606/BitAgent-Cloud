"""压测专用后端：全新的空库 + 一个管理员账号，和日常开发用的数据完全隔开。

用法（在仓库根目录）：
    .venv/Scripts/python.exe -m loadtest.server --db pg      # 用 .env 里那台 PostgreSQL，另建 bitagent_loadtest 库
    .venv/Scripts/python.exe -m loadtest.server --db sqlite  # 用 loadtest/.run/load.db

每次启动都会清空压测库。管理员密码随机生成，只写进 loadtest/.run/admin.json（已被 git 忽略），不打印。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import time
from urllib.parse import urlparse, urlunparse

RUN_DIR = Path(__file__).resolve().parent / ".run"
LOAD_DB_NAME = "bitagent_loadtest"
ADMIN = "lt_admin"


def _quiet_env() -> None:
    """压测不发邮件、不走统一登录、不推群机器人，也不给演示账号设密码。"""
    for key in list(os.environ):
        if key.startswith(("BITAGENT_SSO_", "BITAGENT_MAIL_", "BITAGENT_SMTP_")):
            del os.environ[key]
    # .env 是 override=False 加载的：先占住这些键，.env 里的值就不会生效
    for key in ("BITAGENT_SSO_ISSUER", "BITAGENT_MAIL_BACKEND", "BITAGENT_ADMIN_USERS", "BITAGENT_DEMO_PASSWORD"):
        os.environ[key] = ""
    os.environ["BITAGENT_COOKIE_SECURE"] = "false"


def _pg_url() -> str:
    from bit_agent.cloud.paths import load_cloud_env

    load_cloud_env()  # 读 .env 里的数据库地址

    base = os.getenv("BITAGENT_DATABASE_URL", "")
    if not base.startswith("postgresql"):
        raise SystemExit("没有在 .env 里找到 PostgreSQL 地址（BITAGENT_DATABASE_URL）")
    u = urlparse(base)
    admin_url = urlunparse(u._replace(path="/postgres"))
    import psycopg

    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (LOAD_DB_NAME,),
        )
        conn.execute(f"DROP DATABASE IF EXISTS {LOAD_DB_NAME}")
        conn.execute(f"CREATE DATABASE {LOAD_DB_NAME}")
    return urlunparse(u._replace(path=f"/{LOAD_DB_NAME}"))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", choices=["pg", "sqlite"], default="pg")
    ap.add_argument("--port", type=int, default=18210)
    ap.add_argument("--pool", type=int, default=4, help="预热沙箱数")
    ap.add_argument("--workers", type=int, default=1, help="后端进程数（多进程共用一个数据库，只支持 --db pg）")
    args = ap.parse_args()

    _quiet_env()
    def _force(func, path, _exc):  # git 的对象文件在 Windows 上是只读的
        os.chmod(path, stat.S_IWRITE)
        func(path)

    for _ in range(10):  # 上一次的进程可能还没完全放开文件
        try:
            shutil.rmtree(RUN_DIR, onexc=_force)
        except OSError:
            pass
        if not RUN_DIR.exists():
            break
        time.sleep(1)
    RUN_DIR.mkdir(parents=True, exist_ok=True)

    if args.db == "pg":
        db_url = _pg_url()
    else:
        db_url = f"sqlite:///{(RUN_DIR / 'load.db').as_posix()}"
    os.environ["BITAGENT_DATABASE_URL"] = db_url

    from bit_agent.cloud.auth import AuthService
    from bit_agent.cloud.db import CloudStore
    from bit_agent.cloud.http_app import create_cloud_app

    password = secrets.token_urlsafe(18)
    store = CloudStore(database_url=db_url)
    store.upsert_user(ADMIN, ADMIN, "压测管理员")
    AuthService(store).set_password(ADMIN, password)
    store.set_user_admin(ADMIN, True)
    (RUN_DIR / "admin.json").write_text(
        json.dumps({"base": f"http://127.0.0.1:{args.port}", "username": ADMIN, "password": password, "db": args.db}),
        encoding="utf-8",
    )

    import uvicorn

    if args.workers > 1:
        if args.db != "pg":
            raise SystemExit("多进程需要 PostgreSQL（--db pg）")
        # 多个进程各自从环境变量建应用：同一个库、同一个工作目录，和多台后端部署一样
        os.environ["BITAGENT_WORKSPACES_ROOT"] = str(RUN_DIR / "ws")
        os.environ["BITAGENT_WARM_POOL_SIZE"] = str(args.pool)
        print(f"压测后端已就绪：http://127.0.0.1:{args.port}（数据库：pg，{args.workers} 个进程）", flush=True)
        uvicorn.run("bit_agent.cloud_api:app", host="127.0.0.1", port=args.port, workers=args.workers,
                    log_level="warning", timeout_keep_alive=75)
        return

    app = create_cloud_app(
        database_url=db_url,
        workspace_root=RUN_DIR / "ws",
        warm_pool_size=args.pool,
        demo_password="",
        admin_users=[],
    )
    print(f"压测后端已就绪：http://127.0.0.1:{args.port}（数据库：{args.db}）", flush=True)
    # 空闲连接保持 75 秒（和常见的反向代理一致），避免“刚关的连接被复用”造成的偶发断开
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", timeout_keep_alive=75)


if __name__ == "__main__":
    main()
