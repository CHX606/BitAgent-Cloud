"""提交前的自动测试：没过的改动不进入评审，不浪费审批人的时间。

真模型走查时发现：Agent 自己跑了全部测试、看到有失败，还是提交了，总结里也没说；审批人批准之后才被验收拦下。
所以提交那一刻由平台来跑，不看 Agent 怎么说：
- 全过：照常提交，审批面板写明“提交前全部测试通过”；
- 弄坏了原来能过的测试：打回给 Agent 修（最多两次），附上失败的用例和输出；
- 打回两次仍然提交：放行，但把没过的测试明明白白列给审批人；
- 跑不起来（没有沙箱、超时）：不拦，告诉审批人没跑成。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import os
from pathlib import Path
import tempfile
from typing import Any

from bit_agent.cloud import test_commands

log = logging.getLogger(__name__)
MAX_REJECTIONS = 2


def staged_mark(files: dict[str, str | None]) -> int:
    return hash(tuple(sorted((k, hash(v)) for k, v in files.items())))


async def run(
    *,
    sandbox_pool: Any,
    command: list[str],
    overlay: Callable[[Path], Path],
    baseline: Callable[[Path], Path],
) -> dict[str, Any]:
    """返回 {status: passed / failed / unavailable, failed_tests, output, message}。"""
    from bit_agent.cloud.revert import judge

    timeout = float(os.getenv("BITAGENT_VERIFY_TIMEOUT_SECONDS", "600"))
    cmd = test_commands.verify_command(command)
    try:
        with tempfile.TemporaryDirectory(prefix="ba_pre_", ignore_cleanup_errors=True) as tmp:

            async def execute(name: str, build: Callable[[Path], Path]) -> dict[str, Any]:
                d = await asyncio.to_thread(build, Path(tmp) / name)
                return (await sandbox_pool.execute_in_warm_pool(d, cmd, timeout_s=timeout)).to_dict()

            after = await execute("after", overlay)
            # 全过就不用跑改动前的；没全过才要分清哪些是本来就失败的
            before = {"exit_code": 0} if after.get("exit_code") == 0 else await execute("before", baseline)
    except Exception as exc:  # noqa: BLE001 - Docker 没开、镜像缺失都算“没跑成”
        log.warning("提交前的测试没跑成", exc_info=True)
        return {"status": "unavailable", "message": str(exc)[-200:] or type(exc).__name__}
    blocked = judge(cmd, before, after)
    if blocked is None:
        return {"status": "passed"}
    d = blocked.detail
    if d["code"] == "tests_unavailable":
        return {"status": "unavailable", "message": str(d["message"]).split("：", 1)[-1][:200]}
    return {"status": "failed", "failed_tests": d.get("failed_tests") or [], "output": str(d.get("output") or "")[-3000:]}


def rejection(check: dict[str, Any], *, allow_test_edits: bool, last_chance: bool) -> str:
    failed = check.get("failed_tests") or []
    names = "\n".join(f"- {x}" for x in failed[:20]) + (f"\n（共 {len(failed)} 个）" if len(failed) > 20 else "")
    edits = (
        "需求本来就要改变这些行为（比如测试里写死了旧的版本号、旧的清单）：本项目允许更新已有测试，把它们改成新的预期"
        if allow_test_edits
        else "需求本来就要改变这些行为：本项目不允许改已有测试，用 ask_team 说明要改哪几个、为什么"
    )
    return (
        "提交被平台拒收：平台刚跑了全部测试，这次改动弄坏了原来能过的测试"
        + (f"：\n{names}\n" if failed else "。\n")
        + f"\n输出末尾：\n{check.get('output') or '（没有输出）'}\n\n怎么处理：\n- 是改动的问题：修好再提交；\n- {edits}；\n"
        + (
            "- 确认修不了：再提交一次会放行，但平台会把没过的测试原样列给审批人，总结里要说明原因。"
            if last_chance else "- 不要不改就再次提交。"
        )
    )
