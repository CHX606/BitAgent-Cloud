"""登录 Cookie 与防伪造校验、多台后端共享状态、发信领取、安全日志。"""

from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

from fastapi.testclient import TestClient

from bit_agent.cloud.http_app import create_cloud_app
from bit_agent.cloud.mailer import MailConfig, Mailer
from tests.test_rbac_worktree_and_relay import PW, _bootstrap, _offline_task
from tests.test_sso import idp_login, make_app, make_idp, sso_start


def _plain_app(tmp_path: Path, db_name: str) -> TestClient:
    app = create_cloud_app(
        database_url=f"sqlite:///{(tmp_path / db_name).as_posix()}",
        workspace_root=tmp_path / "ws",
        warm_pool_size=0,
        auto_start_sandbox_pool=False,
        demo_password="",
        start_mail_worker=False,
    )
    if not app.state.store.get_user("carol_owner"):
        app.state.store.upsert_user("carol_owner", "carol_owner", "Carol")
        app.state.auth.set_password("carol_owner", PW)
        app.state.store.set_user_admin("carol_owner", True)
    return TestClient(app)


def test_browser_login_uses_httponly_cookie_and_csrf(tmp_path: Path) -> None:
    client = _plain_app(tmp_path, "cookie.db")
    r = client.post("/api/v1/auth/login", json={"username": "carol_owner", "password": PW})
    assert r.status_code == 200
    assert "token" not in r.json()  # 浏览器登录不把令牌交给页面脚本
    cookies = r.headers.get_list("set-cookie")
    assert any(c.startswith("ba_session=") and "HttpOnly" in c and "SameSite=lax" in c for c in cookies)
    csrf = client.cookies.get("ba_csrf")
    assert csrf

    # 读操作只靠 Cookie
    assert client.get("/api/v1/auth/me").json()["user"]["user_id"] == "carol_owner"
    # 修改操作没带校验值：拒绝，并记进安全日志
    body = {"project_id": "p_csrf", "name": "CSRF"}
    assert client.post("/api/v1/projects", json=body).status_code == 403
    assert client.post("/api/v1/projects", json=body, headers={"X-CSRF-Token": "forged"}).status_code == 403
    assert client.post("/api/v1/projects", json=body, headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.app.state.store.list_security_events(kinds=["csrf_rejected"])

    # 退出：会话作废，Cookie 清掉
    client.post("/api/v1/auth/logout")
    assert client.get("/api/v1/auth/me").status_code == 401


def test_lockout_and_sso_state_are_shared_between_backends(tmp_path: Path) -> None:
    a = _plain_app(tmp_path, "shared.db")
    b = _plain_app(tmp_path, "shared.db")  # 第二台后端，同一个数据库
    for _ in range(5):
        assert a.post("/api/v1/auth/login", json={"username": "carol_owner", "password": "wrong"}).status_code == 401
    # 在 A 输错 5 次，B 也锁定
    assert b.post("/api/v1/auth/login", json={"username": "carol_owner", "password": PW}).status_code == 429

    # 统一登录：在 A 发起，回调落到 B 也能完成
    idp = make_idp()
    sa = make_app(tmp_path, idp, db_name="shared_sso.db")
    sb = make_app(tmp_path, idp, db_name="shared_sso.db")
    q = sso_start(sa)
    cb = idp_login(idp, q, "dana", sub="emp-d")
    sb.cookies.set("bitagent_sso_state", sa.cookies.get("bitagent_sso_state") or "", path="/api/v1/auth/sso")
    r = sb.get(cb, follow_redirects=False)
    assert r.headers["location"] == "/"
    assert sb.get("/api/v1/auth/me").json()["user"]["user_id"] == "dana"
    # 同一个登录请求不能用第二次
    assert "#sso_error=" in sa.get(cb, follow_redirects=False).headers["location"]


class _Sink:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []

    def send(self, msg: EmailMessage) -> None:
        self.sent.append(msg)


def test_mail_is_sent_once_even_with_two_workers(tmp_path: Path) -> None:
    client, h = _bootstrap(
        tmp_path, "mail_two.db", mail_config=MailConfig(backend="file", sender="ba@corp.example"),
        mail_sender=_Sink(), start_mail_worker=False,
    )
    try:
        store = client.app.state.store
        store.update_profile("bob_maintainer", email="bob@corp.example", email_verified=1)
        _offline_task(client, h["alice_dev"], "两台后端发信")
        due = store.due_emails("9999-01-01T00:00:00+00:00")
        assert len(due) == 1
        s1, s2 = _Sink(), _Sink()
        m1 = Mailer(store, MailConfig(backend="file", sender="ba@corp.example"), s1)
        m2 = Mailer(store, MailConfig(backend="file", sender="ba@corp.example"), s2)
        # 第二台领取不到第一台已领走的
        now = "9999-01-01T00:00:00+00:00"
        assert store.claim_email(due[0]["outbox_id"], now=now, lease_until="9999-01-01T00:05:00+00:00") is True
        assert store.claim_email(due[0]["outbox_id"], now=now, lease_until="9999-01-01T00:05:00+00:00") is False
        # 租期过了（进程中途退出），另一台可以接手，且只发一次
        store.mark_email(due[0]["outbox_id"], status="sending", attempts=0, next_attempt_at="2000-01-01T00:00:00+00:00")
        assert m1.process_once() + m2.process_once() == 1
        assert len(s1.sent) + len(s2.sent) == 1
        # 验证码限流也是共享的
        assert store.hit_rate_limit("mail:code:x", 60) == 0
        assert store.hit_rate_limit("mail:code:x", 60) > 0
    finally:
        client.__exit__(None, None, None)


def test_security_log_records_logins_admin_and_code_actions(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "seclog.db")
    try:
        carol = h["carol_owner"]
        client.post("/api/v1/auth/login", json={"username": "alice_dev", "password": "wrong"})
        client.post("/api/v1/auth/login", json={"username": "ghost", "password": "wrong"})
        client.cookies.clear()
        client.post("/api/v1/admin/users/dave_viewer/disable", headers=carol)
        created = _offline_task(client, h["alice_dev"], "安全日志任务")
        client.post(
            f"/api/v1/approvals/{created['approval']['approval_id']}/decide",
            headers=h["bob_maintainer"],
            json={"expected_version": 1, "decision": "APPROVED"},
        )
        tid = created["task"]["task_id"]
        client.post(f"/api/v1/tasks/{tid}/merge", headers=h["alice_dev"], json={"target_branch": "main"})

        def get(**params) -> list[dict]:
            r = client.get("/api/v1/admin/security-events", headers=carol, params=params)
            assert r.status_code == 200, r.text
            return r.json()["items"]

        failed = get(group="login", outcome="failed")
        assert {(e["username"], e["detail"]["reason"]) for e in failed} >= {
            ("alice_dev", "bad_credentials"), ("ghost", "bad_credentials"),
        }
        assert all(e["ip"] for e in failed)
        assert [e["target"] for e in get(group="admin")] == ["dave_viewer"]
        code = get(group="code")
        kinds = {(e["kind"], e["outcome"]) for e in code}
        assert ("approval_decide", "ok") in kinds
        assert any(e["kind"] == "task_merge" for e in code)
        assert [e["kind"] for e in get(user="bob_maintainer", group="code")] == ["approval_decide"]

        # 只有平台管理员能看
        assert client.get("/api/v1/admin/security-events", headers=h["bob_maintainer"]).status_code == 403
        assert client.get("/api/v1/admin/security-events?group=nope", headers=carol).status_code == 400
    finally:
        client.__exit__(None, None, None)


def test_a_page_showing_someone_else_cannot_act(tmp_path: Path) -> None:
    """同一浏览器换了账号，旧标签页还显示着原来的人：操作要被拒绝，而不是记到新账号头上。"""
    client, h = _bootstrap(tmp_path, "switched.db", start_maintenance=False)
    try:
        body = {"title": "标题标题", "body": "这是一条足够长的需求描述", "project_id": "proj_relay"}
        stale = {**h["bob_maintainer"], "X-BA-User": "alice_dev"}
        for r in (client.get("/api/v1/notifications", headers=stale),
                  client.post("/api/v1/projects/proj_relay/requirements", headers=stale, json=body)):
            assert r.status_code == 409 and r.json()["detail"]["code"] == "account_switched", r.text
        assert client.get("/api/v1/notifications", headers={**h["bob_maintainer"], "X-BA-User": "bob_maintainer"}).status_code == 200
    finally:
        client.__exit__(None, None, None)
