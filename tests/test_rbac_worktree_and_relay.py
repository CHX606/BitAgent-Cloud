"""BitAgent Cloud 单元与集成测试：RBAC 四级权限、Git Worktree 同仓并发、跨人 CAS 接力、三方冲突检测与记忆回滚。"""

from __future__ import annotations

from pathlib import Path
from typing import Any
import pytest
from fastapi.testclient import TestClient

from bit_agent.cloud.db import (
    BudgetCircuitOpenError,
    CloudStore,
    InvalidTaskStateTransitionError,
    OptimisticLockConflictError,
)
from bit_agent.cloud.http_app import create_cloud_app
from bit_agent.cloud.paths import PROJECT_ROOT
from bit_agent.cloud.rbac import PermissionDeniedError, require_permission
from bit_agent.cloud.worktree import GitWorktreeManager, _run_git


SAMPLE_REPO_FILES = {
    "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n",
    "src/calc.py": "def clamp_non_negative(val: float) -> float:\n    return val\n",
    "tests/test_calc.py": (
        "from calc import clamp_non_negative\n\n"
        "def test_positive():\n    assert clamp_non_negative(5.0) == 5.0\n\n"
        "def test_negative_clamped():\n    assert clamp_non_negative(-3.0) == 0.0\n"
    ),
}


def test_four_tier_rbac_matrix() -> None:
    # viewer 仅可读，创建任务、审批补丁、合并分支均拒绝
    require_permission("viewer", "task:read")
    with pytest.raises(PermissionDeniedError):
        require_permission("viewer", "task:create", user_id="dave", project_id="p1")
    with pytest.raises(PermissionDeniedError):
        require_permission("viewer", "patch:approve", user_id="dave", project_id="p1")

    # developer 可建任务，但不可审批补丁或合并受保护分支
    require_permission("developer", "task:create")
    with pytest.raises(PermissionDeniedError):
        require_permission("developer", "patch:approve", user_id="alice", project_id="p1")
    with pytest.raises(PermissionDeniedError):
        require_permission("developer", "branch:merge", user_id="alice", project_id="p1")

    # maintainer 可审批补丁、合并分支、审批共享记忆，但不可修改项目成员角色
    require_permission("maintainer", "patch:approve")
    require_permission("maintainer", "branch:merge")
    require_permission("maintainer", "memory:approve_shared")
    with pytest.raises(PermissionDeniedError):
        require_permission("maintainer", "project:manage_members", user_id="bob", project_id="p1")

    # owner 拥有全量权限
    require_permission("owner", "project:manage_members")
    require_permission("owner", "project:manage_budget")


def test_concurrent_worktrees_and_three_way_conflict_detection(tmp_path: Path) -> None:
    wt_mgr = GitWorktreeManager(workspace_root=tmp_path / "ws")
    wt_mgr.init_or_register_project_repo("proj_wt", seed_files=SAMPLE_REPO_FILES)

    lease_a = wt_mgr.create_task_worktree("proj_wt", "task_a")
    lease_b = wt_mgr.create_task_worktree("proj_wt", "task_b")
    assert lease_a.worktree_path != lease_b.worktree_path
    assert Path(lease_a.worktree_path).exists()
    assert Path(lease_b.worktree_path).exists()

    # 任务 A 修复 src/calc.py 并快进合并到 main
    (Path(lease_a.worktree_path) / "src/calc.py").write_text(
        "def clamp_non_negative(val: float) -> float:\n    return max(0.0, val)\n",
        encoding="utf-8",
    )
    wt_mgr.commit_all_in_worktree(lease_a.worktree_path, author_name="alice", message="fix a")
    merge_a = wt_mgr.merge_task_branch_to_target("proj_wt", task_id="task_a", merger_id="bob")
    assert merge_a.merged is True
    assert merge_a.fast_forward is True
    assert merge_a.has_conflicts is False

    # 任务 B 在旧基线上同一行做出冲突修改 -> 三方合并预检应精准捕获冲突并无损回滚主分支
    (Path(lease_b.worktree_path) / "src/calc.py").write_text(
        "def clamp_non_negative(val: float) -> float:\n    return 0.0 if val < 0 else round(val, 2)\n",
        encoding="utf-8",
    )
    wt_mgr.commit_all_in_worktree(lease_b.worktree_path, author_name="charlie", message="conflicting b")
    merge_b = wt_mgr.merge_task_branch_to_target("proj_wt", task_id="task_b", merger_id="bob")
    assert merge_b.merged is False
    assert merge_b.has_conflicts is True
    assert "src/calc.py" in merge_b.conflicting_files

    # 验证主分支工作区干净未残留冲突标记
    status_after = _run_git(wt_mgr.base_repo_path("proj_wt"), ["status", "--porcelain"]).stdout.strip()
    assert status_after == ""


