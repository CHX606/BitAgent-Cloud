"""先出方案再写代码：只读写方案、审批人同意后才动手、要求修改会重写；权限、并发、失败恢复。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from bit_agent.cloud import plans
from bit_agent.cloud.db import BudgetCircuitOpenError, OptimisticLockConflictError
from bit_agent.cloud.rbac import PermissionDeniedError
from bit_agent.cloud.scheduler import TaskScheduler
from bit_agent.cloud.scripted_model import ScriptedToolModel
from test_agent_loop_and_budget import FIX, SUBMIT, _cfg, _setup
from tests.test_assignment import _wait
from tests.test_members_and_notifications import _clear, _unread
from tests.test_rbac_worktree_and_relay import PATCH, _bootstrap

READ = ("read_file", {"path": "src/calc.py"})


def _plan(text: str) -> tuple[str, dict[str, Any]]:
    return ("submit_plan", {"plan": f"## 目标\n负数截断为 0\n## 改动\n- src/calc.py：{text}\n## 风险和要确认的问题\n无"})


def _task(orch: Any, **kw: Any) -> str:
    return orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0", plan_first=True, **kw)["task_id"]


def _types(store: Any, tid: str) -> list[str]:
    return [e["event_type"] for e in store.list_task_events(tid)]


async def test_plan_then_approve_then_code_and_revision_keeps_plan(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    tid = _task(orch)
    # 调度器这类调用方拿到的返回值形状不变，只是没有补丁
    res = await TaskScheduler(orch, slots=1).run_agent_phase(tid, agent_config=_cfg(ScriptedToolModel([READ, _plan("用 max 截断")])))
    assert res["task"]["status"] == "PLAN_REVIEW" and res["approval"] is None
    assert tid not in orch.active_runs and tid not in orch.leased
    assert res["task"]["tokens_used"] == 2 * 920  # 写方案的用量照常记账
    assert store.get_project("proj_ag")["tokens_used_today"] == 2 * 920
    assert store.list_patch_approvals(task_id=tid) == []
    plan = plans.list_for(store, tid)[0]
    assert (plan["version"], plan["status"], plan["author_id"]) == (1, "PENDING", "alice")
    # 能审的两位维护者收到提醒，干活的人没有
    assert {u for u in ("alice", "bob", "erin") if store.list_notifications(u)} == {"bob", "erin"}
    assert store.list_notifications("bob")[0]["kind"] == "plan_review"

    seen: dict[str, bool] = {}

    def code(model_input: Any) -> tuple[str, dict[str, Any]]:
        seen["plan"] = "用 max 截断" in str(model_input) and "零保持不变" in str(model_input)
        return FIX

    res = await orch.decide_plan(plan["plan_id"], reviewer_id="bob", decision="APPROVED", comment="零保持不变",
                                 agent_config=_cfg(ScriptedToolModel([code, SUBMIT])))
    assert seen == {"plan": True}
    assert res["task"]["status"] == "WAITING_APPROVAL" and res["approval"]["patched_files"]
    # 写代码这一轮有完整的步数，不被写方案用掉的挤占
    assert res["task"]["max_steps"] == 3 + 20
    assert "PLAN_APPROVED" in _types(store, tid)
    note = store.list_notifications("alice")[0]
    assert note["kind"] == "plan_review" and "同意了方案" in note["title"]
    assert all(n["read_at"] for n in store.list_notifications("erin") if n["kind"] == "plan_review")

    # 之后返工照旧改代码，而且还带着方案
    assert orch.post_user_message(tid, author_id="bob", content="加一行说明")["mode"] == "revise"
    seen.clear()
    res = await orch.revise_with_feedback(tid, feedback=["加一行说明"], agent_config=_cfg(ScriptedToolModel([code, SUBMIT])))
    assert seen == {"plan": True} and res["task"]["status"] == "WAITING_APPROVAL"
    assert len(plans.list_for(store, tid)) == 1


async def test_planning_only_offers_read_tools(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    tid = _task(orch)
    offered: list[set[str]] = []

    class Spy(ScriptedToolModel):
        async def get_response(self, system_instructions: Any, input: Any, model_settings: Any, tools: Any, *a: Any, **k: Any) -> Any:
            offered.append({t.name for t in tools})
            assert "只读代码" in system_instructions
            return await super().get_response(system_instructions, input, model_settings, tools, *a, **k)

    await orch.execute_until_approval(tid, agent_config=_cfg(Spy([("submit_plan", {"plan": "太短"}), _plan("截断")])))
    assert offered[0] == {"list_files", "read_file", "search_code", "delegate_investigation", "submit_plan"}
    assert len(offered) == 2  # 太短的方案被退回，重新交了一次

    # 硬要写文件：直接失败，磁盘和方案都没有变化
    tid2 = _task(orch)
    with pytest.raises(Exception):
        await orch.execute_until_approval(tid2, agent_config=_cfg(ScriptedToolModel([FIX, _plan("截断")])))
    t = store.get_task(tid2)
    assert t["status"] == "FAILED" and "写方案没有成功" in t["error_message"] and plans.list_for(store, tid2) == []
    assert "return val\n" in (Path(t["worktree_path"]) / "src/calc.py").read_text(encoding="utf-8")


async def test_request_changes_rewrites_plan_by_decision_and_by_message(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    tid = _task(orch)
    first = (await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([_plan("第一版写法")]))))["plan"]
    with pytest.raises(ValueError, match="要改什么"):
        await orch.decide_plan(first["plan_id"], reviewer_id="bob", decision="CHANGES", comment="  ")

    seen: dict[str, bool] = {}

    def v2(model_input: Any) -> tuple[str, dict[str, Any]]:
        seen["v2"] = "第一版写法" in str(model_input) and "补上测试" in str(model_input)
        # 写方案途中的消息按插话处理，结尾提示交的是方案
        seen["steer"] = orch.post_user_message(tid, author_id="alice", content="别动接口")["mode"] == "steer"
        return READ

    def v2_submit(model_input: Any) -> tuple[str, dict[str, Any]]:
        seen["steered"] = "别动接口" in str(model_input) and "照常调用 submit_plan" in str(model_input)
        return _plan("第二版写法")

    res = await orch.decide_plan(first["plan_id"], reviewer_id="bob", decision="CHANGES", comment="补上测试",
                                 agent_config=_cfg(ScriptedToolModel([v2, v2_submit])))
    assert res["task"]["status"] == "PLAN_REVIEW" and res["plan"]["version"] == 2
    old = plans.get(store, first["plan_id"])
    assert (old["status"], old["reviewer_id"], old["comment"]) == ("CHANGES", "bob", "补上测试")

    # 直接发消息等于要求修改；干活的人自己也可以
    post = orch.post_user_message(tid, author_id="alice", content="文件名要对齐")
    assert post["mode"] == "revise" and post["event"]["event_type"] == "USER_MESSAGE"
    assert store.get_task(tid)["status"] == "PLANNING"

    def v3(model_input: Any) -> tuple[str, dict[str, Any]]:
        text = str(model_input)
        seen["v3"] = "第二版写法" in text and text.count("文件名要对齐") == 1 and "补上测试" not in text
        return _plan("第三版写法")

    res = await orch.revise_with_feedback(tid, feedback=["文件名要对齐"], agent_config=_cfg(ScriptedToolModel([v3])))
    assert seen == {"v2": True, "steer": True, "steered": True, "v3": True}
    assert res["task"]["status"] == "PLAN_REVIEW" and [p["status"] for p in plans.list_for(store, tid)] == ["CHANGES", "CHANGES", "PENDING"]
    assert _types(store, tid).count("PLAN_CHANGES") == 2
    with pytest.raises(OptimisticLockConflictError):  # 旧页面上点旧版本
        await orch.decide_plan(first["plan_id"], reviewer_id="bob", decision="APPROVED")


async def test_who_can_review(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    tid = orch.submit_task(project_id="proj_ag", creator_id="bob", title="修复截断", goal="负数应截断", plan_first=True)["task_id"]
    plan = (await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([_plan("截断")]))))["plan"]
    for who, why in (("bob", "不能审批自己"), ("alice", "只有维护者"), ("nobody", "不是项目成员")):
        with pytest.raises(PermissionDeniedError, match=why):
            await orch.decide_plan(plan["plan_id"], reviewer_id=who, decision="APPROVED")
    # 改派给别人以后，写出这版方案的人仍然不能审
    assert orch.assign_task(tid, assignee_id="alice", user_id="erin")["status"] == "PLAN_REVIEW"
    with pytest.raises(PermissionDeniedError, match="不能审批自己"):
        await orch.decide_plan(plan["plan_id"], reviewer_id="bob", decision="APPROVED")
    # 项目里只剩干活的人能审：允许自己审
    store.remove_project_member("proj_ag", "erin")
    state = plans.viewer_state(store, store.get_task(tid), plan, user_id="bob", role_of=orch.member_roles("proj_ag"))
    assert state == {"can_review": True, "can_close": True, "reason": ""}
    res = await orch.decide_plan(plan["plan_id"], reviewer_id="bob", decision="APPROVED", agent_config=_cfg(ScriptedToolModel([FIX, SUBMIT])))
    assert res["task"]["status"] == "WAITING_APPROVAL" and res["approval"]["proposer_id"] == "alice"


async def test_failures_can_be_retried_and_still_write_a_plan(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path, max_steps=3)

    async def failed(tid: str, script: list[Any], error: Any, text: str) -> None:
        with pytest.raises(error):
            await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel(script)))
        t = store.get_task(tid)
        assert t["status"] == "FAILED" and text in t["error_message"] and "重新写方案" in t["error_message"]

    def broken(_: Any) -> Any:
        raise RuntimeError("模型服务断开")

    tid = _task(orch)
    await failed(tid, [READ, READ, READ, READ], RuntimeError, "步数用完")
    await failed(_task(orch), [broken], RuntimeError, "模型服务断开")
    await failed(_task(orch), [], RuntimeError, "没有交出方案")
    await failed(_task(orch, token_budget=100), [_plan("截断")], BudgetCircuitOpenError, "Token 预算不足")

    # 发消息重来：还是写方案，带上消息内容，不会跳过方案去写代码
    assert orch.post_user_message(tid, author_id="alice", content="少读点文件")["mode"] == "revise"
    seen: list[bool] = []

    def again(model_input: Any) -> tuple[str, dict[str, Any]]:
        seen.append("少读点文件" in str(model_input))
        return _plan("截断")

    res = await orch.revise_with_feedback(tid, feedback=["少读点文件"], agent_config=_cfg(ScriptedToolModel([again])))
    assert seen == [True] and res["task"]["status"] == "PLAN_REVIEW" and res["approval"] is None


async def test_dead_server_while_planning_is_taken_over(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    tid = _task(orch)
    plan = (await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([_plan("截断")]))))["plan"]
    assert orch.reap_stale(stale_seconds=-5) == []  # 等人审的任务没有租约问题
    # 有了结论、Agent 还没跑起来服务器就挂了：租约已经登记，超时后标成中断
    orch.post_user_message(tid, author_id="bob", content="再细一点")
    assert store.get_task(tid)["status"] == "PLANNING"
    orch.claim(tid)
    assert orch.heartbeat() == 1  # 写方案时照常续租
    orch.leased.clear()
    assert orch.reap_stale(stale_seconds=-5) == [tid]
    assert store.get_task(tid)["status"] == "FAILED"
    assert orch.post_user_message(tid, author_id="bob", content="继续")["mode"] == "revise"
    res = await orch.revise_with_feedback(tid, feedback=["继续"], agent_config=_cfg(ScriptedToolModel([_plan("更细的写法")])))
    assert res["plan"]["version"] == plan["version"] + 1


async def test_not_started_after_decision_is_marked_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, orch, _ = _setup(tmp_path)
    tid = _task(orch)
    plan = (await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([_plan("截断")]))))["plan"]
    for key in ("API_KEY", "BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(ValueError, match="未配置模型"):
        await orch.decide_plan(plan["plan_id"], reviewer_id="bob", decision="APPROVED")
    assert store.get_task(tid)["status"] == "FAILED"
    # 方案已经同意，重来时直接写代码
    orch.post_user_message(tid, author_id="alice", content="再来")
    res = await orch.revise_with_feedback(tid, feedback=["再来"], agent_config=_cfg(ScriptedToolModel([FIX, SUBMIT])))
    assert res["task"]["status"] == "WAITING_APPROVAL"


async def test_only_one_decision_wins(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    tid = _task(orch)
    plan = (await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([_plan("截断")]))))["plan"]

    def close(_: int) -> str:
        try:
            orch.close_plan(tid, user_id="erin", reason="不做了")
            return "closed"
        except (OptimisticLockConflictError, ValueError):
            return "lost"

    def approve(_: int) -> str:
        try:
            asyncio.run(orch.decide_plan(plan["plan_id"], reviewer_id="bob", decision="APPROVED",
                                         agent_config=_cfg(ScriptedToolModel([FIX, SUBMIT]))))
            return "approved"
        except (OptimisticLockConflictError, ValueError):
            return "lost"

    with ThreadPoolExecutor(6) as pool:
        jobs = [pool.submit(fn, i) for i in range(3) for fn in (close, approve)]
        got = await asyncio.to_thread(lambda: sorted(j.result() for j in jobs))
    assert got.count("lost") == 5
    status = store.get_task(tid)["status"]
    assert status == ("CANCELLED" if "closed" in got else "WAITING_APPROVAL")
    assert plans.get(store, plan["plan_id"])["status"] == ("CLOSED" if "closed" in got else "APPROVED")


async def test_plain_tasks_are_untouched(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")
    res = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(ScriptedToolModel([FIX, SUBMIT])))
    assert res["task"]["status"] == "WAITING_APPROVAL" and "STATE_PLANNING" not in _types(store, task["task_id"])


def test_http_flow_and_permissions(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "plans.db")
    try:
        orch = client.app.state.orchestrator
        real_run = orch.execute_until_approval
        orch.execute_until_approval = lambda tid, **kw: real_run(
            tid, use_live_llm=False, offline_patch_override=PATCH, revision_feedback=kw.get("revision_feedback")
        )

        def new_plan(title: str) -> tuple[str, str]:
            r = client.post("/api/v1/tasks", headers=h["alice_dev"], json={
                "project_id": "proj_relay", "title": title, "goal": "把负数截断为 0", "plan_first": True, "run_in_background": True})
            assert r.status_code == 200, r.text
            tid = r.json()["task"]["task_id"]
            _wait(client, h["alice_dev"], tid, "PLAN_REVIEW")
            return tid, client.get(f"/api/v1/tasks/{tid}/plans", headers=h["alice_dev"]).json()["plans"][-1]["plan_id"]

        _clear(client, h)
        tid, pid = new_plan("先出方案的活")
        url = f"/api/v1/tasks/{tid}"
        assert _unread(client, h["bob_maintainer"])["items"][0]["kind"] == "plan_review"

        def viewer(who: str) -> dict[str, Any]:
            return client.get(f"{url}/plans", headers=h[who]).json()["viewer"]

        assert viewer("bob_maintainer") == {"can_review": True, "can_close": True, "reason": ""}
        assert viewer("alice_dev") == {"can_review": False, "can_close": False, "reason": "不能审批自己负责的任务"}
        assert viewer("dave_viewer")["reason"] == "只有维护者可以审批"

        def decide(who: str, plan_id: str, decision: str, comment: str = "") -> Any:
            return client.post(f"/api/v1/plans/{plan_id}/decide", headers=h[who], json={"decision": decision, "comment": comment})

        assert decide("alice_dev", pid, "APPROVED").status_code == 403
        assert decide("dave_viewer", pid, "CHANGES", "改").status_code == 403
        assert decide("bob_maintainer", pid, "CHANGES").status_code == 400
        assert decide("bob_maintainer", "plan_none", "APPROVED").status_code == 404
        assert decide("bob_maintainer", pid, "REJECTED").status_code == 422
        # 不在项目里的人看不到也审不了
        client.app.state.store.remove_project_member("proj_relay", "erin_dev")
        assert client.get(f"{url}/plans", headers=h["erin_dev"]).status_code == 403
        assert decide("erin_dev", pid, "APPROVED").status_code == 403

        # 发消息：走现有的返工接口，重写一版
        m = client.post(f"{url}/messages", headers=h["bob_maintainer"], json={"content": "写细一点"})
        assert m.status_code == 200 and m.json()["mode"] == "revise"
        _wait(client, h["alice_dev"], tid, "PLAN_REVIEW")
        items = client.get(f"{url}/plans", headers=h["dave_viewer"]).json()["plans"]
        assert [(p["version"], p["status"]) for p in items] == [(1, "CHANGES"), (2, "PENDING")]
        assert decide("bob_maintainer", pid, "APPROVED").status_code == 409

        r = decide("bob_maintainer", items[-1]["plan_id"], "APPROVED", "可以")
        assert r.status_code == 200 and r.json()["plan"]["status"] == "APPROVED"
        assert decide("carol_owner", items[-1]["plan_id"], "APPROVED").status_code == 409
        d = _wait(client, h["alice_dev"], tid, "WAITING_APPROVAL")
        assert d["approvals"][0]["proposer_id"] == "alice_dev"
        assert client.post(f"{url}/plan/close", headers=h["bob_maintainer"], json={"reason": "不要"}).status_code == 400

        # 方案阶段关闭任务
        tid2, pid2 = new_plan("不做了的活")
        close = f"/api/v1/tasks/{tid2}/plan/close"
        assert client.post(close, headers=h["alice_dev"], json={"reason": "x"}).status_code == 403
        assert client.post(close, headers=h["bob_maintainer"], json={"reason": "  "}).status_code == 400
        r = client.post(close, headers=h["bob_maintainer"], json={"reason": "需求取消"})
        assert r.status_code == 200 and r.json()["task"]["status"] == "CANCELLED"
        assert "需求取消" in r.json()["task"]["error_message"]
        assert decide("bob_maintainer", pid2, "APPROVED").status_code == 409
        assert "关闭了任务" in _unread(client, h["alice_dev"])["items"][0]["title"]

        # 派给别人的任务：派活的人能审方案
        r = client.post("/api/v1/tasks", headers=h["bob_maintainer"], json={
            "project_id": "proj_relay", "title": "派出去的活", "goal": "把负数截断为 0", "plan_first": True, "assignee_id": "alice_dev"})
        tid3 = r.json()["task"]["task_id"]
        assert client.post(f"/api/v1/tasks/{tid3}/start", headers=h["alice_dev"]).status_code == 200
        _wait(client, h["alice_dev"], tid3, "PLAN_REVIEW")
        d3 = client.get(f"/api/v1/tasks/{tid3}/plans", headers=h["bob_maintainer"]).json()
        assert d3["viewer"]["can_review"]
        # 归档的项目不能再审
        client.app.state.store.set_project_archived("proj_relay", True)
        assert decide("bob_maintainer", d3["plans"][0]["plan_id"], "APPROVED").status_code == 403
        d3 = client.get(f"/api/v1/tasks/{tid3}/plans", headers=h["bob_maintainer"]).json()
        assert d3["viewer"]["reason"] == "项目已归档，只能查看"
    finally:
        client.__exit__(None, None, None)
