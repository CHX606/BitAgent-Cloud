"""成员管理（增删改、操作记录）与审批提醒。"""

from __future__ import annotations

from pathlib import Path

from tests.test_rbac_worktree_and_relay import PW, _bootstrap, _login, _offline_task

M = "/api/v1/projects/proj_relay/members"


def _unread(client, headers) -> dict:
    r = client.get("/api/v1/notifications?project_id=proj_relay", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def _clear(client, h) -> None:
    """建项目时每个人都收到了“被加入项目”的提醒，先清掉，只看审批相关的。"""
    for headers in h.values():
        client.post("/api/v1/notifications/read", headers=headers, json={})


def test_member_management_rules_and_audit(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "members.db")
    try:
        # 新账号必须给初始密码；已存在的账号不能借机改密码
        assert client.post(M, headers=h["carol_owner"], json={"username": "frank", "role": "developer"}).status_code == 400
        r = client.post(
            M, headers=h["carol_owner"],
            json={"username": "frank", "display_name": "Frank", "role": "developer", "initial_password": PW},
        )
        assert r.status_code == 200, r.text
        assert any(m["user_id"] == "frank" and m["role"] == "developer" for m in r.json()["members"])
        assert client.post(M, headers=h["carol_owner"], json={"username": "frank", "role": "viewer"}).status_code == 409
        client.app.state.store.upsert_user("gina", "gina", "Gina")
        hijack = client.post(
            M, headers=h["carol_owner"], json={"username": "gina", "role": "developer", "initial_password": "x" * 10}
        )
        assert hijack.status_code == 400
        assert client.post(M, headers=h["carol_owner"], json={"username": "gina", "role": "developer"}).status_code == 200

        # 只有所有者能管成员；不能改自己的角色、不能移出自己
        assert client.patch(f"{M}/frank", headers=h["bob_maintainer"], json={"role": "maintainer"}).status_code == 403
        assert client.patch(f"{M}/carol_owner", headers=h["carol_owner"], json={"role": "viewer"}).status_code == 400
        assert client.delete(f"{M}/carol_owner", headers=h["carol_owner"]).status_code == 400
        assert client.patch(f"{M}/nobody", headers=h["carol_owner"], json={"role": "viewer"}).status_code == 404

        r = client.patch(f"{M}/frank", headers=h["carol_owner"], json={"role": "maintainer"})
        assert r.status_code == 200
        assert client.app.state.store.get_member_role("proj_relay", "frank") == "maintainer"

        # 审批规则里点名的人不能降成只读、也不能直接移除
        client.post(
            "/api/v1/projects/proj_relay/approval-rules",
            headers=h["carol_owner"],
            json={"pattern": "src/", "approver_ids": ["erin_dev"], "required_approvals": 1},
        )
        blocked = client.patch(f"{M}/erin_dev", headers=h["carol_owner"], json={"role": "viewer"})
        assert blocked.status_code == 400 and "src/" in blocked.json()["detail"]
        assert client.delete(f"{M}/erin_dev", headers=h["carol_owner"]).status_code == 400

        # 移出后立刻看不到项目
        frank = _login(client, "frank")
        assert client.get("/api/v1/overview?project_id=proj_relay", headers=frank).status_code == 200
        assert client.delete(f"{M}/frank", headers=h["carol_owner"]).status_code == 200
        assert client.get("/api/v1/overview?project_id=proj_relay", headers=frank).status_code == 403
        # 被移出的人收到提醒
        assert "移出" in _unread(client, frank)["items"][0]["title"]

        # 操作记录：维护者可看，开发者不行
        assert client.get("/api/v1/projects/proj_relay/audit", headers=h["alice_dev"]).status_code == 403
        items = client.get("/api/v1/projects/proj_relay/audit", headers=h["bob_maintainer"]).json()["items"]
        actions = [i["action"] for i in items]
        assert actions[:3] == ["member_remove", "rule_add", "member_role"]
        assert {"member_add"} <= set(actions)
        assert all(i["actor_id"] == "carol_owner" for i in items)
    finally:
        client.__exit__(None, None, None)


def test_review_notifications_follow_the_approval(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "notify.db")
    _clear(client, h)
    try:
        client.post(
            "/api/v1/projects/proj_relay/approval-rules",
            headers=h["carol_owner"],
            json={"pattern": "src/", "approver_ids": ["bob_maintainer", "erin_dev"], "required_approvals": 2},
        )
        created = _offline_task(client, h["alice_dev"], "需要两人审批的任务")
        aid = created["approval"]["approval_id"]

        # 只提醒能审的人：两位指定审批人；发起人、不在名单里的所有者、只读成员都不提醒
        for who in ["bob_maintainer", "erin_dev"]:
            n = _unread(client, h[who])
            assert n["unread"] == 1 and n["items"][0]["kind"] == "review_requested"
            assert n["items"][0]["task_id"] == created["task"]["task_id"]
        for who in ["alice_dev", "carol_owner", "dave_viewer"]:
            assert _unread(client, h[who])["unread"] == 0

        # 第一票：发起人收到进度
        client.post(f"/api/v1/approvals/{aid}/decide", headers=h["erin_dev"], json={"expected_version": 1, "decision": "APPROVED"})
        n = _unread(client, h["alice_dev"])
        assert n["unread"] == 1 and n["items"][0]["kind"] == "vote" and "还差 1 人" in n["items"][0]["body"]

        # 第二票凑齐：放行并验收；Bob 的待审提醒变已读前他自己点了批准，其余人的待审提醒自动消失
        client.post(f"/api/v1/approvals/{aid}/decide", headers=h["bob_maintainer"], json={"expected_version": 1, "decision": "APPROVED"})
        assert _unread(client, h["erin_dev"])["unread"] == 0
        assert _unread(client, h["bob_maintainer"])["unread"] == 0
        kinds = [i["kind"] for i in _unread(client, h["alice_dev"])["items"]]
        assert kinds[0] == "verified"

        # 只能标记自己的提醒；全部已读
        bob_items = _unread(client, h["bob_maintainer"])["items"]
        r = client.post("/api/v1/notifications/read", headers=h["alice_dev"], json={"ids": [bob_items[0]["notification_id"]]})
        assert r.status_code == 200
        assert client.post("/api/v1/notifications/read", headers=h["alice_dev"], json={}).json()["unread"] == 0
        assert client.get("/api/v1/notifications", headers={}).status_code == 401
    finally:
        client.__exit__(None, None, None)


def test_rejection_notifies_creator(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "notify_rej.db")
    _clear(client, h)
    try:
        created = _offline_task(client, h["alice_dev"], "会被驳回的任务")
        aid = created["approval"]["approval_id"]
        # 默认规则：任意维护者都会收到待审提醒
        assert _unread(client, h["bob_maintainer"])["unread"] == 1
        assert _unread(client, h["carol_owner"])["unread"] == 1
        client.post(
            f"/api/v1/approvals/{aid}/decide",
            headers=h["bob_maintainer"],
            json={"expected_version": 1, "decision": "REJECTED", "comment": "缺少边界测试"},
        )
        n = _unread(client, h["alice_dev"])["items"][0]
        assert n["kind"] == "rejected" and n["body"] == "缺少边界测试"
        # 已有结论，所有者那条待审提醒自动已读
        assert _unread(client, h["carol_owner"])["unread"] == 0
    finally:
        client.__exit__(None, None, None)
