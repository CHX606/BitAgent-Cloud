"""项目管理：管理员看全部项目、归档/恢复、加入；所有者改项目设置。"""

from __future__ import annotations

from pathlib import Path

from tests.test_rbac_worktree_and_relay import PATCH, _bootstrap, _offline_task

AP = "/api/v1/admin/projects"


def test_archive_makes_project_read_only(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "archive.db", start_maintenance=False)
    try:
        carol, alice, bob = h["carol_owner"], h["alice_dev"], h["bob_maintainer"]
        pending = _offline_task(client, alice, "归档前提交的补丁")
        assert client.post(f"{AP}/proj_relay/archive", headers=bob).status_code == 403  # 非管理员

        r = client.post(f"{AP}/proj_relay/archive", headers=carol)
        assert r.status_code == 200
        assert next(p for p in r.json()["items"] if p["project_id"] == "proj_relay")["archived"] is True

        # 只能看，不能改
        assert client.get("/api/v1/overview?project_id=proj_relay", headers=alice).status_code == 200
        r = client.post(
            "/api/v1/tasks",
            headers=alice,
            json={"project_id": "proj_relay", "title": "归档后的新任务", "goal": "归档后不应该能创建", "auto_run_phase1": True,
                  "use_live_llm": False, "offline_patch_override": PATCH},
        )
        assert r.status_code == 403 and "归档" in r.json()["detail"]
        r = client.post(
            f"/api/v1/approvals/{pending['approval']['approval_id']}/decide",
            headers=bob, json={"expected_version": 1, "decision": "APPROVED"},
        )
        assert r.status_code == 403
        r = client.post(
            "/api/v1/projects/proj_relay/members", headers=carol,
            json={"username": "zed", "role": "viewer", "initial_password": "zed-pass-123"},
        )
        assert r.status_code == 403
        r = client.post(f"/api/v1/tasks/{pending['task']['task_id']}/messages", headers=alice, json={"content": "再改改"})
        assert r.status_code == 403
        me = client.get("/api/v1/auth/me", headers=alice).json()
        assert me["projects"][0]["archived_at"]

        # 恢复后一切照旧
        client.post(f"{AP}/proj_relay/unarchive", headers=carol)
        r = client.post(
            f"/api/v1/approvals/{pending['approval']['approval_id']}/decide",
            headers=bob, json={"expected_version": 1, "decision": "APPROVED"},
        )
        assert r.status_code == 200, r.text
        kinds = [e["kind"] for e in client.get("/api/v1/admin/security-events?group=admin", headers=carol).json()["items"]]
        assert kinds[:2] == ["admin.project_unarchive", "admin.project_archive"]
    finally:
        client.__exit__(None, None, None)


def test_admin_sees_all_projects_and_can_join(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "join.db", start_maintenance=False)
    try:
        carol, bob = h["carol_owner"], h["bob_maintainer"]
        # Bob 成为管理员，但他不是新项目的成员
        client.post("/api/v1/admin/users/bob_maintainer/admin", headers=carol, json={"is_admin": True})
        assert client.post("/api/v1/projects", headers=carol, json={"project_id": "p_other", "name": "Other"}).status_code == 200
        items = {p["project_id"]: p for p in client.get(AP, headers=bob).json()["items"]}
        assert set(items) == {"proj_relay", "p_other"}
        other = items["p_other"]
        assert other["joined"] is False and [o["user_id"] for o in other["owners"]] == ["carol_owner"]
        assert other["member_count"] == 1

        r = client.post(f"{AP}/p_other/join", headers=bob)
        assert next(p for p in r.json()["items"] if p["project_id"] == "p_other")["joined"] is True
        assert client.app.state.store.get_member_role("p_other", "bob_maintainer") == "owner"
        audit = client.get("/api/v1/projects/p_other/audit", headers=bob).json()["items"]
        assert audit[0]["action"] == "member_add" and audit[0]["detail"]["by_admin"] is True
        assert client.post(f"{AP}/nope/join", headers=bob).status_code == 404
    finally:
        client.__exit__(None, None, None)


def test_owner_edits_project_settings(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "settings.db", start_maintenance=False)
    try:
        url = "/api/v1/projects/proj_relay/settings"
        assert client.patch(url, headers=h["bob_maintainer"], json={"daily_token_budget": 9000}).status_code == 403
        assert client.patch(url, headers=h["carol_owner"], json={"max_steps_per_task": 1000}).status_code == 422
        r = client.patch(url, headers=h["carol_owner"], json={"name": "Relay 2", "daily_token_budget": 9000})
        assert r.status_code == 200, r.text
        assert r.json()["project"]["name"] == "Relay 2" and r.json()["project"]["daily_token_budget"] == 9000
        audit = client.get("/api/v1/projects/proj_relay/audit", headers=h["carol_owner"]).json()["items"]
        assert audit[0]["action"] == "project_settings"
        assert audit[0]["detail"]["daily_token_budget"]["to"] == 9000
    finally:
        client.__exit__(None, None, None)


