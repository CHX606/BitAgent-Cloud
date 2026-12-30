"""派活：指定负责人、待开始、改派、撤回；干活的人不能自审，派活的人可以验收；“与我相关”。"""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any

from bit_agent.cloud import approval_policy
from bit_agent.cloud.orchestrator import _goal_with_briefs
from bit_agent.cloud.scripted_model import ScriptedToolModel
from test_agent_loop_and_budget import FIX, SUBMIT, _cfg, _setup
from tests.test_members_and_notifications import _clear, _unread
from tests.test_rbac_worktree_and_relay import PATCH, _bootstrap, _offline_task

OV = "/api/v1/overview?project_id=proj_relay"


def _dispatch(client: Any, headers: dict[str, str], assignee: str, title: str = "派给别人的活") -> Any:
    return client.post("/api/v1/tasks", headers=headers, json={
        "project_id": "proj_relay", "title": title, "goal": "把负数截断为 0", "assignee_id": assignee, "run_in_background": True,
    })


def _mine(client: Any, headers: dict[str, str]) -> dict[str, bool]:
    return {t["task_id"]: t["mine"] for t in client.get(OV, headers=headers).json()["tasks"]}


def _wait(client: Any, headers: dict[str, str], tid: str, status: str) -> dict[str, Any]:
    for _ in range(100):
        d = client.get(f"/api/v1/tasks/{tid}", headers=headers).json()
        if d["task"]["status"] == status:
            return d
        time.sleep(0.1)
    raise AssertionError(f"没等到 {status}，现在是 {d['task']['status']}：{d['task']['error_message']}")


def test_lead_dispatches_developer_starts_and_lead_can_accept(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "assign.db")
    try:
        orch = client.app.state.orchestrator
        real_run = orch.execute_until_approval
        orch.execute_until_approval = lambda tid, **_: real_run(tid, use_live_llm=False, offline_patch_override=PATCH)
        _clear(client, h)

        # 开发者不能派给别人；也不能派给只读成员或项目外的人
        assert _dispatch(client, h["alice_dev"], "erin_dev").status_code == 403
        assert _dispatch(client, h["bob_maintainer"], "dave_viewer").status_code == 400
        assert _dispatch(client, h["bob_maintainer"], "nobody").status_code == 400

        r = _dispatch(client, h["bob_maintainer"], "alice_dev")
        assert r.status_code == 200, r.text
        t = r.json()["task"]
        tid = t["task_id"]
        assert (t["status"], t["creator_id"], t["assignee_id"], t["started_by"]) == ("ASSIGNED", "bob_maintainer", "alice_dev", "")
        assert t["worktree_path"] == "" and t["tokens_used"] == 0
        note = _unread(client, h["alice_dev"])["items"][0]
        assert note["kind"] == "assigned" and note["task_id"] == tid

        # 任务页只有自己的活：派活的、干活的才有；别人没有，所有者也不例外
        assert _mine(client, h["bob_maintainer"])[tid] and _mine(client, h["alice_dev"])[tid]
        assert not any(_mine(client, h[u])[tid] for u in ("erin_dev", "dave_viewer", "carol_owner"))

        # 开始前的留言记成补充说明，并告诉派活的人
        m = client.post(f"/api/v1/tasks/{tid}/messages", headers=h["alice_dev"], json={"content": "零要不要保留？"})
        assert m.json()["mode"] == "brief" and m.json()["task"]["status"] == "ASSIGNED"
        assert _unread(client, h["bob_maintainer"])["items"][0]["kind"] == "task_note"
        assert client.post(f"/api/v1/tasks/{tid}/messages", headers=h["erin_dev"], json={"content": "插一句"}).status_code == 403

        # 只有负责人能开始，派活的人也不行；开始只生效一次
        assert client.post(f"/api/v1/tasks/{tid}/start", headers=h["bob_maintainer"]).status_code == 403
        assert client.post(f"/api/v1/tasks/{tid}/start", headers=h["alice_dev"]).status_code == 200
        assert client.post(f"/api/v1/tasks/{tid}/start", headers=h["alice_dev"]).status_code == 400
        d = _wait(client, h["bob_maintainer"], tid, "WAITING_APPROVAL")
        assert d["task"]["started_by"] == "alice_dev" and Path(d["task"]["worktree_path"]).exists()
        appr = d["approvals"][0]
        assert appr["proposer_id"] == "alice_dev"

        # 派活的人收到“待你审批”，并且能验收
        assert appr["review"]["viewer"]["can_review"]
        assert any(n["kind"] == "review_requested" for n in _unread(client, h["bob_maintainer"])["items"])
        ok, _ = approval_policy.can_review("alice_dev", "maintainer", appr, d["task"], [])
        assert not ok
    finally:
        client.__exit__(None, None, None)