def test_state_machine_cursor_events_budget_and_memory_rollback(tmp_path: Path) -> None:
    store = CloudStore(database_url=f"sqlite:///{(tmp_path / 'unit_cloud.db').as_posix()}")
    store.upsert_user("carol", "carol", "Carol Owner")
    store.upsert_project(
        project_id="proj_sm",
        name="State Machine Test",
        repo_path=str(tmp_path),
        daily_token_budget=1000,
        max_steps_per_task=3,
    )
    store.set_project_member("proj_sm", "carol", "owner")

    task = store.create_task(
        {"project_id": "proj_sm", "creator_id": "carol", "title": "测试状态机", "goal": "验证跃迁与游标"}
    )
    tid = task["task_id"]

    # QUEUED 不能直接跳到 SUCCEEDED
    with pytest.raises(InvalidTaskStateTransitionError):
        store.transition_task(tid, "SUCCEEDED")

    store.transition_task(tid, "RUNNING")
    store.transition_task(tid, "WAITING_APPROVAL")

    events_all = store.list_task_events(tid, after_seq=0)
    assert [e["seq"] for e in events_all] == [1, 2, 3]
    events_delta = store.list_task_events(tid, after_seq=2)
    assert len(events_delta) == 1
    assert events_delta[0]["seq"] == 3

    # 验证单日 Token 预算硬熔断
    with pytest.raises(BudgetCircuitOpenError):
        store.meter_step_and_tokens(tid, step_increment=1, tokens_delta=1500)

    # 验证三层团队记忆私有隔离、CAS 审批与历史版本回滚
    priv = store.create_memory(
        {
            "project_id": "proj_sm",
            "author_id": "alice",
            "tier": "personal",
            "title": "Alice 私有偏好",
            "content": "偏好函数式风格",
        }
    )
    assert len(store.list_memories("proj_sm", viewer_id="bob")) == 0
    assert len(store.list_memories("proj_sm", viewer_id="alice")) == 1
    assert priv["status"] == "ACTIVE"

    shared_cand = store.create_memory(
        {
            "project_id": "proj_sm",
            "author_id": "alice",
            "tier": "project_shared",
            "module_tag": "pricing",
            "title": "金额计算用 Decimal",
            "content": "v1 初版说明",
        }
    )
    assert shared_cand["status"] == "PENDING_REVIEW"
    approved_mem = store.review_memory_cas(
        shared_cand["memory_id"],
        action="approve",
        reviewer_id="carol",
        expected_version=1,
        module_tag="billing-core",
    )
    assert approved_mem["status"] == "PUBLISHED"
    assert approved_mem["version"] == 2

    with pytest.raises(OptimisticLockConflictError):
        store.review_memory_cas(
            shared_cand["memory_id"],
            action="approve",
            reviewer_id="other",
            expected_version=1,
        )

    rolled = store.rollback_memory(shared_cand["memory_id"], to_version=1, operator_id="carol")
    assert rolled["status"] == "PENDING_REVIEW"
    assert rolled["version"] == 3


PW = "demo-pass-123"
PATCH = {"src/calc.py": "def clamp_non_negative(val: float) -> float:\n    return max(0.0, val)\n"}


