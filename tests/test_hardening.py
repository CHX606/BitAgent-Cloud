"""大团队里会碰到的边角：冲突没解决完、合并中途断电、改派绕过审批、多人同时点、人走了还收提醒。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from typing import Any

import pytest

from bit_agent.cloud import approval_policy, merge_guard, nudges, progress
from bit_agent.cloud.scripted_model import ScriptedToolModel
from test_agent_loop_and_budget import FIX, SUBMIT, _cfg, _setup
from tests.test_rbac_worktree_and_relay import _bootstrap, _offline_task
from tests.test_team_reality import WEEKDAY_NOON, _FakePool, _verified


class _Pool(_FakePool):
    async def execute_in_warm_pool(self, d: Path, command: list[str], *, timeout_s: float) -> Any:
        r = await super().execute_in_warm_pool(d, command, timeout_s=timeout_s)
        r.lease_acquire_ms = 0.0
        return r


def _conflicted(tmp_path: Path) -> tuple[Any, Any, str]:
    """任务和主干改了同一行，合并时有文本冲突。"""
    store, orch, _ = _setup(tmp_path)
    orch.sandbox_pool = _Pool()
    a = _verified(orch, "先合的", {"src/calc.py": "def clamp_non_negative(val: float) -> float:\n    return 1 + val\n"})
    b = _verified(orch, "后合的", {"src/calc.py": "def clamp_non_negative(val: float) -> float:\n    return 2 + val\n"})
    orch.merge_verified_task(a, merger_id="bob")
    assert orch.merge_verified_task(b, merger_id="bob")["merge_report"]["has_conflicts"]
    return store, orch, b


async def test_unresolved_conflicts_never_reach_main(tmp_path: Path) -> None:
    store, orch, b = _conflicted(tmp_path)
    other = ("write_file", {"path": "NOTE.md", "content": "只改了别的\n"})
    # 同步那一轮 Agent 没交差；再返工时只改别的文件就想提交：平台要认得出冲突还在
    real = orch.revise_with_feedback
    quits = _cfg(ScriptedToolModel([("ask_team", {"question": "这个冲突该留哪边？"})]))
    orch.revise_with_feedback = lambda tid, *, feedback: real(tid, feedback=feedback, agent_config=quits)
    await orch.sync_with_main(b, note="")
    orch.revise_with_feedback = real
    assert store.get_task(b)["status"] == "WAITING_INPUT"
    orch._sync_conflicts.clear()  # 相当于服务重启，内存里的清单没了
    seen: dict[str, bool] = {}

    def check(model_input: Any) -> tuple[str, dict[str, Any]]:
        seen["refused"] = "提交被平台拒收" in str(model_input) and "src/calc.py" in str(model_input)
        return ("write_file", {"path": "src/calc.py", "content": "def clamp_non_negative(val: float) -> float:\n    return 3 + val\n"})

    res = await orch.revise_with_feedback(b, feedback=["接着做"], agent_config=_cfg(ScriptedToolModel([other, SUBMIT, check, SUBMIT])))
    assert seen == {"refused": True} and res["task"]["status"] == "WAITING_APPROVAL"


async def test_sync_verifies_against_the_new_main_and_clears_old_verdict(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    orch.sandbox_pool = _Pool()
    a, b = _verified(orch, "甲", {"src/a.py": "A = 1\n"}), _verified(orch, "乙", {"src/b.py": "B = 1\n"})
    orch.merge_verified_task(a, merger_id="bob")
    merge_guard._record_breaks(orch, store.get_task(b), "main", {"message": "坏了", "failed_tests": ["t::x"], "output": ""}, "bob")
    assert progress.build(store, "proj_ag")["others"]["blockers"][0]["kind"] == "breaks_main"
    # 没有要改的：不算失败，直接重新验收，之后就能合
    orig = orch.revise_with_feedback
    orch.revise_with_feedback = lambda tid, *, feedback: orig(tid, feedback=feedback, agent_config=_cfg(ScriptedToolModel([SUBMIT])))
    res = await orch.sync_with_main(b, note="")
    t = store.get_task(b)
    assert res["task"]["status"] == t["status"] == "SUCCEEDED"
    assert t["base_commit"] == orch.worktrees.get_branch_head("proj_ag", "main") and not t["merge_result"]
    assert progress.build(store, "proj_ag")["others"]["blockers"][0]["kind"] == "merge"
    assert (await merge_guard.merge_checked(orch, b, merger_id="bob"))["merge_report"]["merged"]


async def test_late_failed_check_does_not_hide_a_finished_merge(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    a = _verified(orch, "甲", {"src/a.py": "A = 1\n"})
    before = store.raw_merge_result(a)
    orch.merge_verified_task(a, merger_id="erin")
    with pytest.raises(ValueError, match="状态变了"):
        merge_guard._record_breaks(orch, store.get_task(a), "main", {"message": "坏了", "failed_tests": [], "output": ""}, "bob", before)
    assert store.get_task(a)["merge_result"]["merged"]


@pytest.mark.parametrize("landed", [True, False])
def test_merge_killed_midway_recovers(tmp_path: Path, landed: bool) -> None:
    store, orch, _ = _setup(tmp_path)
    a = _verified(orch, "甲", {"src/a.py": "A = 1\n"})
    if landed:
        orch.worktrees.merge_task_branch_to_target("proj_ag", task_id=a, merger_id="bob")

    def stuck(minutes: int) -> None:
        at = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
        with store.session() as db:
            db.execute("UPDATE agent_tasks SET merge_result_json = ? WHERE task_id = ?", (json.dumps({"merging": True, "at": at}), a))

    stuck(1)
    with pytest.raises(ValueError, match="正在合并"):
        orch.check_mergeable(a, merger_id="bob")
    stuck(30)
    if landed:
        with pytest.raises(ValueError, match="已经合并过"):
            orch.check_mergeable(a, merger_id="bob")
        assert store.get_task(a)["merge_result"]["merged"]
    else:
        assert orch.merge_verified_task(a, merger_id="bob")["merge_report"]["merged"]


async def test_reassigning_back_and_forth_does_not_allow_self_approval(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    t = orch.submit_task(project_id="proj_ag", creator_id="erin", assignee_id="alice", title="修复截断", goal="负数应截断为 0")
    tid = t["task_id"]
    orch.start_assigned_task(tid, user_id="alice")
    await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([FIX, SUBMIT])))
    orch.assign_task(tid, assignee_id="bob", user_id="bob")
    note = ("write_file", {"path": "NOTE.md", "content": "bob 写的\n"})
    await orch.revise_with_feedback(tid, feedback=["我来改"], agent_config=_cfg(ScriptedToolModel([note, SUBMIT])))
    orch.assign_task(tid, assignee_id="alice", user_id="bob")
    res = await orch.revise_with_feedback(tid, feedback=["重新提交"], agent_config=_cfg(ScriptedToolModel([SUBMIT])))
    roles = orch.member_roles("proj_ag")
    task = store.get_task(tid)
    assert res["approval"]["proposer_id"] == "alice"
    assert not approval_policy.can_review("bob", "maintainer", res["approval"], task, [], role_of=roles)[0]
    assert approval_policy.can_review("erin", "maintainer", res["approval"], task, [], role_of=roles)[0]


def test_named_approver_doing_the_work_falls_back_to_other_maintainers() -> None:
    rules = [{"rule_id": "r", "pattern": "pay/", "approver_ids": ["bob"], "required_approvals": 1}]
    roles = {"alice": "developer", "bob": "maintainer", "erin": "maintainer"}
    ap, t = {"proposer_id": "bob", "patched_files": {"pay/a.py": ""}}, {"creator_id": "bob", "assignee_id": "bob", "started_by": "bob"}
    assert not approval_policy.can_review("bob", "maintainer", ap, t, rules, role_of=roles)[0]
    assert approval_policy.can_review("erin", "maintainer", ap, t, rules, role_of=roles)[0]
    done = approval_policy.evaluate(ap, task=t, rules=rules, votes=[{"reviewer_id": "erin", "decision": "APPROVED"}], role_of=roles)
    assert done["satisfied"]


def test_task_stuck_before_the_agent_started_is_recovered(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    t = orch.submit_task(project_id="proj_ag", creator_id="alice", title="没跑起来", goal="目标说明")
    assert orch.post_user_message(t["task_id"], author_id="alice", content="再试一次")["mode"] == "revise"
    with store.session() as db:
        db.execute("UPDATE agent_tasks SET updated_at = ? WHERE task_id = ?", ((datetime.now(UTC) - timedelta(minutes=5)).isoformat(), t["task_id"]))
    assert orch.reap_stale() == [t["task_id"]] and store.get_task(t["task_id"])["status"] == "FAILED"


def test_dropped_work_can_be_closed_but_merged_work_cannot(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    a, b = _verified(orch, "不合了", {"src/a.py": "A = 1\n"}), _verified(orch, "合了", {"src/b.py": "B = 1\n"})
    with pytest.raises(ValueError):
        orch.cancel_assigned_task(a, user_id="alice", reason="开发者不能扔掉验收过的")
    assert orch.cancel_assigned_task(a, user_id="bob", reason="方向变了")["status"] == "CANCELLED"
    orch.merge_verified_task(b, merger_id="bob")
    with pytest.raises(ValueError, match="已经合并"):
        orch.cancel_assigned_task(b, user_id="bob", reason="x")


async def test_simultaneous_rework_messages_start_one_agent(tmp_path: Path) -> None:
    import httpx

    client, h = _bootstrap(tmp_path, "many.db")
    try:
        orch = client.app.state.orchestrator
        tid = _offline_task(client, h["alice_dev"], "并发返工")["task"]["task_id"]
        live = {"now": 0, "peak": 0, "runs": 0}

        async def fake(task_id: str, **_: Any) -> dict[str, Any]:
            orch.store.transition_task(task_id, "RUNNING")
            live["now"] += 1
            live["runs"] += 1
            live["peak"] = max(live["peak"], live["now"])
            await asyncio.sleep(0.3)
            live["now"] -= 1
            orch.store.transition_task(task_id, "FAILED")
            return {}

        orch._execute_until_approval = fake
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://t") as c:
            rs = await asyncio.gather(*(
                c.post(f"/api/v1/tasks/{tid}/messages", headers=h[u], json={"content": f"改 {u}"})
                for u in ("alice_dev", "bob_maintainer", "carol_owner") * 2
            ))
            await asyncio.sleep(0.8)
        assert sorted(r.json()["mode"] for r in rs) == ["revise"] + ["steer"] * 5
        assert live["runs"] == live["peak"] == 1
    finally:
        client.__exit__(None, None, None)


def test_people_who_left_get_nothing_and_maintainers_are_nudged_instead(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    t = orch.submit_task(project_id="proj_ag", creator_id="bob", assignee_id="alice", title="没人接的活", goal="目标说明")
    with store.session() as db:
        db.execute("UPDATE task_events SET created_at = ? WHERE task_id = ?", ((WEEKDAY_NOON - timedelta(days=2)).isoformat(), t["task_id"]))
        db.execute("DELETE FROM notifications")
    store.set_user_disabled("alice", True)
    assert nudges.auto(store, now=WEEKDAY_NOON) == 2
    assert store.list_notifications("alice") == [] and store.list_notifications("bob") and store.list_notifications("erin")


def test_freeze_waits_for_the_owner_not_maintainers(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    store.set_project_member("proj_ag", "erin", "owner")
    _verified(orch, "甲", {"src/a.py": "A = 1\n"})
    store.update_project_settings("proj_ag", merge_freeze="发版")
    assert progress.build(store, "proj_ag")["others"]["blockers"][0]["waiting_on"] == ["erin"]


def test_impossible_date_is_refused(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "date.db")
    try:
        body = {"project_id": "proj_relay", "title": "日期", "goal": "目标说明", "assignee_id": "alice_dev", "due_on": "2026-02-30"}
        assert client.post("/api/v1/tasks", headers=h["bob_maintainer"], json=body).status_code == 422
        assert client.post("/api/v1/tasks", headers=h["bob_maintainer"], json={**body, "due_on": "2026-02-28"}).status_code == 200
    finally:
        client.__exit__(None, None, None)