def test_reassign_and_withdraw(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "reassign.db")
    try:
        tid = _dispatch(client, h["bob_maintainer"], "alice_dev").json()["task"]["task_id"]
        _clear(client, h)
        url = f"/api/v1/tasks/{tid}"
        assert client.post(f"{url}/assign", headers=h["alice_dev"], json={"assignee_id": "erin_dev"}).status_code == 403
        r = client.post(f"{url}/assign", headers=h["carol_owner"], json={"assignee_id": "erin_dev"})
        assert r.status_code == 200 and r.json()["task"]["assignee_id"] == "erin_dev"
        assert _unread(client, h["erin_dev"])["items"][0]["title"].startswith("派给你的任务")
        assert "改派给" in _unread(client, h["alice_dev"])["items"][0]["title"]
        assert client.post(f"{url}/start", headers=h["alice_dev"]).status_code == 403
        assert not _mine(client, h["alice_dev"])[tid]

        # 撤回：负责人不行，派活的人可以；撤回后不能再开始
        assert client.post(f"{url}/cancel", headers=h["erin_dev"], json={}).status_code == 403
        r = client.post(f"{url}/cancel", headers=h["bob_maintainer"], json={"reason": "需求取消"})
        assert r.status_code == 200 and r.json()["task"]["status"] == "CANCELLED"
        assert "撤回" in _unread(client, h["erin_dev"])["items"][0]["title"]
        assert client.post(f"{url}/start", headers=h["erin_dev"]).status_code == 400
    finally:
        client.__exit__(None, None, None)


def test_starting_then_handing_over_does_not_allow_self_approval(tmp_path: Path) -> None:
    """自己启动 Agent 出了补丁，再改派给别人，仍然不能批准自己跑出来的这一版。"""
    client, h = _bootstrap(tmp_path, "handover.db")
    try:
        own = _offline_task(client, h["bob_maintainer"], "维护者自己的任务")
        tid, aid = own["task"]["task_id"], own["approval"]["approval_id"]
        r = client.post(f"/api/v1/tasks/{tid}/assign", headers=h["bob_maintainer"], json={"assignee_id": "alice_dev"})
        assert r.status_code == 200
        denied = client.post(f"/api/v1/approvals/{aid}/decide", headers=h["bob_maintainer"],
                             json={"expected_version": 1, "decision": "APPROVED"})
        assert denied.status_code == 403 and "不能批准自己" in denied.json()["detail"]
        # 就算之后换了补丁提出人，启动过 Agent 的人也不能审
        ok, _ = approval_policy.can_review("bob", "maintainer", {"proposer_id": "alice", "patched_files": {}},
                                           {"creator_id": "bob", "assignee_id": "alice", "started_by": "bob"}, [])
        assert not ok
    finally:
        client.__exit__(None, None, None)


async def test_briefs_before_start_reach_the_agent(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="bob", title="修复截断", goal="负数应截断为 0", assignee_id="alice")
    assert orch.post_user_message(task["task_id"], author_id="bob", content="零保持不变")["mode"] == "brief"
    started = orch.start_assigned_task(task["task_id"], user_id="alice")
    assert started["status"] == "QUEUED" and started["base_commit"]
    seen: dict[str, bool] = {}

    def first(model_input: Any) -> tuple[str, dict[str, Any]]:
        seen["brief"] = "【开始前的补充说明】" in str(model_input) and "零保持不变" in str(model_input)
        return FIX

    res = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(ScriptedToolModel([first, SUBMIT])))
    assert seen == {"brief": True}
    assert res["approval"]["proposer_id"] == "alice"


def test_goal_without_briefs_is_unchanged() -> None:
    assert _goal_with_briefs("目标", [{"event_type": "USER_MESSAGE", "actor_id": "a", "payload": {"mode": "revise", "content": "x"}}]) == "目标"


def test_failed_start_can_be_retried(tmp_path: Path, monkeypatch: Any) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="bob", title="修复截断", goal="负数应截断为 0", assignee_id="alice")
    real = orch.worktrees.create_task_worktree

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("磁盘满了")

    monkeypatch.setattr(orch.worktrees, "create_task_worktree", boom)
    try:
        orch.start_assigned_task(task["task_id"], user_id="alice")
        raise AssertionError("应当失败")
    except RuntimeError:
        pass
    back = store.get_task(task["task_id"])
    assert back["status"] == "ASSIGNED" and back["started_by"] == ""
    monkeypatch.setattr(orch.worktrees, "create_task_worktree", real)
    assert orch.start_assigned_task(task["task_id"], user_id="alice")["status"] == "QUEUED"


def test_overview_keeps_my_older_finished_tasks(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    ids = []
    for i, who in enumerate(["alice", "bob", "bob"]):
        t = store.create_task({"project_id": "proj_ag", "creator_id": who, "title": f"任务{i}", "goal": "目标", "task_id": f"t{i}"})
        store.transition_task(t["task_id"], "CANCELLED")
        ids.append(t["task_id"])
    only_recent, total = store.list_tasks_for_overview("proj_ag", done_limit=2)
    assert {t["task_id"] for t in only_recent} == {"t1", "t2"} and total == 3
    with_mine, _ = store.list_tasks_for_overview("proj_ag", done_limit=2, user_id="alice")
    assert {t["task_id"] for t in with_mine} == {"t0", "t1", "t2"}
