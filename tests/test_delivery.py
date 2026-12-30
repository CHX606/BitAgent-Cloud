"""邮件和群提醒真的发出去、对方真的收得到：起真实的 SMTP 服务和 HTTPS 接收端，走完整的网络收发。

别的测试用假的发送函数，查不出“签名和实际发出的内容对不上”“TLS 握手失败”这类只有真发才会露出来的问题。
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
import email
from email import policy
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import re
import socketserver
import ssl
import threading
import time
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
import pytest

from bit_agent.cloud import tls, webhooks as wh
from bit_agent.cloud.mailer import MailConfig
from tests.test_rbac_worktree_and_relay import _bootstrap, _offline_task

PID = "proj_relay"
SMTP_USER, SMTP_PASS = "robot@corp.example", "test-only-pass"


@pytest.fixture(scope="module")
def cert(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """本机自签证书（localhost / 127.0.0.1），只在测试里当作可信。"""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    c = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .sign(key, hashes.SHA256())
    )
    p = tmp_path_factory.mktemp("cert") / "local.pem"
    p.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        + c.public_bytes(serialization.Encoding.PEM)
    )
    return p


class SmtpBox(socketserver.ThreadingTCPServer):
    """够用的 SMTP 服务：EHLO / STARTTLS / AUTH PLAIN、LOGIN / MAIL / RCPT / DATA。"""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, security: str, cert: Path) -> None:
        super().__init__(("127.0.0.1", 0), _SmtpHandler)
        self.security, self.mails, self.reject = security, [], 0
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cert)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self) -> int:
        return self.server_address[1]


class _SmtpHandler(socketserver.BaseRequestHandler):
    server: SmtpBox

    def handle(self) -> None:
        sock = self.request
        secure = self.server.security == "ssl"
        if secure:
            sock = self.server.ctx.wrap_socket(sock, server_side=True)
        f = sock.makefile("rb")
        say = lambda s: sock.sendall(s.encode() + b"\r\n")  # noqa: E731
        authed, rcpt = False, []
        say("220 local")
        while line := f.readline():
            text = line.decode("utf-8", "replace").strip()
            cmd = text.upper()
            if cmd.startswith("EHLO"):
                more = [] if secure or self.server.security == "none" else ["STARTTLS"]
                for x in ["local", *more, "8BITMIME"]:
                    say(f"250-{x}")
                say("250 AUTH PLAIN LOGIN")
            elif cmd == "STARTTLS":
                say("220 go")
                sock = self.server.ctx.wrap_socket(sock, server_side=True)
                f, secure = sock.makefile("rb"), True
            elif cmd.startswith("AUTH PLAIN"):
                got = base64.b64decode(text.split()[2]).split(b"\0")[1:]
                authed = got == [SMTP_USER.encode(), SMTP_PASS.encode()]
                say("235 ok" if authed else "535 bad credentials")
            elif cmd.startswith("MAIL FROM"):
                if self.server.reject > 0:
                    self.server.reject -= 1
                    say("451 busy, try later")
                else:
                    say("250 ok" if authed else "530 auth first")
            elif cmd.startswith("RCPT TO"):
                rcpt.append(re.search(r"<(.+?)>", text)[1])
                say("250 ok")
            elif cmd == "DATA":
                say("354 go")
                raw = b""
                while (ln := f.readline()) != b".\r\n":
                    raw += ln[1:] if ln.startswith(b"..") else ln
                self.server.mails.append((secure, rcpt, email.message_from_bytes(raw, policy=policy.default)))
                rcpt = []
                say("250 stored")
            elif cmd == "QUIT":
                say("221 bye")
                return
            else:
                say("250 ok")


@pytest.mark.parametrize("security", ["starttls", "ssl", "none"])
def test_mail_really_arrives(tmp_path: Path, cert: Path, security: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    box = SmtpBox(security, cert)
    cfg = MailConfig(backend="smtp", smtp_host="localhost" if security != "none" else "127.0.0.1", smtp_port=box.port,
                     smtp_user=SMTP_USER, smtp_password=SMTP_PASS, smtp_security=security, sender=SMTP_USER,
                     sender_name="研发平台", web_base="https://agent.corp.example")
    client, h = _bootstrap(tmp_path, f"smtp_{security}.db", mail_config=cfg, start_mail_worker=False, start_maintenance=False)
    try:
        bob, mailer = h["bob_maintainer"], client.app.state.mailer
        r = client.post("/api/v1/me/email", headers=bob, json={"email": "bob@corp.example"})
        assert r.status_code == 200, r.text
        secure, rcpt, msg = box.mails[-1]
        assert secure is (security != "none") and rcpt == ["bob@corp.example"]
        assert "研发平台" in msg["From"]
        code = re.search(r"验证码是：(\d{6})", msg.get_content())[1]
        assert client.post("/api/v1/me/email/verify", headers=bob, json={"code": code}).status_code == 200

        # 任务待审批：邮件标题、正文是中文，链接点得开
        t = _offline_task(client, h["alice_dev"], "修复负数截断 “边界”")["task"]
        box.reject = 1  # 对方临时拒收一次
        assert mailer.process_once() == 0
        store = client.app.state.store
        assert store.email_stats() == {"pending": 1}
        with store.session() as db:
            db.execute("UPDATE email_outbox SET next_attempt_at = '2000'")
        assert mailer.process_once() == 1 and mailer.process_once() == 0
        _, rcpt, msg = box.mails[-1]
        assert rcpt == ["bob@corp.example"] and "修复负数截断 “边界”" in msg["Subject"]
        assert f"https://agent.corp.example/?p={PID}&task={t['task_id']}&panel=changes" in msg.get_content()

        # 密码错：说清楚没发出去，不能装作成功
        cfg.smtp_password = "wrong"
        r = client.post("/api/v1/me/email/test", headers=bob)
        assert r.status_code == 502 and "发送失败" in r.json()["detail"]
    finally:
        client.__exit__(None, None, None)
        box.shutdown()
        box.server_close()


class _Hook(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.got.append((self.headers, raw))  # type: ignore[attr-defined]
        code, body = self.server.replies.pop(0) if self.server.replies else (200, {"ok": True})  # type: ignore[attr-defined]
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_: Any) -> None:
        pass


@pytest.fixture
def hook_server(cert: Path, monkeypatch: pytest.MonkeyPatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Hook)
    srv.got, srv.replies = [], []  # type: ignore[attr-defined]
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    trust = ssl.create_default_context(cafile=str(cert))
    monkeypatch.setattr(wh, "shared_ssl_context", lambda: trust)
    monkeypatch.setenv("BITAGENT_WEBHOOK_ALLOW_PRIVATE", "true")
    yield srv
    srv.shutdown()
    srv.server_close()


def test_webhook_really_arrives_and_signature_checks_out(tmp_path: Path, hook_server) -> None:
    client, h = _bootstrap(tmp_path, "hook.db", start_maintenance=False)
    try:
        carol, store = h["carol_owner"], client.app.state.store
        url = f"https://localhost:{hook_server.server_address[1]}/in"
        r = client.post(f"/api/v1/projects/{PID}/webhooks", headers=carol, json={
            "kind": "generic", "name": "值班系统", "url": url, "secret": "s3cret", "events": ["review_requested"]})
        assert r.status_code == 200, r.text
        hook_server.got.clear()
        t = _offline_task(client, h["alice_dev"], "修复“截断” 问题")["task"]
        disp = wh.WebhookDispatcher(store, web_base="https://agent.corp.example")
        hook_server.replies = [(500, {})]
        assert disp.process_once() == 0  # 对方出错：留着重试
        with store.session() as db:
            db.execute("UPDATE webhook_outbox SET next_attempt_at = '2000'")
        assert disp.process_once() == 1 and disp.process_once() == 0

        headers, raw = hook_server.got[-1]
        body = json.loads(raw)
        assert body["task_id"] == t["task_id"] and "修复“截断” 问题" in body["title"] and body["link"].endswith("panel=changes")
        # 接收方只能对收到的原始字节验签
        assert headers["X-BitAgent-Signature"] == "sha256=" + hmac.new(b"s3cret", raw, hashlib.sha256).hexdigest()
        assert headers["Host"].startswith("localhost:")
    finally:
        client.__exit__(None, None, None)


def test_untrusted_certificate_is_refused(hook_server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wh, "shared_ssl_context", tls.shared_ssl_context)
    d = wh.WebhookDispatcher(None, web_base="https://x")
    hook = {"kind": "generic", "url": f"https://localhost:{hook_server.server_address[1]}/in", "secret": "", "project_id": "p"}
    with pytest.raises(wh.WebhookError, match="连不上"):
        d.send(hook, {"title": "t"})
    assert not hook_server.got


def test_long_messages_fit_the_platform_limits() -> None:
    body, _ = wh.build_payload("wecom", {"title": "仓库损坏" * 10, "body": "损坏说明" * 1500, "link": "https://a/?task=1"})
    content = body["markdown"]["content"]
    assert len(content.encode()) <= 4096 and content.endswith("[打开任务](https://a/?task=1)")
