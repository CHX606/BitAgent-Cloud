"""测试不受本机 .env 里统一登录配置的影响。"""

from __future__ import annotations

import hashlib
import os
import threading

import pytest


@pytest.fixture(autouse=True)
def _no_env_sso(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "BITAGENT_SSO_ISSUER",
        "BITAGENT_SSO_CLIENT_ID",
        "BITAGENT_SSO_CLIENT_SECRET",
        "BITAGENT_SSO_REDIRECT_URI",
        "BITAGENT_SSO_ALLOWED_DOMAINS",
        "BITAGENT_SSO_AUTO_CREATE",
        "BITAGENT_PASSWORD_LOGIN",
        "BITAGENT_WEB_BASE_URL",
        "BITAGENT_MAIL_BACKEND",
        "BITAGENT_MAIL_ALLOWED_DOMAINS",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_real_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试不能花真钱：漏配假模型时连到一个不存在的地址，立刻报错，而不是悄悄去调真模型。"""
    monkeypatch.setenv("BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("API_KEY", "test-only")
    monkeypatch.setenv("MODEL_MAX_RETRIES", "0")


@pytest.fixture(autouse=True)
def _on_postgres(monkeypatch: pytest.MonkeyPatch):
    """设了 BITAGENT_TEST_PG（PostgreSQL 地址）时，把测试里的 SQLite 库换成 PostgreSQL。

    每个库文件对应一个独立的 schema：同一个文件名仍是同一个库（多后端共享的测试照样成立），测试完删掉。
    只能指向专门跑测试的数据库。
    """
    url = os.getenv("BITAGENT_TEST_PG", "").strip()
    if not url:
        yield
        return
    import psycopg

    from bit_agent.cloud.db import CloudStore

    real_init = CloudStore.__init__
    stores: list[CloudStore] = []
    schemas: set[str] = set()
    lock = threading.Lock()

    def init(self: CloudStore, database_url: str | None = None) -> None:
        if database_url and database_url.startswith("sqlite:///"):
            schema = "t_" + hashlib.sha1(database_url.encode()).hexdigest()[:20]
            with lock:
                if schema not in schemas:
                    with psycopg.connect(url, autocommit=True) as conn:
                        conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
                        conn.execute(f"CREATE SCHEMA {schema}")
                    schemas.add(schema)
            database_url = f"{url}{'&' if '?' in url else '?'}options=-csearch_path%3D{schema}&application_name={schema}"
        stores.append(self)
        real_init(self, database_url)

    monkeypatch.setattr(CloudStore, "__init__", init)
    yield
    for s in stores:
        s.close()
    with psycopg.connect(url, autocommit=True) as conn:
        for schema in schemas:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
