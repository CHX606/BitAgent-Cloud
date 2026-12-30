"""群提醒：把项目里的关键事件推到企业微信群、飞书群或自定义 Webhook。

- 每个项目可以配几个“群机器人”，各自选要推哪些事件；只有项目所有者能配置；
- 事件发生时和站内提醒一样先写进发件箱（webhook_outbox），由后台维护线程发送，失败按 1、5、15、60 分钟重试；
- 发送前先“领取”，多台后端不会重复推送；
- 地址有限制：企业微信只能是 qyapi.weixin.qq.com，飞书只能是 open.feishu.cn / open.larksuite.com，
  自定义 Webhook 必须是 https，且不能指向内网地址（BITAGENT_WEBHOOK_ALLOW_PRIVATE=true 可放开，仅限测试）；
- 机器人地址里带密钥，接口只返回打码后的地址。
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import socket
import time
from typing import Any, Callable
from urllib.parse import quote, urlparse

import httpx

from bit_agent.cloud.tls import shared_ssl_context

log = logging.getLogger(__name__)

KINDS = {"wecom": "企业微信群", "feishu": "飞书群", "generic": "自定义 Webhook"}
EVENT_LABELS = {
    "review_requested": "有补丁等待审批",
    "plan_review": "有技术方案等待审",
    "rejected": "任务被关闭",
    "verified": "验收通过",
    "verify_failed": "验收未通过",
    "merged": "合并进主干",
    "reverted": "已合并的改动被撤回",
    "bug": "有人提了缺陷单",
    "interrupted": "任务中断，或 Agent 没做完",
}
DEFAULT_EVENTS = ["review_requested", "plan_review", "rejected", "verify_failed", "merged", "reverted", "bug", "interrupted"]
OFFICIAL_HOSTS = {"wecom": {"qyapi.weixin.qq.com"}, "feishu": {"open.feishu.cn", "open.larksuite.com"}}
RETRY_MINUTES = (1, 5, 15, 60)
MAX_ATTEMPTS = 5


class WebhookError(Exception):
    def __init__(self, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _allow_private() -> bool:
    return os.getenv("BITAGENT_WEBHOOK_ALLOW_PRIVATE", "").strip().lower() in {"1", "true", "yes", "on"}


def _bad_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified


def _resolve(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return []
    return list(dict.fromkeys(str(info[4][0]).split("%")[0] for info in infos))


def _is_private(host: str) -> bool:
    addrs = _resolve(host)
    if not addrs:
        return True  # 解析不了的一律不发
    return any(_bad_ip(ipaddress.ip_address(a)) for a in addrs)


def pinned_target(url: str) -> tuple[str, dict[str, str], dict[str, Any]]:
    """解析一次域名、检查地址，然后直接连这个 IP（证书仍按原域名校验）。

    这样“检查时指向外网、真正发送时改指向内网”（DNS 重绑定）就钻不了空子。
    """
    u = urlparse(url)
    host = (u.hostname or "").lower()
    addrs = _resolve(host)
    if not addrs:
        raise WebhookError("机器人地址的域名解析不了", status=502)
    official = any(host in hosts for hosts in OFFICIAL_HOSTS.values())  # 官方域名不查（有的网络用代理“假 IP”）
    if not official and not _allow_private() and any(_bad_ip(ipaddress.ip_address(a)) for a in addrs):
        raise WebhookError("不能推送到内网地址")
    ip = addrs[0]
    netloc_ip = f"[{ip}]" if ":" in ip else ip
    if u.port:
        netloc_ip += f":{u.port}"
    target = u._replace(netloc=netloc_ip).geturl()
    host_header = host + (f":{u.port}" if u.port else "")
    return target, {"Host": host_header}, {"sni_hostname": host}


def validate_url(kind: str, url: str, *, resolve: bool = True) -> str:
    url = url.strip()
    if kind not in KINDS:
        raise WebhookError("不认识的群机器人类型")
    u = urlparse(url)
    if u.scheme != "https" or not u.hostname or u.username or u.password:
        raise WebhookError("机器人地址必须是 https 开头的完整网址")
    host = u.hostname.lower()
    if kind in OFFICIAL_HOSTS:
        if host not in OFFICIAL_HOSTS[kind]:
            raise WebhookError(f"{KINDS[kind]}机器人的地址应该是 {'、'.join(sorted(OFFICIAL_HOSTS[kind]))} 开头")
    elif resolve and not _allow_private() and (host == "localhost" or _is_private(host)):
        raise WebhookError("不能推送到内网地址")
    return url


def mask_url(url: str) -> str:
    u = urlparse(url)
    tail = (u.query or u.path)[-4:]
    return f"{u.scheme}://{u.hostname}/…{tail}"


def _encode(body: dict[str, Any]) -> bytes:
    """发出去的就是这串字节，签名也对它算：两边各自序列化一遍的话，差一个空格对方就验不过。"""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


def _clip_bytes(text: str, limit: int) -> str:
    raw = text.encode()
    return text if len(raw) <= limit else raw[: max(0, limit - 3)].decode("utf-8", "ignore") + "…"


def build_payload(kind: str, event: dict[str, Any], secret: str = "") -> tuple[dict[str, Any], dict[str, str]]:
    """按平台格式组装消息，返回 (请求体, 额外请求头)。"""
    lines = [str(event["title"])]
    if event.get("body"):
        lines.append(str(event["body"]))
    if event.get("link"):
        lines.append(str(event["link"]))
    text = "\n".join(lines)
    if kind == "wecom":
        md = f"**{event['title']}**"
        link = f"\n[打开任务]({event['link']})" if event.get("link") else ""
        if event.get("body"):
            md += f"\n> {event['body']}"
        md = _clip_bytes(md, 4096 - len(link.encode())) + link  # 企业微信最多收 4096 字节，超了整条拒收
        return {"msgtype": "markdown", "markdown": {"content": md}}, {}
    if kind == "feishu":
        body: dict[str, Any] = {"msg_type": "text", "content": {"text": text}}
        if secret:
            ts = str(int(time.time()))
            sign = base64.b64encode(
                hmac.new(f"{ts}\n{secret}".encode(), b"", hashlib.sha256).digest()
            ).decode()
            body.update({"timestamp": ts, "sign": sign})
        return body, {}
    body = {
        "event": event.get("event"),
        "project_id": event.get("project_id"),
        "task_id": event.get("task_id"),
        "title": event["title"],
        "text": event.get("body") or "",
        "link": event.get("link") or "",
        "sent_at": datetime.now(UTC).isoformat(),
    }
    headers = {}
    if secret:
        headers["X-BitAgent-Signature"] = "sha256=" + hmac.new(secret.encode(), _encode(body), hashlib.sha256).hexdigest()
    return body, headers


def _check_response(kind: str, resp: httpx.Response) -> None:
    if resp.status_code >= 300:
        raise WebhookError(f"对方返回 HTTP {resp.status_code}", status=502)
    if kind in ("wecom", "feishu"):
        try:
            data = resp.json()
        except ValueError:
            return
        code = data.get("errcode", data.get("code", data.get("StatusCode", 0)))
        if code not in (0, None):
            raise WebhookError(f"对方拒绝了消息：{data.get('errmsg') or data.get('msg') or code}", status=502)


class WebhookDispatcher:
    def __init__(self, store: Any, *, web_base: str, post: Callable[..., httpx.Response] | None = None) -> None:
        self.store = store
        self.web_base = web_base.rstrip("/")
        self._post = post or self._http_post

    @staticmethod
    def _http_post(url: str, *, json_body: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
        target, extra, ext = pinned_target(url)
        with httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0), follow_redirects=False, verify=shared_ssl_context()) as c:
            return c.post(target, content=_encode(json_body),
                          headers={"Content-Type": "application/json", **headers, **extra}, extensions=ext)

    def link(self, task_id: str, event: str, project_id: str = "") -> str:
        if not task_id:
            return ""
        where = f"p={quote(project_id)}&" if project_id else ""
        return f"{self.web_base}/?{where}task={task_id}" + ("&panel=changes" if event == "review_requested" else "")

    def send(self, hook: dict[str, Any], event: dict[str, Any]) -> None:
        url = validate_url(hook["kind"], hook["url"])  # 发送时再查一次（域名可能被改指向内网）
        body, headers = build_payload(hook["kind"], {**event, "link": self.link(event.get("task_id", ""), event.get("event", ""), hook.get("project_id", ""))},
                                      hook.get("secret") or "")
        try:
            resp = self._post(url, json_body=body, headers=headers)
        except httpx.HTTPError as exc:
            raise WebhookError(f"连不上：{exc.__class__.__name__}", status=502) from exc
        _check_response(hook["kind"], resp)

    def process_once(self, limit: int = 20) -> int:
        now = datetime.now(UTC)
        sent = 0
        for row in self.store.due_webhook_events(now.isoformat(), limit):
            if not self.store.claim_webhook_event(
                row["outbox_id"], now=now.isoformat(), lease_until=(now + timedelta(minutes=5)).isoformat()
            ):
                continue
            hook = self.store.get_webhook(row["webhook_id"])
            attempts = int(row["attempts"]) + 1
            if not hook or not int(hook["enabled"]):
                self.store.mark_webhook_event(row["outbox_id"], status="skipped", attempts=attempts)
                continue
            try:
                self.send(hook, json.loads(row["payload_json"]))
            except Exception as exc:  # noqa: BLE001
                err = str(exc)[:300]
                if attempts >= MAX_ATTEMPTS:
                    self.store.mark_webhook_event(row["outbox_id"], status="failed", attempts=attempts, error=err)
                else:
                    wait = RETRY_MINUTES[min(attempts - 1, len(RETRY_MINUTES) - 1)]
                    self.store.mark_webhook_event(
                        row["outbox_id"], status="pending", attempts=attempts, error=err,
                        next_attempt_at=(now + timedelta(minutes=wait)).isoformat(),
                    )
                self.store.set_webhook_result(hook["webhook_id"], ok=False, error=err)
                log.warning("群提醒发送失败：%s", err)
                continue
            self.store.mark_webhook_event(row["outbox_id"], status="sent", attempts=attempts)
            self.store.set_webhook_result(hook["webhook_id"], ok=True)
            sent += 1
        return sent


def hook_out(h: dict[str, Any]) -> dict[str, Any]:
    return {
        "webhook_id": h["webhook_id"],
        "kind": h["kind"],
        "kind_label": KINDS.get(h["kind"], h["kind"]),
        "name": h["name"],
        "url_masked": mask_url(h["url"]),
        "has_secret": bool(h.get("secret")),
        "events": json.loads(h["events_json"] or "[]"),
        "enabled": bool(int(h["enabled"])),
        "last_ok": None if h.get("last_ok") is None else bool(int(h["last_ok"])),
        "last_error": h.get("last_error") or "",
        "last_sent_at": h.get("last_sent_at"),
        "created_at": h["created_at"],
    }
