"""Agent 停下来问人，以及原地打转时自动停下。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bit_agent.cloud import progress
from bit_agent.cloud.agent_loop import STUCK_STOP, STUCK_WARN
from bit_agent.cloud.scripted_model import ScriptedToolModel
from test_agent_loop_and_budget import FIX, SUBMIT, _cfg, _setup

READ = ("read_file", {"path": "src/calc.py", "start_line": 1, "end_line": 2})
SEARCH = ("search_code", {"pattern": "clamp"})


def _task(orch: Any) -> str:
    t = orch.submit_task(project_id="proj_ag", creator_id="bob", assignee_id="alice", title="修复截断", goal="负数应截断为 0")
    orch.start_assigned_task(t["task_id"], user_id="alice")
    return t["task_id"]


async def test_question_pauses_and_answer_resumes_with_staged_work(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    tid = _task(orch)
    ask = ("ask_team", {"question": "负零要不要也变成 0？我建议变。"})
    res = await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([FIX, ask])))
    assert res["task"]["status"] == "WAITING_INPUT" and res["approval"] is None
    # 负责人和派活的人都收到，进度页也看得到卡在谁那里
    for u in ("alice", "bob"):
        assert store.list_notifications(u)[0]["title"].startswith("Agent 有问题要问")
    b = progress.build(store, "proj_ag")["others"]["blockers"][0]
    assert b["kind"] == "question" and b["waiting_on"] == ["alice", "bob"]

    assert orch.post_user_message(tid, author_id="bob", content="要，一起处理")["mode"] == "revise"
    seen: dict[str, bool] = {}

    def check(model_input: Any) -> tuple[str, dict[str, Any]]:
        text = str(model_input)
        seen["qa"] = "负零要不要也变成 0" in text and "团队的回答：要，一起处理" in text
        return SUBMIT

    out = await orch.revise_with_feedback(tid, feedback=["要，一起处理"], agent_config=_cfg(ScriptedToolModel([check])))
    assert seen == {"qa": True} and out["task"]["status"] == "WAITING_APPROVAL"
    assert "max(0.0, val)" in out["approval"]["patched_files"]["src/calc.py"]  # 提问前暂存的修改还在


async def test_going_in_circles_is_warned_then_stopped(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path, max_steps=60)
    tid = _task(orch)
    warned: list[int] = []

    def loop(i: int) -> Any:
        def step(model_input: Any) -> tuple[str, dict[str, Any]]:
            if "【平台提醒】" in str(model_input):
                warned.append(i)
            return READ if i % 2 else SEARCH
        return step

    res = await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([loop(i) for i in range(50)])))
    assert res["task"]["status"] == "WAITING_INPUT" and "反复查看同样的内容" in res["question"]
    assert warned and warned[0] == 2 + STUCK_WARN  # 前两次是第一次看，不算重复
    assert store.get_task(tid)["steps_used"] <= 2 + STUCK_STOP + 2  # 没有把 60 步烧光


async def test_repeating_after_an_edit_is_not_stuck(tmp_path: Path) -> None:
    """改一次、重看一次是正常节奏，不能误伤。"""
    _, orch, _ = _setup(tmp_path, max_steps=60)
    tid = _task(orch)
    steps: list[Any] = []
    for i in range(6):
        steps += [READ, SEARCH, ("write_file", {"path": "NOTE.md", "content": f"第 {i} 版\n"})]
    res = await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([*steps, FIX, SUBMIT])))
    assert res["task"]["status"] == "WAITING_APPROVAL"


async def test_failed_or_waiting_task_can_be_closed(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    tid = _task(orch)
    await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([("ask_team", {"question": "这个还做不做？"})])))
    with pytest.raises(PermissionError):
        orch.cancel_assigned_task(tid, user_id="alice", reason="不做了")  # 开发者不能关别人派的活
    closed = orch.cancel_assigned_task(tid, user_id="bob", reason="需求取消")
    assert closed["status"] == "CANCELLED" and "关闭" in store.list_notifications("alice")[0]["title"]

    other = _task(orch)
    store.transition_task(other, "FAILED", updates={"error_message": "坏了"})
    assert orch.cancel_assigned_task(other, user_id="bob", reason="不做了")["status"] == "CANCELLED"


async def test_planning_in_circles_fails_clearly(tmp_path: Path) -> None:
    _, orch, _ = _setup(tmp_path, max_steps=60)
    t = orch.submit_task(project_id="proj_ag", creator_id="bob", assignee_id="alice", title="修复截断", goal="负数应截断为 0", plan_first=True)
    orch.start_assigned_task(t["task_id"], user_id="alice")
    with pytest.raises(RuntimeError, match="没有进展"):
        await orch.execute_until_approval(t["task_id"], agent_config=_cfg(ScriptedToolModel([READ] * 30)))
