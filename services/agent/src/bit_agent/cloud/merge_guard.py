"""合并前的把关：别让两个各自测过的任务，合在一起把主干弄坏。

任务验收时跑的是“它自己的分支”。验收之后主干可能已经多了别人的改动：没有文本冲突不代表合起来还能用
（一个改了函数名，另一个还在用旧名字）。所以主干变过时，先在临时工作区把两边合起来跑一遍测试，再真的合并：
- 主干没变（快进）：分支已经验收过，直接合；
- 合起来会弄坏原来能过的测试：不合，记下失败的用例，负责人发句话就能让 Agent 同步主干并修好；
- 测试跑不起来（Docker 没开）：说明原因，由合并的人决定要不要强行合；
- 跑测试期间主干又被别人推进：重来，最多几次，不会用旧结论去合新主干。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
import tempfile
from typing import Any

from bit_agent.cloud import notifications, test_commands
from bit_agent.cloud.revert import judge
from bit_agent.cloud.worktree import TargetMovedError

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 3


async def _try_tests(orch: Any, project_id: str, head: str, merged: str) -> dict[str, Any] | None:
    """合起来能用返回 None；否则返回 {code, message, failed_tests, output}。"""
    timeout = float(os.getenv("BITAGENT_VERIFY_TIMEOUT_SECONDS", "600"))
    try:
        command = test_commands.verify_command(await asyncio.to_thread(orch._project_test_command, project_id))
        with tempfile.TemporaryDirectory(prefix="ba_merge_", ignore_cleanup_errors=True) as tmp:

            async def run(name: str, sha: str) -> dict[str, Any]:
                d = await asyncio.to_thread(orch.worktrees.export_commit_snapshot, project_id, sha, Path(tmp) / name)
                return (await orch.sandbox_for(project_id).execute_in_warm_pool(d, command, timeout_s=timeout)).to_dict()

            after = await run("merged", merged)
            # 合起来全过就不用再跑主干；没全过才要知道哪些是主干上本来就失败的
            before = {"exit_code": 0} if after.get("exit_code") == 0 else await run("main", head)
    except Exception as exc:  # noqa: BLE001 - Docker 没开、镜像缺失、导出失败，都算“没跑成”，由人决定
        log.warning("合并前的测试没跑成", exc_info=True)
        return {"code": "tests_unavailable", "message": f"没能跑测试确认合并后是否正常：{str(exc)[-200:] or type(exc).__name__}"}
    blocked = judge(command, before, after)
    if blocked is None:
        return None
    d = blocked.detail
    if d["code"] == "tests_unavailable":
        return {"code": d["code"], "message": "没能跑测试确认合并后是否正常：" + str(d["message"]).split("：", 1)[-1]}
    n = len(d.get("failed_tests") or [])
    return {
        "code": "breaks_main",
        "message": f"和最新主干合在一起会弄坏 {n} 个原来能过的测试" if n else "和最新主干合在一起后项目测试会失败",
        "failed_tests": d.get("failed_tests") or [],
        "output": d.get("output") or "",
    }


def _record_breaks(
    orch: Any, task: dict[str, Any], branch: str, found: dict[str, Any], merger_id: str, observed: str | None = None
) -> dict[str, Any]:
    store, task_id = orch.store, task["task_id"]
    report = {
        "merged": False, "has_conflicts": False, "target_branch": branch, "message": found["message"],
        "breaks_main": {"failed_tests": found["failed_tests"], "output": found["output"], "at": datetime.now(UTC).isoformat()},
    }
    with store.session() as db:
        # 跑测试期间别人可能已经强行合并了：只有合并记录还是开始时的样子才写，不能把“已合并”盖掉
        cur = db.execute(
            "UPDATE agent_tasks SET merge_result_json = ?, updated_at = ? WHERE task_id = ? AND status = 'SUCCEEDED' "
            "AND merge_result_json = ?",
            (json.dumps(report, ensure_ascii=False), report["breaks_main"]["at"], task_id,
             store.raw_merge_result(task_id) if observed is None else observed),
        )
        if (cur.rowcount or 0) != 1:
            raise ValueError("检查期间任务状态变了（可能别人已经合并），请刷新后再看")
    store.append_task_event(
        task_id, event_type="MERGE_BREAKS_MAIN", actor_id=merger_id,
        payload={"message": found["message"], "failed_tests": found["failed_tests"], "failure_output": found["output"]},
    )
    notifications._to_people(
        store, task, kind="verify_failed", title=f"没能合并，合起来会弄坏测试：{task.get('title')}",
        body="主干上有别人的新改动。在任务里发一句“同步主干”，Agent 会合进来并修好。", actor_id=merger_id,
    )
    return report


async def merge_checked(
    orch: Any, task_id: str, *, merger_id: str, target_branch: str | None = None, force: bool = False
) -> dict[str, Any]:
    for _ in range(MAX_ATTEMPTS):
        task, branch = await asyncio.to_thread(orch.check_mergeable, task_id, merger_id=merger_id, target_branch=target_branch)
        observed = await asyncio.to_thread(orch.store.raw_merge_result, task_id)
        trial = await asyncio.to_thread(
            orch.worktrees.trial_merge, task["project_id"], task_id=task_id, target_branch=branch, merger_id=merger_id
        )
        if trial.commit and not force:
            found = await _try_tests(orch, task["project_id"], trial.head, trial.commit)
            if found and found["code"] == "tests_unavailable":
                return {"task": task, "merge_report": {"merged": False, "has_conflicts": False, "needs_force": True,
                                                       "message": found["message"]}}
            if found:
                report = await asyncio.to_thread(_record_breaks, orch, task, branch, found, merger_id, observed)
                return {"task": await asyncio.to_thread(orch.store.get_task, task_id), "merge_report": report}
        try:
            return await asyncio.to_thread(
                orch.merge_verified_task, task_id, merger_id=merger_id, target_branch=target_branch, expected_head=trial.head
            )
        except TargetMovedError:
            continue
    raise ValueError("主干一直有新的合并，请稍后再试")