def test_broken_repo_never_falls_through_to_an_outer_repository(tmp_path: Path) -> None:
    """工作目录放在别的代码仓库里、项目仓库又坏了时，绝不能在外层仓库里建分支。"""
    import subprocess

    import pytest

    from bit_agent.cloud.worktree import GitWorktreeManager

    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=outer, check=True)
    subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "--allow-empty", "-m", "outer"],
                   cwd=outer, check=True)
    wm = GitWorktreeManager(workspace_root=outer / "ws")
    broken = wm.base_repo_path("proj_x") / ".git" / "objects"
    broken.mkdir(parents=True)  # 只剩下残缺的 .git
    with pytest.raises(RuntimeError):
        wm.init_or_register_project_repo("proj_x", seed_files={"a.txt": "1"})
    with pytest.raises((RuntimeError, FileNotFoundError)):
        wm.create_task_worktree("proj_x", "task_1")
    branches = subprocess.run(["git", "branch", "--list"], cwd=outer, capture_output=True, text=True).stdout
    assert "agent/" not in branches


def test_approve_returns_at_once_and_verifies_in_background(tmp_path: Path) -> None:
    """网页上点批准：立即返回“验收中”，验收在后台跑完后任务自己变成通过或失败，并给发起人提醒。"""
    import time as _time

    from tests.test_rbac_worktree_and_relay import _bootstrap, _offline_task

    client, h = _bootstrap(tmp_path, "bg_verify.db")
    try:
        created = _offline_task(client, h["alice_dev"], "后台验收测试任务")
        r = client.post(
            f"/api/v1/approvals/{created['approval']['approval_id']}/decide",
            headers=h["bob_maintainer"],
            json={"expected_version": 1, "decision": "APPROVED", "comment": "ok", "background": True},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["verifying"] is True and body["task"]["status"] in {"RESUMING", "VERIFYING"}
        tid = created["task"]["task_id"]
        deadline = _time.monotonic() + 90
        status = ""
        while _time.monotonic() < deadline:
            status = client.get(f"/api/v1/tasks/{tid}", headers=h["alice_dev"]).json()["task"]["status"]
            if status in {"SUCCEEDED", "FAILED"}:
                break
            _time.sleep(0.5)
        assert status == "SUCCEEDED"
        kinds = [n["kind"] for n in client.get("/api/v1/notifications", headers=h["alice_dev"]).json()["items"]]
        assert "verified" in kinds
        # 合并：同一个任务只能合并一次
        assert client.post(f"/api/v1/tasks/{tid}/merge", headers=h["bob_maintainer"], json={}).status_code == 200
        again = client.post(f"/api/v1/tasks/{tid}/merge", headers=h["bob_maintainer"], json={})
        assert again.status_code == 400 and "已经合并" in again.json()["detail"]
    finally:
        client.__exit__(None, None, None)


def test_overview_keeps_open_tasks_and_only_recent_finished(tmp_path: Path) -> None:
    """概览：未结束的任务全部带上，已结束的只带最近几个；补丁不带文件全文；更早的任务详情照样能打开。"""
    from tests.test_rbac_worktree_and_relay import _bootstrap, _offline_task

    client, h = _bootstrap(tmp_path, "overview_cap.db")
    try:
        store = client.app.state.store
        store.OVERVIEW_DONE_LIMIT = 1
        made = [_offline_task(client, h["alice_dev"], f"概览上限测试 {i}") for i in range(3)]
        for m in made[:2]:  # 驳回两个 -> 已结束
            r = client.post(f"/api/v1/approvals/{m['approval']['approval_id']}/decide", headers=h["bob_maintainer"],
                            json={"expected_version": 1, "decision": "REJECTED", "comment": "不要"})
            assert r.status_code == 200, r.text
        ov = client.get("/api/v1/overview", headers=h["alice_dev"], params={"project_id": "proj_relay"}).json()
        ids = {t["task_id"] for t in ov["tasks"]}
        assert ov["tasks_total"] == 3 and len(ids) == 2
        assert made[2]["task"]["task_id"] in ids  # 待审批的一定在
        assert all("working_memory" not in t for t in ov["tasks"])
        assert all("patched_files" not in a and all(f["unified_diff"] == "" for f in a["file_diffs"]) for a in ov["approvals"])
        hidden = ({m["task"]["task_id"] for m in made} - ids).pop()
        d = client.get(f"/api/v1/tasks/{hidden}", headers=h["alice_dev"]).json()
        assert d["task"]["task_id"] == hidden and d["approvals"][0]["patched_files"]
    finally:
        client.__exit__(None, None, None)
