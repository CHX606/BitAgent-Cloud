"""提交前平台自己跑一遍全部测试：弄坏的打回给 Agent，实在修不了的写给审批人看。"""

from __future__ import annotations

import asyncio
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from bit_agent.cloud import approval_policy
from bit_agent.cloud.sandbox_pool import SandboxRunResult
from bit_agent.cloud.scripted_model import ScriptedToolModel
from test_agent_loop_and_budget import FIX, SUBMIT, _cfg, _setup

BREAK = ("replace_in_file", {"path": "src/calc.py", "old_text": "    return val\n", "new_text": "    return -1.0\n"})
REPAIR = ("replace_in_file", {"path": "src/calc.py", "old_text": "    return -1.0\n", "new_text": "    return max(0.0, val)\n"})


class LocalPool:
    """不起容器，直接在本机跑同一条命令；测的是流程，不是沙箱。"""

    def __init__(self, error: str = "") -> None:
        self.runs, self.error = 0, error

    async def execute_in_warm_pool(self, workspace: Any, command: list[str], *, timeout_s: float = 25.0) -> SandboxRunResult:
        if self.error:
            raise RuntimeError(self.error)
        self.runs += 1
        r = await asyncio.to_thread(
            subprocess.run, [sys.executable, *command[1:]], cwd=str(workspace), capture_output=True, text=True, timeout=60
        )
        return SandboxRunResult(mode="warm_pool", container_name="local", exit_code=r.returncode, stdout=r.stdout, stderr=r.stderr,
                                timed_out=False, oom_killed=False, duration_ms=1.0)


async def _run(tmp_path: Path, steps: list[Any], pool: LocalPool) -> tuple[dict[str, Any], dict[str, Any]]:
    store, orch, _ = _setup(tmp_path)
    orch.sandbox_pool = pool
    t = orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")
    res = await orch.execute_until_approval(t["task_id"], agent_config=_cfg(ScriptedToolModel(steps), check_before_submit=True))
    assert res["task"]["status"] == "WAITING_APPROVAL", res["task"]["error_message"]
    saved = store.list_patch_approvals(task_id=t["task_id"])[0]
    return approval_policy.facts(saved)["test_check"], res


async def test_passing_change_goes_straight_to_review(tmp_path: Path) -> None:
    pool = LocalPool()
    check, res = await _run(tmp_path, [FIX, SUBMIT], pool)
    assert check == {"status": "passed"} and res["agent_metrics"]["submit_rejections"] == 0
    assert pool.runs == 1  # 全过就不用再跑改动前的


async def test_breaking_change_is_sent_back_until_fixed(tmp_path: Path) -> None:
    seen: list[str] = []

    def repair(model_input: Any) -> Any:
        seen.append(str(model_input))
        return REPAIR

    check, res = await _run(tmp_path, [BREAK, SUBMIT, repair, SUBMIT], LocalPool())
    assert "提交被平台拒收" in seen[0] and "tests/test_calc.py::" in seen[0] and "不允许改已有测试" in seen[0]
    assert check == {"status": "passed"} and res["agent_metrics"]["submit_rejections"] == 1


async def test_stubborn_submit_passes_but_reviewers_see_it(tmp_path: Path) -> None:
    pool = LocalPool()
    check, res = await _run(tmp_path, [BREAK, SUBMIT, SUBMIT, SUBMIT], pool)
    assert check["status"] == "failed" and any("test_calc.py" in x for x in check["failed_tests"]) and check["output"]
    assert res["agent_metrics"]["submit_rejections"] == 2
    assert pool.runs == 2  # 内容没变，不重复跑


async def test_broken_sandbox_does_not_block_the_work(tmp_path: Path) -> None:
    check, _ = await _run(tmp_path, [FIX, SUBMIT], LocalPool(error="Docker 没有启动"))
    assert check["status"] == "unavailable" and "Docker 没有启动" in check["message"]


@pytest.mark.parametrize("allow,word", [(True, "允许更新已有测试"), (False, "ask_team")])
def test_advice_follows_the_project_setting(allow: bool, word: str) -> None:
    from bit_agent.cloud.precheck import rejection

    text = rejection({"failed_tests": [f"t::{i}" for i in range(25)], "output": "boom"}, allow_test_edits=allow, last_chance=False)
    assert word in text and "共 25 个" in text and "boom" in text
