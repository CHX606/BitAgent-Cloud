"""邮件提醒。

- 站内提醒产生时，按收件人的设置在同一个事务里写进发件箱（email_outbox）；
- 后台线程定时取出到期的邮件发送，失败按 1、5、15、60 分钟退避重试，5 次后标记失败；
- 收件地址必须先验证：发 6 位验证码到新地址，输对了才生效；可以限定只允许公司邮箱域名；
- 邮件只发纯文本，标题去掉换行，正文附上直达任务的链接。

发信方式由 BITAGENT_MAIL_BACKEND 决定：smtp（公司邮件服务器）、file（写成 .eml 文件，本机演示用），
不填则不发邮件，只有站内提醒。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
import hashlib
import hmac
import logging
import os
import re
import secrets
import smtplib
import ssl
import threading
from typing import Any, Protocol
from urllib.parse import urlencode

from bit_agent.cloud.paths import resolve_cloud_path

log = logging.getLogger(__name__)

RETRY_MINUTES = (1, 5, 15, 60)
MAX_ATTEMPTS = 5
CODE_TTL = timedelta(minutes=15)
CODE_MAX_TRIES = 5
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

KIND_LABELS = {
    "assigned": "派给我的任务",
    "review_requested": "待我审批的补丁",
    "vote": "我的任务有人批准（还差人）",
    "rejected": "我的任务被关闭",
    "verified": "我的任务验收通过",
    "verify_failed": "我的任务验收未通过",
    "interrupted": "我的任务中断，或 Agent 没做完",
    "task_note": "待开始的任务里有人留言",
    "requirement": "需求评审和拆解",
    "plan_review": "技术方案待审和结果",
    "question": "Agent 有问题等我回答",
    "bug": "缺陷单",
    "nudge": "催办：事情等我处理太久了",
    "membership": "我被加入、移出项目或改了角色",
    "merged": "项目里有改动合进主干",
    "platform": "平台运维：备份失败等（只发给管理员）",
}


class MailError(Exception):
    def __init__(self, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class MailConfig:
    backend: str = ""  # smtp | file | ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_security: str = "starttls"  # starttls | ssl | none
    sender: str = ""
    sender_name: str = "BitAgent"
    mail_dir: str = "workspaces_runtime/mail_outbox"
    allowed_domains: list[str] = field(default_factory=list)
    web_base: str = "http://127.0.0.1:5174"
    poll_seconds: float = 5.0

    @property
    def enabled(self) -> bool:
        if self.backend == "smtp":
            return bool(self.smtp_host and self.sender)
        return self.backend == "file"

    @classmethod
    def from_env(cls) -> "MailConfig":
        domains = os.getenv("BITAGENT_MAIL_ALLOWED_DOMAINS", "").strip() or os.getenv(
            "BITAGENT_SSO_ALLOWED_DOMAINS", ""
        )
        security = os.getenv("BITAGENT_SMTP_SECURITY", "").strip().lower() or "starttls"
        default_port = {"ssl": 465, "none": 25}.get(security, 587)
        return cls(
            backend=os.getenv("BITAGENT_MAIL_BACKEND", "").strip().lower(),
            smtp_host=os.getenv("BITAGENT_SMTP_HOST", "").strip(),
            smtp_port=int(os.getenv("BITAGENT_SMTP_PORT", "").strip() or default_port),
            smtp_user=os.getenv("BITAGENT_SMTP_USER", "").strip(),
            smtp_password=os.getenv("BITAGENT_SMTP_PASSWORD", ""),
            smtp_security=security,
            sender=os.getenv("BITAGENT_MAIL_FROM", "").strip(),
            sender_name=os.getenv("BITAGENT_MAIL_FROM_NAME", "").strip() or "BitAgent",
            mail_dir=os.getenv("BITAGENT_MAIL_DIR", "").strip() or "workspaces_runtime/mail_outbox",
            allowed_domains=[d.strip().lower().lstrip("@") for d in domains.split(",") if d.strip()],
            web_base=(os.getenv("BITAGENT_WEB_BASE_URL", "").strip() or "http://127.0.0.1:5174").rstrip("/"),
        )


class Sender(Protocol):
    def send(self, msg: EmailMessage) -> None: ...


class SMTPSender:
    def __init__(self, cfg: MailConfig) -> None:
        self.cfg = cfg

    def send(self, msg: EmailMessage) -> None:
        c = self.cfg
        if c.smtp_security == "ssl":
            server: smtplib.SMTP = smtplib.SMTP_SSL(c.smtp_host, c.smtp_port, timeout=15, context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(c.smtp_host, c.smtp_port, timeout=15)
        with server:
            if c.smtp_security == "starttls":
                server.starttls(context=ssl.create_default_context())
            if c.smtp_user:
                server.login(c.smtp_user, c.smtp_password)
            server.send_message(msg)


class FileSender:
    """本机演示：每封邮件写成一个 .eml 文件，可以直接用邮件客户端打开。"""

    def __init__(self, cfg: MailConfig) -> None:
        self.dir = resolve_cloud_path(cfg.mail_dir)

    def send(self, msg: EmailMessage) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        name = f"{_now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.eml"
        (self.dir / name).write_bytes(bytes(msg))


def make_sender(cfg: MailConfig) -> Sender | None:
    if not cfg.enabled:
        return None
    return SMTPSender(cfg) if cfg.backend == "smtp" else FileSender(cfg)


def _one_line(text: str, limit: int = 180) -> str:
    return re.sub(r"[\r\n\t]+", " ", text).strip()[:limit]


def _code_hash(user_id: str, email: str, code: str) -> str:
    return hashlib.sha256(f"{user_id}|{email.lower()}|{code}".encode()).hexdigest()


class Mailer:
    def __init__(self, store: Any, cfg: MailConfig, sender: Sender | None = None) -> None:
        self.store = store
        self.cfg = cfg
        self.sender = sender if sender is not None else make_sender(cfg)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return self.sender is not None

    # ----- 组装 -----

    def task_link(self, task_id: str, kind: str = "", project_id: str = "") -> str:
        q = {**({"p": project_id} if project_id else {}), "task": task_id}
        if kind in ("review_requested", "vote"):
            q["panel"] = "changes"
        return f"{self.cfg.web_base}/?{urlencode(q)}"

    def build(self, to_addr: str, subject: str, text: str) -> EmailMessage:
        msg = EmailMessage()
        msg["Subject"] = _one_line(subject)
        msg["From"] = formataddr((self.cfg.sender_name, self.cfg.sender or "bitagent@localhost"))
        msg["To"] = to_addr
        msg["Message-ID"] = make_msgid(domain=(self.cfg.sender.split("@")[-1] if "@" in self.cfg.sender else None))
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content(text)
        return msg

    def compose(self, row: dict[str, Any]) -> EmailMessage:
        lines = [str(row["subject"])]
        if row.get("body"):
            lines += ["", str(row["body"])]
        if row.get("task_id"):
            lines += ["", f"打开任务：{self.task_link(str(row['task_id']), str(row['kind']), str(row.get('project_id') or ''))}"]
        elif row.get("ref_id"):  # 需求相关的提醒，包括催验收
            q = urlencode({"p": row.get("project_id") or "", "view": "requirements", "req": row["ref_id"]})
            lines += ["", f"打开需求：{self.cfg.web_base}/?{q}"]
        lines += ["", "——", "这是 BitAgent 自动发送的提醒。不想收到这类邮件，可以在“账号设置”里关掉。"]
        return self.build(str(row["to_addr"]), f"[BitAgent] {row['subject']}", "\n".join(lines))

    # ----- 发件箱 -----

    def process_once(self, limit: int = 20) -> int:
        """发送到期的邮件，返回成功封数。"""
        if not self.sender:
            return 0
        sent = 0
        now = _now()
        for row in self.store.due_emails(now.isoformat(), limit):
            # 多台后端同时跑时，先领取再发，避免同一封发两次；租期 5 分钟，进程中途退出后会被别的后端接手
            if not self.store.claim_email(
                row["outbox_id"], now=now.isoformat(), lease_until=(now + timedelta(minutes=5)).isoformat()
            ):
                continue
            attempts = int(row["attempts"]) + 1
            try:
                self.sender.send(self.compose(row))
            except Exception as exc:  # noqa: BLE001 - 发信失败的原因多种多样，统一记下重试
                if attempts >= MAX_ATTEMPTS:
                    self.store.mark_email(row["outbox_id"], status="failed", attempts=attempts, error=str(exc))
                else:
                    wait = RETRY_MINUTES[min(attempts - 1, len(RETRY_MINUTES) - 1)]
                    self.store.mark_email(
                        row["outbox_id"], status="pending", attempts=attempts,
                        next_attempt_at=(_now() + timedelta(minutes=wait)).isoformat(), error=str(exc),
                    )
                log.warning("邮件发送失败（第 %s 次）：%s", attempts, exc)
                continue
            self.store.mark_email(row["outbox_id"], status="sent", attempts=attempts)
            sent += 1
        return sent

    def start(self) -> None:
        if not self.sender or self._thread:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="bitagent-mailer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.process_once()
            except Exception:  # noqa: BLE001
                log.exception("发件箱处理出错")
            self._stop.wait(self.cfg.poll_seconds)

    # ----- 直接发送（验证码、测试邮件） -----

    def _throttle(self, key: str, seconds: int = 60) -> None:
        # 计时存在数据库里，多台后端共用同一个限制
        left = self.store.hit_rate_limit(f"mail:{key}", seconds)
        if left:
            raise MailError(f"发得太频繁了，请 {left} 秒后再试", status=429)

    def _send_now(self, msg: EmailMessage) -> None:
        if not self.sender:
            raise MailError("管理员还没有配置发信服务", status=409)
        try:
            self.sender.send(msg)
        except Exception as exc:  # noqa: BLE001
            log.warning("邮件发送失败：%s", exc)
            raise MailError("邮件发送失败，请检查地址或稍后再试", status=502) from exc

    def check_address(self, email: str) -> str:
        email = email.strip()
        if len(email) > 200 or not EMAIL_RE.match(email):
            raise MailError("邮箱地址格式不对")
        if self.cfg.allowed_domains and email.rsplit("@", 1)[1].lower() not in self.cfg.allowed_domains:
            raise MailError(f"只能使用公司邮箱（{'、'.join('@' + d for d in self.cfg.allowed_domains)}）")
        return email

    def request_verification(self, user_id: str, email: str) -> None:
        email = self.check_address(email)
        self._throttle(f"code:{user_id}")
        code = f"{secrets.randbelow(1_000_000):06d}"
        self.store.update_profile(
            user_id,
            pending_email=email,
            pending_code_hash=_code_hash(user_id, email, code),
            pending_expires_at=(_now() + CODE_TTL).isoformat(),
            pending_attempts=0,
        )
        text = (
            f"你的 BitAgent 邮箱验证码是：{code}\n\n15 分钟内有效。"
            "\n\n如果不是你本人操作，忽略这封邮件即可。"
        )
        self._send_now(self.build(email, "[BitAgent] 邮箱验证码", text))

    def confirm(self, user_id: str, code: str) -> str:
        prof = self.store.get_profile(user_id)
        pending = str(prof.get("pending_email") or "")
        if not pending or not prof.get("pending_code_hash"):
            raise MailError("没有待验证的邮箱，请先发送验证码")
        if datetime.fromisoformat(str(prof["pending_expires_at"])) <= _now():
            raise MailError("验证码已过期，请重新发送")
        tries = int(prof.get("pending_attempts") or 0) + 1
        if tries > CODE_MAX_TRIES:
            self.store.update_profile(user_id, pending_code_hash="", pending_attempts=tries)
            raise MailError("输错次数太多，请重新发送验证码", status=429)
        if not hmac.compare_digest(_code_hash(user_id, pending, code.strip()), str(prof["pending_code_hash"])):
            self.store.update_profile(user_id, pending_attempts=tries)
            raise MailError("验证码不对")
        self.store.update_profile(
            user_id, email=pending, email_verified=1, pending_email="", pending_code_hash="",
            pending_expires_at="", pending_attempts=0,
        )
        return pending

    def send_test(self, user_id: str) -> str:
        prof = self.store.get_profile(user_id)
        if not prof.get("email") or not int(prof.get("email_verified") or 0):
            raise MailError("请先验证邮箱")
        self._throttle(f"test:{user_id}")
        text = "这是一封测试邮件。能看到它，说明 BitAgent 的邮件提醒可以送到你这里。"
        self._send_now(self.build(str(prof["email"]), "[BitAgent] 测试邮件", text))
        return str(prof["email"])


def adopt_sso_email(store: Any, user_id: str, claims: dict[str, Any], allowed_domains: list[str]) -> None:
    """公司统一登录带来的邮箱已由公司验证过：本人还没设置邮箱时直接用它。"""
    email = str(claims.get("email") or "").strip()
    verified = claims.get("email_verified")
    if not email or verified is False or str(verified).lower() == "false" or not EMAIL_RE.match(email):
        return
    if allowed_domains and email.rsplit("@", 1)[1].lower() not in allowed_domains:
        return
    if store.get_profile(user_id).get("email"):
        return
    store.update_profile(user_id, email=email, email_verified=1)

