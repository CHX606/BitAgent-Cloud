"""邮件提醒：验证邮箱、按设置排队、发送重试和直达链接。"""

from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path
import re

from bit_agent.cloud.mailer import MailConfig
from tests.test_rbac_worktree_and_relay import _bootstrap, _offline_task

S = "/api/v1/me/notification-settings"


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []
        self.fail = 0

    def send(self, msg: EmailMessage) -> None:
        if self.fail:
            self.fail -= 1
            raise OSError("smtp down")
        self.sent.append(msg)


def _app(tmp_path: Path, name: str, **cfg):
    sender = FakeSender()
    client, h = _bootstrap(
        tmp_path, name,
        mail_config=MailConfig(backend="file", sender="bitagent@corp.example", web_base="https://ba.corp", **cfg),
        mail_sender=sender,
        start_mail_worker=False,
    )
    return client, h, sender


def _code(msg: EmailMessage) -> str:
    m = re.search(r"(\d{6})", msg.get_content())
    assert m
    return m.group(1)


def _verify(client, headers, sender: FakeSender, email: str) -> None:
    r = client.post("/api/v1/me/email", headers=headers, json={"email": email})
    assert r.status_code == 200, r.text
    assert r.json()["pending_email"] == email and r.json()["email"] == ""
    r = client.post("/api/v1/me/email/verify", headers=headers, json={"code": _code(sender.sent[-1])})
    assert r.status_code == 200, r.text
    assert r.json()["email"] == email


def test_verify_address_before_use(tmp_path: Path) -> None:
    client, h, sender = _app(tmp_path, "mail_verify.db", allowed_domains=["corp.example"])
    try:
        bob = h["bob_maintainer"]
        s = client.get(S, headers=bob).json()
        assert s["mail_available"] and s["email"] == "" and "review_requested" in s["kinds"] and "vote" not in s["kinds"]

        # 只能用公司邮箱、格式要对
        assert client.post("/api/v1/me/email", headers=bob, json={"email": "bob@gmail.com"}).status_code == 400
        assert client.post("/api/v1/me/email", headers=bob, json={"email": "bob\n@corp.example"}).status_code == 400

        r = client.post("/api/v1/me/email", headers=bob, json={"email": "bob@corp.example"})
        assert r.status_code == 200
        assert sender.sent[-1]["To"] == "bob@corp.example"
        # 60 秒内不能连发
        assert client.post("/api/v1/me/email", headers=bob, json={"email": "bob@corp.example"}).status_code == 429
        # 输错不生效，别人拿不到验证码也确认不了
        assert client.post("/api/v1/me/email/verify", headers=bob, json={"code": "000000" if _code(sender.sent[-1]) != "000000" else "111111"}).status_code == 400
        assert client.post("/api/v1/me/email/verify", headers=h["alice_dev"], json={"code": _code(sender.sent[-1])}).status_code == 400
        r = client.post("/api/v1/me/email/verify", headers=bob, json={"code": _code(sender.sent[-1])})
        assert r.status_code == 200 and r.json()["email"] == "bob@corp.example"

        # 测试邮件
        r = client.post("/api/v1/me/email/test", headers=bob)
        assert r.status_code == 200 and sender.sent[-1]["Subject"] == "[BitAgent] 测试邮件"
        assert client.post("/api/v1/me/email/test", headers=h["alice_dev"]).status_code == 400

        # 不认识的提醒类型被拒
        assert client.put(S, headers=bob, json={"email_enabled": True, "kinds": ["hack"]}).status_code == 400
    finally:
        client.__exit__(None, None, None)


def test_verify_code_attempt_limit(tmp_path: Path) -> None:
    client, h, sender = _app(tmp_path, "mail_tries.db")
    try:
        alice = h["alice_dev"]
        client.post("/api/v1/me/email", headers=alice, json={"email": "alice@corp.example"})
        real = _code(sender.sent[-1])
        wrong = "123456" if real != "123456" else "654321"
        for _ in range(5):
            assert client.post("/api/v1/me/email/verify", headers=alice, json={"code": wrong}).status_code == 400
        # 第 6 次即使输对也作废，必须重发
        assert client.post("/api/v1/me/email/verify", headers=alice, json={"code": real}).status_code == 429
        assert client.get(S, headers=alice).json()["email"] == ""
    finally:
        client.__exit__(None, None, None)


def test_notifications_are_emailed_per_settings(tmp_path: Path) -> None:
    client, h, sender = _app(tmp_path, "mail_flow.db")
    store, mailer = client.app.state.store, client.app.state.mailer
    try:
        _verify(client, h["bob_maintainer"], sender, "bob@corp.example")
        _verify(client, h["alice_dev"], sender, "alice@corp.example")
        _verify(client, h["carol_owner"], sender, "carol@corp.example")
        # Carol 关掉邮件提醒
        client.put(S, headers=h["carol_owner"], json={"email_enabled": False, "kinds": ["review_requested"]})
        sender.sent.clear()

        created = _offline_task(client, h["alice_dev"], "邮件提醒测试任务")
        tid = created["task"]["task_id"]
        assert mailer.process_once() == 1  # 只有 Bob：Carol 关了，发起人自己不提醒
        msg = sender.sent[-1]
        assert msg["To"] == "bob@corp.example"
        assert msg["Subject"] == "[BitAgent] 待你审批：邮件提醒测试任务"
        assert f"https://ba.corp/?p=proj_relay&task={tid}&panel=changes" in msg.get_content()
        assert mailer.process_once() == 0  # 不会重复发

        # 驳回：发起人收到邮件，正文带驳回原因
        aid = created["approval"]["approval_id"]
        r = client.post(
            f"/api/v1/approvals/{aid}/decide",
            headers=h["bob_maintainer"],
            json={"expected_version": 1, "decision": "REJECTED", "comment": "边界条件没覆盖"},
        )
        assert r.status_code == 200, r.text
        sender.fail = 1  # 第一次发信失败，稍后重试
        assert mailer.process_once() == 0
        row = store.list_emails("alice_dev")[0]
        assert row["status"] == "pending" and int(row["attempts"]) == 1 and "smtp down" in row["last_error"]
        store.mark_email(row["outbox_id"], status="pending", attempts=1, next_attempt_at="2000-01-01T00:00:00+00:00")
        assert mailer.process_once() == 1
        assert "边界条件没覆盖" in sender.sent[-1].get_content()
        items = client.get("/api/v1/me/emails", headers=h["alice_dev"]).json()["items"]
        assert items[0]["status"] == "sent"
    finally:
        client.__exit__(None, None, None)


def test_no_mail_backend_means_in_app_only(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "mail_off.db", mail_config=MailConfig(), start_mail_worker=False)
    try:
        s = client.get(S, headers=h["bob_maintainer"]).json()
        assert s["mail_available"] is False
        r = client.post("/api/v1/me/email", headers=h["bob_maintainer"], json={"email": "bob@corp.example"})
        assert r.status_code == 409
        _offline_task(client, h["alice_dev"], "没有发信服务")
        assert client.app.state.store.email_stats() == {}
    finally:
        client.__exit__(None, None, None)