def _login(client: TestClient, username: str) -> dict[str, str]:
    r = client.post("/api/v1/auth/login", json={"username": username, "password": PW, "token_in_body": True})
    assert r.status_code == 200, r.text
    client.cookies.clear()  # 这些测试用 Authorization 头区分身份，不用登录 Cookie
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _bootstrap(tmp_path: Path, db_name: str, **app_kwargs: Any) -> tuple[TestClient, dict[str, dict[str, str]]]:
    """建库、建项目并给各个角色各发一个登录令牌。"""
    app = create_cloud_app(
        database_url=f"sqlite:///{(tmp_path / db_name).as_posix()}",
        workspace_root=tmp_path / f"ws_{db_name}",
        warm_pool_size=1,
        auto_start_sandbox_pool=True,
        demo_password="",
        **app_kwargs,
    )
    app.state.store.upsert_user("carol_owner", "carol_owner", "Carol")
    app.state.auth.set_password("carol_owner", PW)
    app.state.store.set_user_admin("carol_owner", True)  # 新建项目需要平台管理员
    client = TestClient(app)
    client.__enter__()
    h = {"carol_owner": _login(client, "carol_owner")}
    r = client.post(
        "/api/v1/projects",
        headers=h["carol_owner"],
        json={"project_id": "proj_relay", "name": "Relay Demo", "seed_files": SAMPLE_REPO_FILES},
    )
    assert r.status_code == 200, r.text
    for uid, role in [
        ("alice_dev", "developer"),
        ("erin_dev", "developer"),
        ("bob_maintainer", "maintainer"),
        ("dave_viewer", "viewer"),
    ]:
        r = client.post(
            "/api/v1/projects/proj_relay/members",
            headers=h["carol_owner"],
            json={"user_id": uid, "username": uid, "display_name": uid, "role": role, "initial_password": PW},
        )
        assert r.status_code == 200, r.text
        h[uid] = _login(client, uid)
    return client, h


def _offline_task(client: TestClient, headers: dict[str, str], title: str) -> dict:
    r = client.post(
        "/api/v1/tasks",
        headers=headers,
        json={
            "project_id": "proj_relay",
            "title": title,
            "goal": "当输入小于 0 时返回 0.0",
            "auto_run_phase1": True,
            "use_live_llm": False,
            "offline_patch_override": PATCH,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_http_cross_user_handoff_cas_409_and_external_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ext_cwd = tmp_path / "external_caller_dir"
    ext_cwd.mkdir()
    monkeypatch.chdir(ext_cwd)
    assert PROJECT_ROOT.exists()

    client, h = _bootstrap(tmp_path, "http_relay.db")
    try:
        assert client.get("/api/v1/health").status_code == 200

        # viewer 发起任务被 403 拦截
        viewer_try = client.post(
            "/api/v1/tasks",
            headers=h["dave_viewer"],
            json={"project_id": "proj_relay", "title": "越权任务", "goal": "尝试越权修改"},
        )
        assert viewer_try.status_code == 403

        # alice_dev 发起任务并自动运行至 WAITING_APPROVAL
        created = _offline_task(client, h["alice_dev"], "修复负数截断函数")
        task_id = created["task"]["task_id"]
        approval_id = created["approval"]["approval_id"]
        assert created["task"]["status"] == "WAITING_APPROVAL"
        assert created["task"]["creator_id"] == "alice_dev"

        # 开发者在请求体里冒充维护者也没用：身份取自令牌 -> 403
        forged = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            headers=h["alice_dev"],
            json={"reviewer_id": "bob_maintainer", "expected_version": 1, "decision": "APPROVED"},
        )
        assert forged.status_code == 403

        ev_res = client.get(f"/api/v1/tasks/{task_id}/events?after_seq=0", headers=h["bob_maintainer"])
        assert ev_res.status_code == 200
        assert len(ev_res.json()["events"]) >= 4

        approve_ok = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            headers=h["bob_maintainer"],
            json={"expected_version": 1, "decision": "APPROVED", "comment": "LGTM, ship via warm pool"},
        )
        assert approve_ok.status_code == 200, approve_ok.text
        assert approve_ok.json()["task"]["status"] == "SUCCEEDED"
        assert approve_ok.json()["approval"]["reviewer_id"] == "bob_maintainer"
        assert "tests/test_calc.py::test_negative_clamped" in approve_ok.json()["baseline_diff"]["fixed_failures"]

        # 另一名审批人携带旧 expected_version=1 重复点击 -> 409
        dup_approve = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            headers=h["carol_owner"],
            json={"expected_version": 1, "decision": "APPROVED"},
        )
        assert dup_approve.status_code == 409

        merged = client.post(f"/api/v1/tasks/{task_id}/merge", headers=h["bob_maintainer"], json={})
        assert merged.status_code == 200
        assert merged.json()["merge_report"]["merged"] is True
        # 页面合并不指定分支：提醒里写的是项目主干，不是 None
        told = [n["title"] for n in client.app.state.store.list_notifications("dave_viewer") if n["kind"] == "merged"]
        assert told and told[0].startswith("已合并进 main：")
    finally:
        client.__exit__(None, None, None)


