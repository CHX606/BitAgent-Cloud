"""群提醒：企业微信 / 飞书 / 自定义 Webhook。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from pathlib import Path

import httpx
import pytest

from bit_agent.cloud import webhooks as wh
from tests.test_rbac_worktree_and_relay import _bootstrap, _offline_task

W = "/api/v1/projects/proj_relay/webhooks"
WECOM = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=SECRETKEY-123456"
FEISHU = "https://open.feishu.cn/open-apis/bot/v2/hook/abcdef-SECRET"


class FakePost:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict, dict]] = []
        self.reply: dict = {"errcode": 0, "errmsg": "ok"}

    def __call__(self, url: str, *, json_body: dict, headers: dict) -> httpx.Response:
        self.calls.append((url, json_body, headers))
        return httpx.Response(200, json=self.reply)


def _app(tmp_path: Path, name: str):
    post = FakePost()
    client, h = _bootstrap(tmp_path, name, start_maintenance=False, webhook_post=post)
    return client, h, post


def test_owner_configures_and_urls_are_restricted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, h, post = _app(tmp_path, "hooks_cfg.db")
    try:
        carol = h["carol_owner"]
        base = {"name": "研发群", "events": []}
        assert client.post(W, headers=h["bob_maintainer"], json={**base, "kind": "wecom", "url": WECOM}).status_code == 403
        bad = [
            ("wecom", "https://evil.example.com/cgi-bin/webhook/send?key=1"),
            ("feishu", "https://qyapi.weixin.qq.com/x?key=1"),
            ("generic", "http://hooks.example.com/notify"),
            ("generic", "https://127.0.0.1:8080/notify"),
            ("generic", "https://user:pw@hooks.example.com/x"),
        ]
        for kind, url in bad:
            r = client.post(W, headers=carol, json={**base, "kind": kind, "url": url})
            assert r.status_code == 400, (kind, url, r.text)

        r = client.post(W, headers=carol, json={**base, "kind": "wecom", "url": WECOM})
        assert r.status_code == 200, r.text
        item = r.json()["items"][0]
        assert "SECRETKEY" not in r.text and item["url_masked"].startswith("https://qyapi.weixin.qq.com/")
        assert item["events"] == sorted(wh.DEFAULT_EVENTS)
        # 维护者能看（打码后的），开发者不能
        assert client.get(W, headers=h["bob_maintainer"]).status_code == 200
        assert client.get(W, headers=h["alice_dev"]).status_code == 403

        # 测试按钮：真的发一条；10 秒内不能连点
        wid = item["webhook_id"]
        assert client.post(f"{W}/{wid}/test", headers=carol).status_code == 200
        assert post.calls[-1][1]["msgtype"] == "markdown"
        assert client.post(f"{W}/{wid}/test", headers=carol).status_code == 429

        # 自定义 Webhook：带签名
        monkeypatch.setattr(wh, "_is_private", lambda host: False)
        r = client.post(W, headers=carol, json={**base, "kind": "generic", "url": "https://hooks.example.com/ba",
                                                 "secret": "s3cret", "events": ["merged"]})
        assert r.status_code == 200, r.text
        audit = [a["action"] for a in client.get("/api/v1/projects/proj_relay/audit", headers=carol).json()["items"]]
        assert audit[:2] == ["webhook_add", "webhook_add"]
    finally:
        client.__exit__(None, None, None)


def test_events_are_delivered_with_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, h, post = _app(tmp_path, "hooks_flow.db")
    store, disp = client.app.state.store, client.app.state.webhooks
    try:
        carol = h["carol_owner"]
        wecom = client.post(W, headers=carol, json={"kind": "wecom", "name": "研发群", "url": WECOM, "events": []}).json()
        feishu = client.post(W, headers=carol, json={"kind": "feishu", "name": "飞书", "url": FEISHU, "secret": "fs",
                                                      "events": ["review_requested"]}).json()
        off = client.post(W, headers=carol, json={"kind": "wecom", "name": "关掉的", "url": WECOM, "events": []}).json()
        off_id = off["items"][2]["webhook_id"]
        client.patch(f"{W}/{off_id}", headers=carol, json={"enabled": False})
        assert wecom and feishu

        created = _offline_task(client, h["alice_dev"], "群提醒测试任务")
        assert disp.process_once() == 2  # 企业微信 + 飞书，关掉的那个不发
        urls = [c[0] for c in post.calls]
        assert WECOM in urls and FEISHU in urls
        wx = next(c for c in post.calls if c[0] == WECOM)[1]
        assert "待审批：群提醒测试任务" in wx["markdown"]["content"]
        assert f"?p=proj_relay&task={created['task']['task_id']}&panel=changes" in wx["markdown"]["content"]
        fs = next(c for c in post.calls if c[0] == FEISHU)[1]
        expect = base64.b64encode(hmac.new(f"{fs['timestamp']}\nfs".encode(), b"", hashlib.sha256).digest()).decode()
        assert fs["sign"] == expect and "群提醒测试任务" in fs["content"]["text"]

        # 对方拒收 → 记失败、稍后重试
        post.calls.clear()
        post.reply = {"errcode": 93000, "errmsg": "invalid webhook url"}
        client.post(
            f"/api/v1/approvals/{created['approval']['approval_id']}/decide",
            headers=h["bob_maintainer"], json={"expected_version": 1, "decision": "REJECTED", "comment": "不行"},
        )
        assert disp.process_once() == 0
        hooks = {x["name"]: x for x in client.get(W, headers=carol).json()["items"]}
        assert hooks["研发群"]["last_ok"] is False and "invalid webhook url" in hooks["研发群"]["last_error"]
        with store.session() as db:
            row = db.fetchone("SELECT * FROM webhook_outbox WHERE event = 'rejected'")
        assert row["status"] == "pending" and int(row["attempts"]) == 1

        # 删除后，没发出去的也不再发
        client.delete(f"{W}/{hooks['研发群']['webhook_id']}", headers=carol)
        store.mark_webhook_event(row["outbox_id"], status="pending", attempts=1, next_attempt_at="2000-01-01T00:00:00+00:00")
        post.reply = {"errcode": 0}
        assert disp.process_once() == 0
    finally:
        client.__exit__(None, None, None)


def test_generic_payload_signature() -> None:
    body, headers = wh.build_payload("generic", {"event": "merged", "title": "已合并", "task_id": "t1"}, "k")
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    assert headers["X-BitAgent-Signature"] == "sha256=" + hmac.new(b"k", raw, hashlib.sha256).hexdigest()
    assert wh.mask_url(WECOM).endswith("3456") and "SECRETKEY" not in wh.mask_url(WECOM)


def test_send_connects_to_the_checked_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    """检查完地址后直接连这个 IP：域名中途改指向内网（DNS 重绑定）也打不进来。"""
    answers = iter([["93.184.215.14"], ["127.0.0.1"]])
    monkeypatch.setattr(wh, "_resolve", lambda host: next(answers))
    target, headers, ext = wh.pinned_target("https://hooks.example.com:8443/ba?x=1")
    assert target == "https://93.184.215.14:8443/ba?x=1"
    assert headers == {"Host": "hooks.example.com:8443"} and ext == {"sni_hostname": "hooks.example.com"}
    with pytest.raises(wh.WebhookError):
        wh.pinned_target("https://hooks.example.com/ba")  # 第二次解析到了本机
    monkeypatch.setattr(wh, "_resolve", lambda host: ["::ffff:10.1.2.3"])
    with pytest.raises(wh.WebhookError):
        wh.pinned_target("https://hooks.example.com/ba")
    # 官方机器人域名不查内网（有的公司网络用代理“假 IP”）
    monkeypatch.setattr(wh, "_resolve", lambda host: ["198.18.0.5"])
    assert wh.pinned_target(WECOM)[0].startswith("https://198.18.0.5/")
