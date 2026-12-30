"""返工不覆盖别人的改动、熔断不丢进度（团队模拟发现的两个严重问题）。

- 补丁存的是整文件：同步主干后返工若把上一版整文件放回暂存区，会抹掉主干合进来的别人的代码；
- 暂存区只在内存里：Token 预算熔断时 Agent 做了一半的改动全部丢失。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bit_agent.cloud.db import BudgetCircuitOpenError
from bit_agent.cloud.mcp_gateway import RiskGateController, TaskStatefulMCPSession
from bit_agent.cloud.orchestrator import CloudAgentOrchestrator
from bit_agent.cloud.scripted_model import ScriptedToolModel
from bit_agent.cloud.worktree import merge_three_way
from test_agent_loop_and_budget import FIX, SUBMIT, _cfg, _setup

BASE = "def a():\n    return 1\n\n\ndef b():\n    return 2\n"
MINE = BASE.replace("return 1", "return 10")  # 上一版：改了 a
THEIRS = BASE + "\n\ndef c():\n    return 3\n"  # 别人（主干）加了 c


class _Store:
    def record_security_audit(self, _row: dict[str, Any]) -> None:
        pass


class _Gate(RiskGateController):
    def __init__(self) -> None:
        self.store = _Store()  # type: ignore[assignment]

    def evaluate_and_audit(self, **_kw: Any) -> None:  # type: ignore[override]
        return None


def _session(root: Path) -> TaskStatefulMCPSession:
    return TaskStatefulMCPSession(
        task_id="t1", project_id="p", actor_id="u", worktree_path=root, risk_gate=_Gate()
    )


def test_three_way_merge_keeps_both_sides() -> None:
    merged, clean = merge_three_way(BASE, THEIRS, MINE)
    assert clean and "return 10" in merged and "def c()" in merged
    # 两边做了同样的改动不算冲突
    merged, clean = merge_three_way(BASE, MINE, MINE)
    assert clean and merged == MINE
    _, clean = merge_three_way(BASE, BASE.replace("return 1", "return 99"), MINE)
    assert not clean


def test_restage_overlays_previous_change_on_new_disk_content(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(THEIRS, encoding="utf-8", newline="")
    (tmp_path / "same.py").write_text(MINE, encoding="utf-8", newline="")
    (tmp_path / "untouched.py").write_text(BASE, encoding="utf-8", newline="")
    (tmp_path / "clash.py").write_text(BASE.replace("return 1", "return 99"), encoding="utf-8", newline="")
    s = _session(tmp_path)
    report = s.restage_previous(
        {"m.py": MINE, "same.py": MINE, "untouched.py": MINE, "clash.py": MINE, "new.py": "x = 1\n"},
        {"m.py": BASE, "same.py": BASE, "untouched.py": BASE, "clash.py": BASE, "new.py": None},
    )
    assert report == {
        "restored": ["new.py", "untouched.py"],
        "merged": ["m.py"],
        "on_disk": ["same.py"],
        "conflicts": ["clash.py"],
    }
    # 别人加的 c 留着，自己的改动叠在上面；冲突文件不放回暂存区，以磁盘为准
    assert "def c()" in s.staged_files["m.py"] and "return 10" in s.staged_files["m.py"]
    assert "clash.py" not in s.staged_files and "same.py" not in s.staged_files


def test_patch_landing_does_not_wipe_changes_made_after_proposal(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(THEIRS, encoding="utf-8", newline="")
    approval = {"original_files": {"m.py": BASE}, "patched_files": {"m.py": MINE}}
    [(fp, text)] = CloudAgentOrchestrator._plan_patch_writes(tmp_path, approval)
    assert fp.name == "m.py" and "def c()" in text and "return 10" in text

    (tmp_path / "m.py").write_text(BASE.replace("return 1", "return 99"), encoding="utf-8", newline="")
    with pytest.raises(RuntimeError, match="冲突"):
        CloudAgentOrchestrator._plan_patch_writes(tmp_path, approval)


async def test_budget_trip_keeps_draft_and_revise_resumes_it(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="熔断续做", goal="负数应截断为 0", token_budget=5_000)
    tid = task["task_id"]
    # 第 1 次调用改好了代码（进暂存区），第 2 次调用超预算熔断
    main = ScriptedToolModel([FIX, ("read_file", {"path": "src/calc.py"}), SUBMIT], tokens_per_call=(2_500, 500))
    with pytest.raises(BudgetCircuitOpenError):
        await orch.execute_until_approval(tid, agent_config=_cfg(main, reserved_output_tokens=50))

    failed = store.get_task(tid)
    assert failed["status"] == "FAILED"
    assert "已保存 1 个文件的未提交改动" in failed["error_message"]
    draft = failed["context_snapshot"]["draft"]
    assert "max(0.0, val)" in draft["files"]["src/calc.py"] and draft["reason"] == "预算熔断"

    # 中断期间别人往同一个文件里加了函数（比如同步了主干）：续做时不能被抹掉
    calc = Path(failed["worktree_path"]) / "src" / "calc.py"
    # （加在文件开头，和 Agent 改的那行不相邻；相邻的改动 git 判冲突，那种情况由 Agent 基于最新内容重做）
    calc.write_text("def other():\n    return 1\n\n\n" + calc.read_text(encoding="utf-8"), encoding="utf-8", newline="")

    assert orch.post_user_message(tid, author_id="alice", content="接着做")["mode"] == "revise"
    seen: dict[str, Any] = {}

    def r1(model_input: Any) -> tuple[str, dict[str, Any]]:
        seen["told"] = "没有提交就中断了" in str(model_input)
        return ("read_file", {"path": "src/calc.py"})

    def r2(model_input: Any) -> tuple[str, dict[str, Any]]:
        text = str(model_input)
        seen["resumed"] = "max(0.0, val)" in text and "def other()" in text
        return SUBMIT

    res = await orch.revise_with_feedback(tid, feedback=["接着做"], agent_config=_cfg(ScriptedToolModel([r1, r2])))
    assert seen == {"told": True, "resumed": True}
    assert res["task"]["status"] == "WAITING_APPROVAL"
    patched = res["approval"]["patched_files"]["src/calc.py"]
    assert "max(0.0, val)" in patched and "def other()" in patched
    # 提交补丁后草稿清掉，下次返工以补丁为准
    assert "draft" not in (store.get_task(tid)["context_snapshot"] or {})
