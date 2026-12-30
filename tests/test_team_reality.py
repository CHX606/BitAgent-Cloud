"""大团队里真会碰到的事：合起来才坏、没人审、有人离职、封版。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from typing import Any

import pytest

from bit_agent.cloud import merge_guard, nudges
from bit_agent.cloud.orchestrator import CloudAgentOrchestrator
from test_agent_loop_and_budget import _setup
from tests.test_rbac_worktree_and_relay import _bootstrap


class _FakePool:
    """按工作区里的内容决定测试结果：calc 改了名字而 use 还在用旧名字，就是“合起来才坏”。"""

    def __init__(self) -> None:
        self.runs = 0
        self.down = False

    async def execute_in_warm_pool(self, d: Path, command: list[str], *, timeout_s: float) -> Any:
        if self.down:
            raise RuntimeError("Docker 没有响应")
        self.runs += 1
        use, calc = Path(d) / "src/use.py", (Path(d) / "src/calc.py").read_text(encoding="utf-8")
        bad = use.exists() and "clamp_non_negative" in use.read_text(encoding="utf-8") and "def clamp_non_negative" not in calc
        out = "FAILED tests/test_use.py::test_use\nPASSED tests/test_calc.py::test_positive\n" if bad else "PASSED tests/test_calc.py::test_positive\n"

        class R:
            def to_dict(self) -> dict[str, Any]:
                return {"exit_code": 1 if bad else 0, "stdout": out, "stderr": ""}

        return R()


def _verified(orch: CloudAgentOrchestrator, title: str, files: dict[str, str]) -> str:
    """造一个“验收通过、等着合并”的任务，分支上有一次提交。"""
    t = orch.submit_task(project_id="proj_ag", creator_id="alice", title=title, goal="目标说明")
    wt = Path(t["worktree_path"])
    for rel, text in files.items():
        (wt / rel).write_text(text, encoding="utf-8", newline="")
    orch.worktrees.commit_all_in_worktree(wt, author_name="alice", message=title)
    with orch.store.session() as db:
        db.execute("UPDATE agent_tasks SET status = 'SUCCEEDED' WHERE task_id = ?", (t["task_id"],))
    return t["task_id"]


RENAMED = {"src/calc.py": "def clamp(val: float) -> float:\n    return max(0.0, val)\n"}
USES_OLD = {"src/use.py": "from calc import clamp_non_negative\n"}


async def test_two_green_branches_that_break_together_are_not_merged(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    pool = orch.sandbox_pool = _FakePool()
    a, b = _verified(orch, "改名", RENAMED), _verified(orch, "新用法", USES_OLD)
    first = await merge_guard.merge_checked(orch, a, merger_id="bob")
    assert first["merge_report"]["merged"] and pool.runs == 0  # 主干没变过：分支验收过，不用再跑

    head = orch.worktrees.get_branch_head("proj_ag", "main")
    second = await merge_guard.merge_checked(orch, b, merger_id="bob")
    rep = second["merge_report"]
    assert not rep["merged"] and rep["breaks_main"]["failed_tests"] == ["tests/test_use.py::test_use"]
    assert orch.worktrees.get_branch_head("proj_ag", "main") == head  # 主干一动不动
    assert any("弄坏测试" in n["title"] for n in store.list_notifications("alice"))

    # 负责人发句话就走“同步主干”，而不是说任务已经结束
    assert orch.post_user_message(b, author_id="alice", content="同步主干")["mode"] == "sync"

    # 修好之后能合
    wt = Path(store.get_task(b)["worktree_path"])
    orch.worktrees.merge_target_into_worktree(wt, "main")
    (wt / "src/use.py").write_text("from calc import clamp\n", encoding="utf-8")
    orch.worktrees.commit_all_in_worktree(wt, author_name="alice", message="用新名字")
    assert (await merge_guard.merge_checked(orch, b, merger_id="bob"))["merge_report"]["merged"]


async def test_merge_without_sandbox_needs_an_explicit_decision(tmp_path: Path) -> None:
    _, orch, _ = _setup(tmp_path)
    pool = orch.sandbox_pool = _FakePool()
    a, b = _verified(orch, "甲", {"src/a.py": "A = 1\n"}), _verified(orch, "乙", {"src/b.py": "B = 1\n"})
    await merge_guard.merge_checked(orch, a, merger_id="bob")
    pool.down = True
    rep = (await merge_guard.merge_checked(orch, b, merger_id="bob"))["merge_report"]
    assert not rep["merged"] and rep["needs_force"] and "Docker" in rep["message"]
    assert (await merge_guard.merge_checked(orch, b, merger_id="bob", force=True))["merge_report"]["merged"]


async def test_main_moving_during_the_check_is_checked_again(tmp_path: Path) -> None:
    _, orch, _ = _setup(tmp_path)
    pool = orch.sandbox_pool = _FakePool()
    a, b, c = _verified(orch, "甲", {"src/a.py": "A = 1\n"}), _verified(orch, "新用法", USES_OLD), _verified(orch, "改名", RENAMED)
    await merge_guard.merge_checked(orch, a, merger_id="bob")
    real = pool.execute_in_warm_pool
    raced = []

    async def slow(d: Path, command: list[str], *, timeout_s: float) -> Any:
        out = await real(d, command, timeout_s=timeout_s)
        if not raced:  # 第一次跑测试时，别人把“改名”合进了主干
            raced.append(1)
            orch.merge_verified_task(c, merger_id="erin")
        return out

    pool.execute_in_warm_pool = slow
    rep = (await merge_guard.merge_checked(orch, b, merger_id="bob"))["merge_report"]
    assert raced and not rep["merged"] and rep["breaks_main"]  # 用新主干重新测，发现合不到一起


async def test_merge_freeze_only_lets_owners_through(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    store.set_project_member("proj_ag", "erin", "owner")
    store.update_project_settings("proj_ag", merge_freeze="周五发版")
    a = _verified(orch, "甲", {"src/a.py": "A = 1\n"})
    with pytest.raises(ValueError, match="封版中.*周五发版"):
        await merge_guard.merge_checked(orch, a, merger_id="bob")
    assert (await merge_guard.merge_checked(orch, a, merger_id="erin"))["merge_report"]["merged"]


# ===== 催办 =====

WEEKDAY_NOON = datetime(2026, 12, 23, 12, 0).astimezone().astimezone(UTC)  # 周三中午


def _stale_assigned(store: Any, orch: Any) -> str:
    t = orch.submit_task(project_id="proj_ag", creator_id="bob", title="没人动的活", goal="目标说明", assignee_id="alice")
    with store.session() as db:
        db.execute("UPDATE task_events SET created_at = ? WHERE task_id = ?",
                   ((WEEKDAY_NOON - timedelta(days=2)).isoformat(), t["task_id"]))
        db.execute("DELETE FROM notifications")
    return t["task_id"]


def test_auto_nudge_once_a_day_and_never_at_night(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    _stale_assigned(store, orch)
    assert nudges.auto(store, now=WEEKDAY_NOON - timedelta(hours=9)) == 0  # 凌晨
    assert nudges.auto(store, now=WEEKDAY_NOON + timedelta(days=3)) == 0  # 周六
    assert nudges.auto(store, now=WEEKDAY_NOON) == 1
    n = store.list_notifications("alice")[0]
    assert n["kind"] == "nudge" and n["title"].startswith("等你开始任务") and "2 天" in n["body"]
    with store.session() as db:
        db.execute("UPDATE notifications SET created_at = ?", (WEEKDAY_NOON.isoformat(),))
    assert nudges.auto(store, now=WEEKDAY_NOON + timedelta(hours=3)) == 0
    assert nudges.auto(store, now=WEEKDAY_NOON + timedelta(hours=25)) == 1


def test_overdue_reminds_doer_and_dispatcher(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    orch.submit_task(project_id="proj_ag", creator_id="bob", title="要赶的活", goal="目标说明", assignee_id="alice", due_on="2026-12-01")
    with store.session() as db:
        db.execute("DELETE FROM notifications")
        db.execute("UPDATE task_events SET created_at = ?", (WEEKDAY_NOON.isoformat(),))
    assert nudges.auto(store, now=WEEKDAY_NOON) == 2
    assert {store.list_notifications(u)[0]["title"] for u in ("alice", "bob")} == {"已过截止日：要赶的活"}


def test_manual_nudge_tells_the_right_person_and_is_limited(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    t = store.get_task(_stale_assigned(store, orch))
    with pytest.raises(ValueError, match="等你自己开始任务"):
        nudges.manual(store, t, user_id="alice")
    assert nudges.manual(store, t, user_id="bob") == ["alice"]
    with pytest.raises(ValueError, match="刚催过"):
        nudges.manual(store, t, user_id="erin")


# ===== 离职交接 =====


def test_member_with_open_tasks_must_hand_over_before_removal(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "handover.db")
    try:
        store = client.app.state.store
        r = client.post("/api/v1/tasks", headers=h["bob_maintainer"], json={
            "project_id": "proj_relay", "title": "艾丽丝的活", "goal": "目标说明", "assignee_id": "alice_dev"})
        tid = r.json()["task"]["task_id"]
        url = "/api/v1/projects/proj_relay/members/alice_dev"
        blocked = client.delete(url, headers=h["carol_owner"])
        assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "open_tasks"
        assert blocked.json()["detail"]["titles"] == ["艾丽丝的活"]
        # 不能交给只读成员；失败时人还在、活也还在他手上
        assert client.delete(f"{url}?handover_to=dave_viewer", headers=h["carol_owner"]).status_code == 400
        assert store.get_member_role("proj_relay", "alice_dev") == "developer"
        ok = client.delete(f"{url}?handover_to=erin_dev", headers=h["carol_owner"])
        assert ok.status_code == 200, ok.text
        assert store.get_task(tid)["assignee_id"] == "erin_dev" and store.get_member_role("proj_relay", "alice_dev") is None
        assert any(n["title"].startswith("派给你的任务") for n in store.list_notifications("erin_dev"))
    finally:
        client.__exit__(None, None, None)


def test_requirement_notification_points_at_the_requirement(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "ref.db")
    try:
        r = client.post("/api/v1/projects/proj_relay/requirements", headers=h["dave_viewer"],
                        json={"title": "支持导出", "body": "能导出成表格"})
        rid = r.json()["requirement"]["requirement_id"]
        n = client.app.state.store.list_notifications("bob_maintainer")[0]
        assert (n["kind"], n["ref_id"], n["task_id"]) == ("requirement", rid, "")
    finally:
        client.__exit__(None, None, None)


def test_merge_report_shape_is_json(tmp_path: Path) -> None:
    """breaks_main 存进数据库后，概览里能原样读出来。"""
    store, orch, _ = _setup(tmp_path)
    tid = _verified(orch, "甲", {"src/a.py": "A = 1\n"})
    merge_guard._record_breaks(orch, store.get_task(tid), "main", {"message": "坏了", "failed_tests": ["t::x"], "output": "o"}, "bob")
    assert json.loads(store.raw_merge_result(tid))["breaks_main"]["failed_tests"] == ["t::x"]
    # 再合一次会重新检查，不会被上次的结论挡住
    assert orch.check_mergeable(tid, merger_id="bob")[1] == "main"