def test_http_requires_login_membership_and_separation_of_duties(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "http_auth.db")
    try:
        # 没登录、伪造令牌、密码错误都进不来
        assert client.get("/api/v1/overview?project_id=proj_relay").status_code == 401
        forged = {"Authorization": "Bearer forged"}
        assert client.get("/api/v1/overview?project_id=proj_relay", headers=forged).status_code == 401
        bad = client.post("/api/v1/auth/login", json={"username": "alice_dev", "password": "wrong-pass"})
        assert bad.status_code == 401

        # 退出后令牌立即失效
        tmp = _login(client, "dave_viewer")
        assert client.get("/api/v1/auth/me", headers=tmp).status_code == 200
        assert client.post("/api/v1/auth/logout", headers=tmp).status_code == 200
        assert client.get("/api/v1/auth/me", headers=tmp).status_code == 401

        # 不是项目成员：能登录，但看不到项目和任务
        client.app.state.store.upsert_user("outsider", "outsider", "Outsider")
        client.app.state.auth.set_password("outsider", PW)
        out = _login(client, "outsider")
        assert client.get("/api/v1/overview?project_id=proj_relay", headers=out).status_code == 403
        me = client.get("/api/v1/overview?project_id=proj_relay", headers=h["dave_viewer"]).json()["me"]
        assert me["user_id"] == "dave_viewer" and me["role"] == "viewer"

        # 维护者自己发起的任务，不能自己批准；换另一位维护者（所有者）可以
        own = _offline_task(client, h["bob_maintainer"], "维护者自己的任务")
        aid = own["approval"]["approval_id"]
        tid = own["task"]["task_id"]
        assert client.get(f"/api/v1/tasks/{tid}", headers=out).status_code == 403
        selfie = client.post(
            f"/api/v1/approvals/{aid}/decide",
            headers=h["bob_maintainer"],
            json={"expected_version": 1, "decision": "APPROVED"},
        )
        assert selfie.status_code == 403
        assert "不能批准自己" in selfie.json()["detail"]

        # 只有发起人和维护者能给任务的 Agent 下指令；其他开发者、只读成员不行
        other_dev = client.post(f"/api/v1/tasks/{tid}/messages", headers=h["erin_dev"], json={"content": "改个名字"})
        assert other_dev.status_code == 403
        viewer_msg = client.post(
            f"/api/v1/tasks/{tid}/messages", headers=h["dave_viewer"], json={"content": "改个名字"}
        )
        assert viewer_msg.status_code == 403

        ok = client.post(
            f"/api/v1/approvals/{aid}/decide",
            headers=h["carol_owner"],
            json={"expected_version": 1, "decision": "APPROVED"},
        )
        assert ok.status_code == 200, ok.text

        # 自己提交的团队规范不能自己发布
        mem = client.post(
            "/api/v1/memories",
            headers=h["bob_maintainer"],
            json={
                "project_id": "proj_relay",
                "tier": "project_shared",
                "title": "金额两位小数",
                "content": "出口处 round 到两位",
            },
        )
        assert mem.status_code == 200, mem.text
        assert mem.json()["author_id"] == "bob_maintainer"
        own_review = client.post(
            f"/api/v1/memories/{mem.json()['memory_id']}/review",
            headers=h["bob_maintainer"],
            json={"expected_version": mem.json()["version"], "action": "approve"},
        )
        assert own_review.status_code == 403
    finally:
        client.__exit__(None, None, None)


def test_login_locks_after_repeated_failures(tmp_path: Path) -> None:
    from bit_agent.cloud.auth import AuthError, AuthService

    store = CloudStore(database_url=f"sqlite:///{(tmp_path / 'lock.db').as_posix()}")
    store.upsert_user("u1", "u1", "U1")
    svc = AuthService(store)
    svc.set_password("u1", PW)
    for _ in range(5):
        with pytest.raises(AuthError):
            svc.login("u1", "nope-nope")
    with pytest.raises(AuthError) as exc:
        svc.login("u1", PW)  # 已锁定，正确密码也要等
    assert exc.value.status == 429
    stored = store.get_password_hash("u1")
    assert stored and PW not in stored and stored.startswith("pbkdf2_sha256$")
