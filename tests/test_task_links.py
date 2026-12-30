"""前置任务、优先级和截止日。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bit_agent.cloud import task_links
from bit_agent.cloud.rbac import PermissionDeniedError
from test_agent_loop_and_budget import _setup


def _mk(orch: Any, title: str, **kw: Any) -> dict[str, Any]:
    kw.setdefault("creator_id", "bob")
    kw.setdefault("assignee_id", "alice")
    return orch.submit_task(project_id="proj_ag", title=title, goal="目标说明", **kw)


def _mark_merged(store: Any, task_id: str, **extra: Any) -> None:
    with store.session() as db:
        db.execute("UPDATE agent_tasks SET status='SUCCEEDED', merge_result_json=? WHERE task_id=?",
                   (json.dumps({"merged": True, **extra}), task_id))


def test_blocked_until_every_dependency_is_on_main(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    a, b = _mk(orch, "甲"), _mk(orch, "乙")
    c = _mk(orch, "丙", depends_on=[a["task_id"], b["task_id"]])
    with pytest.raises(ValueError, match="前置任务还没合并"):
        orch.start_assigned_task(c["task_id"], user_id="alice")
    _mark_merged(store, a["task_id"])
    assert task_links.notify_unblocked(store, store.get_task(a["task_id"])) == []
    _mark_merged(store, b["task_id"])
    assert task_links.notify_unblocked(store, store.get_task(b["task_id"])) == [c["task_id"]]
    assert store.list_notifications("alice")[0]["title"].startswith("可以开始了")
    # 前置合并后又撤回：重新挡住
    _mark_merged(store, b["task_id"], reverted={"commit": "x"})
    with pytest.raises(ValueError, match="乙"):
        orch.start_assigned_task(c["task_id"], user_id="alice")
    _mark_merged(store, b["task_id"])
    assert orch.start_assigned_task(c["task_id"], user_id="alice")["status"] == "QUEUED"


def test_own_task_with_dependency_waits_too(tmp_path: Path) -> None:
    _, orch, _ = _setup(tmp_path)
    a = _mk(orch, "甲")
    own = _mk(orch, "自己的", creator_id="alice", assignee_id="", depends_on=[a["task_id"]])
    assert own["status"] == "ASSIGNED" and own["assignee_id"] == "alice" and own["worktree_path"] == ""


def test_cycles_and_foreign_tasks_are_refused(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    a, b = _mk(orch, "甲"), _mk(orch, "乙")
    orch.update_schedule(b["task_id"], user_id="bob", depends_on=[a["task_id"]])
    with pytest.raises(ValueError, match="一圈"):
        orch.update_schedule(a["task_id"], user_id="bob", depends_on=[b["task_id"]])
    with pytest.raises(ValueError, match="不存在"):
        orch.update_schedule(a["task_id"], user_id="bob", depends_on=["task_nope"])


def test_schedule_permissions(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    a = _mk(orch, "甲", priority=1, due_on="2027-01-05")
    assert (a["priority"], a["due_on"], a["plan_first"], a["kind"]) == (1, "2027-01-05", 0, "task")
    with pytest.raises(PermissionDeniedError):
        orch.update_schedule(a["task_id"], user_id="alice", priority=0)
    assert orch.update_schedule(a["task_id"], user_id="bob", priority=0, due_on="")["due_on"] == ""
    orch.start_assigned_task(a["task_id"], user_id="alice")
    with pytest.raises(ValueError, match="已经开始"):
        orch.update_schedule(a["task_id"], user_id="bob", depends_on=[])
