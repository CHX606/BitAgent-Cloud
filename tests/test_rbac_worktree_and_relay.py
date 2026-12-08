"""BitAgent Cloud 单元与集成测试：RBAC 四级权限、Git Worktree 同仓并发、跨人 CAS 接力、三方冲突检测与记忆回滚。"""

from __future__ import annotations

from pathlib import Path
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


def test_http_cross_user_handoff_cas_409_and_external_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ext_cwd = tmp_path / "external_caller_dir"
    ext_cwd.mkdir()
    monkeypatch.chdir(ext_cwd)
    assert PROJECT_ROOT.exists()

    app = create_cloud_app(
        database_url=f"sqlite:///{(tmp_path / 'http_relay.db').as_posix()}",
        workspace_root=tmp_path / "http_ws",
        warm_pool_size=1,
        auto_start_sandbox_pool=True,
    )
    with TestClient(app) as client:
        assert client.get("/api/v1/health").status_code == 200

        client.post(
            "/api/v1/projects",
            json={
                "project_id": "proj_relay",
                "name": "Relay Demo",
                "owner_id": "carol_owner",
                "seed_files": SAMPLE_REPO_FILES,
            },
        )
        for uid, role in [
            ("alice_dev", "developer"),
            ("bob_maintainer", "maintainer"),
            ("dave_viewer", "viewer"),
        ]:
            r = client.post(
                "/api/v1/projects/proj_relay/members",
                json={
                    "actor_id": "carol_owner",
                    "user_id": uid,
                    "username": uid,
                    "display_name": uid,
                    "role": role,
                },
            )
            assert r.status_code == 200

        # viewer 发起任务被 403 拦截
        viewer_try = client.post(
            "/api/v1/tasks",
            json={
                "project_id": "proj_relay",
                "creator_id": "dave_viewer",
                "title": "越权任务",
                "goal": "尝试越权修改",
            },
        )
        assert viewer_try.status_code == 403

        # 用户 A (alice_dev) 发起任务并自动运行至 WAITING_APPROVAL 挂起（随后离线）
        create_res = client.post(
            "/api/v1/tasks",
            json={
                "project_id": "proj_relay",
                "creator_id": "alice_dev",
                "title": "修复负数截断函数",
                "goal": "当输入小于 0 时返回 0.0",
                "auto_run_phase1": True,
                "use_live_llm": False,
                "offline_patch_override": {
                    "src/calc.py": "def clamp_non_negative(val: float) -> float:\n    return max(0.0, val)\n"
                },
            },
        )
        assert create_res.status_code == 200, create_res.text
        task_id = create_res.json()["task"]["task_id"]
        approval_id = create_res.json()["approval"]["approval_id"]
        assert create_res.json()["task"]["status"] == "WAITING_APPROVAL"

        # developer 尝试自行点击审批被 403 RBAC 拦截
        self_approve = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            json={"reviewer_id": "alice_dev", "expected_version": 1, "decision": "APPROVED"},
        )
        assert self_approve.status_code == 403

        # 用户 B (bob_maintainer) 通过游标回放完整事件流并接力批准补丁 -> 热池沙箱验收通过 -> SUCCEEDED
        ev_res = client.get(f"/api/v1/tasks/{task_id}/events?after_seq=0")
        assert ev_res.status_code == 200
        assert len(ev_res.json()["events"]) >= 4

        approve_ok = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            json={
                "reviewer_id": "bob_maintainer",
                "expected_version": 1,
                "decision": "APPROVED",
                "comment": "LGTM, ship via warm pool",
            },
        )
        assert approve_ok.status_code == 200, approve_ok.text
        assert approve_ok.json()["task"]["status"] == "SUCCEEDED"
        assert "tests/test_calc.py::test_negative_clamped" in approve_ok.json()["baseline_diff"]["fixed_failures"]

        # 另一名审批人携带旧 expected_version=1 重复点击 -> 409 OptimisticLockConflict
        dup_approve = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            json={"reviewer_id": "carol_owner", "expected_version": 1, "decision": "APPROVED"},
        )
        assert dup_approve.status_code == 409

        # 合并入 main 主干
        merged = client.post(
            f"/api/v1/tasks/{task_id}/merge",
            json={"merger_id": "bob_maintainer"},
        )
        assert merged.status_code == 200
        assert merged.json()["merge_report"]["merged"] is True
