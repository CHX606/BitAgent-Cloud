"""团队成员与 Agent 互动：运行中插话、待审批时按意见返工、工具调用细节进入事件流。

模型用 ScriptedToolModel 固定输出，数据库用 SQLite，git worktree 与 MCP 网关都是真实实现。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bit_agent.cloud.scripted_model import ScriptedToolModel
from test_agent_loop_and_budget import FIX, SUBMIT, _cfg, _setup

STEER = "只改 src/calc.py，不要新增测试文件"


async def test_message_during_run_reaches_next_model_call(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")
    tid = task["task_id"]
    seen: dict[str, Any] = {}

    def step1(_input: Any) -> tuple[str, dict[str, Any]]:
        # Agent 运行期间 bob 发来一条指令
        seen["post"] = orch.post_user_message(tid, author_id="bob", content=STEER)
        return ("list_files", {"directory": ".", "recursive": True})

    def step2(model_input: Any) -> tuple[str, dict[str, Any]]:
        seen["steer_visible"] = STEER in str(model_input)
        return FIX

    def step3(model_input: Any) -> tuple[str, dict[str, Any]]:
        # 后续每一轮都还保留这条指令，而且只出现一次
        seen["steer_count_later"] = str(model_input).count(STEER)
        return SUBMIT

    res = await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([step1, step2, step3])))

    assert seen["post"]["mode"] == "steer"
    assert seen["steer_visible"] is True
    assert seen["steer_count_later"] == 1
    assert res["task"]["status"] == "WAITING_APPROVAL"


async def test_feedback_on_pending_patch_supersedes_it_and_reruns(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path, max_steps=6)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")
    tid = task["task_id"]
    first = await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([FIX, SUBMIT])))
    old_id = first["approval"]["approval_id"]

    post = orch.post_user_message(tid, author_id="bob", content="给函数加一行说明，写清负数会被截断")
    assert post["mode"] == "revise"
    old = store.get_patch_approval(old_id)
    assert old is not None and old["status"] == "SUPERSEDED"

    seen: dict[str, Any] = {}

    def r1(model_input: Any) -> tuple[str, dict[str, Any]]:
        text = str(model_input)
        seen["has_feedback"] = "写清负数会被截断" in text and "上一版补丁" in text
        return ("read_file", {"path": "src/calc.py"})

    def r2(model_input: Any) -> tuple[str, dict[str, Any]]:
        # 上一版改动已预载进暂存区，读到的是改过的内容
        seen["sees_previous_fix"] = "max(0.0, val)" in str(model_input)
        return (
            "replace_in_file",
            {
                "path": "src/calc.py",
                "old_text": "    return max(0.0, val)\n",
                "new_text": '    """负数截断为 0。"""\n    return max(0.0, val)\n',
            },
        )

    res = await orch.revise_with_feedback(
        tid, feedback=["给函数加一行说明，写清负数会被截断"], agent_config=_cfg(ScriptedToolModel([r1, r2, SUBMIT]))
    )

    assert seen == {"has_feedback": True, "sees_previous_fix": True}
    assert res["task"]["status"] == "WAITING_APPROVAL"
    patched = res["approval"]["patched_files"]["src/calc.py"]
    assert "max(0.0, val)" in patched and "负数截断为 0" in patched
    approvals = store.list_patch_approvals(task_id=tid)
    assert sorted(a["status"] for a in approvals) == ["PENDING", "SUPERSEDED"]
    # 第一轮已用 3 步，max_steps=6；返工时补足步数，否则第二轮跑不完
    assert res["task"]["max_steps"] >= res["task"]["steps_used"]
    assert res["task"]["token_budget"] > res["task"]["tokens_used"]


async def test_tool_events_carry_arguments_and_results(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")
    await orch.execute_until_approval(
        task["task_id"],
        agent_config=_cfg(ScriptedToolModel([("read_file", {"path": "src/calc.py"}), FIX, SUBMIT])),
    )
    events = store.list_task_events(task["task_id"])
    calls = [e for e in events if e["event_type"] == "TOOL_CALL"]
    results = [e for e in events if e["event_type"] == "TOOL_RESULT"]
    assert calls[0]["payload"]["args"] == {"path": "src/calc.py"}
    assert calls[0]["payload"]["call_id"]
    assert results[0]["payload"]["call_id"] == calls[0]["payload"]["call_id"]
    assert "clamp_non_negative" in results[0]["payload"]["preview"]
    assert results[0]["payload"]["status"] == "ok"


async def test_message_rejected_after_task_closed(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")
    res = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(ScriptedToolModel([FIX, SUBMIT])))
    await orch.decide_approval_and_resume(
        res["approval"]["approval_id"], reviewer_id="bob", expected_version=1, decision="REJECTED", comment="不要了"
    )
    with pytest.raises(ValueError, match="任务已结束"):
        orch.post_user_message(task["task_id"], author_id="bob", content="再改改")
