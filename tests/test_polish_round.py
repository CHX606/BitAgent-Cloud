"""打磨轮：平台核对（冲突标记拒收、补丁事实、同文件并行提示）与折叠过期工具输出降真实消耗。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from bit_agent.cloud import approval_policy
from bit_agent.cloud.context_fold import READ_STUB, TEST_STUB, fold_stale_outputs, stale_call_ids
from bit_agent.cloud.scripted_model import ScriptedToolModel
from test_agent_loop_and_budget import SUBMIT, _cfg, _setup


def _call(cid: str, name: str, **args: Any) -> dict[str, Any]:
    return {"type": "function_call", "call_id": cid, "name": name, "arguments": json.dumps(args)}


def _out(cid: str, text: str) -> dict[str, Any]:
    return {"type": "function_call_output", "call_id": cid, "output": text}


def _history(big: str) -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": "任务"},
        _call("c1", "read_file", path="src/a.py"), _out("c1", big),
        _call("c2", "replace_in_file", path="./src/a.py", old_text="x", new_text="y"), _out("c2", "ok"),
        _call("c3", "read_file", path="src/a.py"), _out("c3", "最新内容"),
        _call("c4", "run_tests"), _out("c4", big),
        _call("c5", "run_tests"), _out("c5", "exit_code=0"),
        _call("c6", "read_file", path="src/b.py", start_line=1, end_line=50), _out("c6", "b 前半"),
        _call("c7", "read_file", path="src/b.py", start_line=51, end_line=99), _out("c7", "b 后半"),
    ]


def test_stale_reads_and_test_runs_are_detected() -> None:
    # 读过又改过的 a.py、被后一次覆盖的测试输出过期；b.py 读的是不同段落，不算过期
    assert stale_call_ids(_history("x")) == {"c1", "c4"}


def test_folding_is_batched_and_stable() -> None:
    folded: set[str] = set()
    small = _history("短")
    # 过期内容太少、对话也不长：不折叠。过期内容早已进了缓存、只按一折计费，折掉它反而让后面整段缓存失效
    assert fold_stale_outputs(small, folded) == small and folded == set()

    big = _history("很长的旧内容\n" * 2000)
    out = fold_stale_outputs(big, folded)
    assert folded == {"c1", "c4"}
    by_id = {it["call_id"]: it["output"] for it in out if it.get("type") == "function_call_output"}
    assert by_id["c1"] == READ_STUB and by_id["c4"] == TEST_STUB
    assert by_id["c3"] == "最新内容" and by_id["c6"] == "b 前半"
    assert big[2]["output"] != READ_STUB  # 不改原列表

    # 之后又多出一点过期内容：已折叠的保持不变，新的攒够了再折
    more = big + [_call("c8", "read_file", path="src/b.py"), _out("c8", "b 全文")]
    out2 = fold_stale_outputs(more, folded)
    assert folded == {"c1", "c4"}
    assert [it.get("output") for it in out2[: len(out)]] == [it.get("output") for it in out]


async def test_submit_with_conflict_markers_is_refused_until_fixed(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")
    marked = "def clamp_non_negative(val: float) -> float:\n<<<<<<< HEAD\n    return val\n=======\n    return max(0.0, val)\n>>>>>>> main\n"
    seen: dict[str, Any] = {}

    def fix_markers(model_input: Any) -> tuple[str, dict[str, Any]]:
        seen["refused"] = "提交被平台拒收" in str(model_input) and "src/calc.py" in str(model_input)
        return ("write_file", {"path": "src/calc.py", "content": "def clamp_non_negative(val: float) -> float:\n    return max(0.0, val)\n"})

    main = ScriptedToolModel([("write_file", {"path": "src/calc.py", "content": marked}), SUBMIT, fix_markers, SUBMIT])
    res = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(main))
    assert seen == {"refused": True}
    assert res["task"]["status"] == "WAITING_APPROVAL"
    assert "<<<<<<<" not in res["approval"]["patched_files"]["src/calc.py"]
    assert res["agent_metrics"]["submit_rejections"] == 1


def test_platform_facts_come_from_the_patch_not_the_summary() -> None:
    approval = {
        "task_id": "t1",
        "patched_files": {"app/x.py": "", "tests/test_x.py": "", "tests/test_old.py": ""},
        "original_files": {"app/x.py": "a", "tests/test_x.py": None, "tests/test_old.py": "old"},
        "file_diffs": [
            {"path": "app/x.py", "is_new": False, "added_lines": 3, "removed_lines": 1,
             "unified_diff": "+<<<<<<< HEAD\n+a\n+=======\n+b\n+>>>>>>> main\n"},
            {"path": "tests/test_x.py", "is_new": True, "added_lines": 10, "removed_lines": 0, "unified_diff": "+def test(): pass\n"},
            {"path": "tests/test_old.py", "is_new": False, "added_lines": 1, "removed_lines": 1, "unified_diff": "-a\n+b\n"},
        ],
    }
    others = {
        "t2": {"title": "API 模块", "status": "WAITING_APPROVAL", "files": ["app/x.py", "app/api.py"]},
        "t3": {"title": "无关", "status": "RUNNING", "files": ["docs/a.md"]},
    }
    f = approval_policy.facts(approval, open_task_files=others)
    assert (f["files"], f["added_lines"], f["removed_lines"]) == (3, 14, 2)
    assert f["new_tests"] == ["tests/test_x.py"] and f["modified_tests"] == ["tests/test_old.py"]
    assert f["conflict_markers"] == ["app/x.py"]
    assert f["overlaps"] == [{"task_id": "t2", "title": "API 模块", "status": "WAITING_APPROVAL", "files": ["app/x.py"]}]


def test_no_folding_when_stale_share_is_small() -> None:
    # 对话很长但过期内容只占一小部分：折了省不了多少，却会让后面整段缓存失效，不折
    hist = _history("旧内容\n" * 2000)
    hist.insert(1, {"role": "user", "content": "最新需求说明\n" * 20000})
    folded: set[str] = set()
    assert fold_stale_outputs(hist, folded) == hist and folded == set()


async def test_files_restored_to_original_leave_the_patch(tmp_path: Path) -> None:
    """返工把测试恢复原样后，补丁里不再有这个文件，也不再要求“改了已有测试”的额外审批。"""
    store, orch, _ = _setup(tmp_path)
    store.update_project_settings("proj_ag", allow_test_edits=1)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")
    fix = ("replace_in_file", {"path": "src/calc.py", "old_text": "    return val\n", "new_text": "    return max(0.0, val)\n"})
    loosen = ("replace_in_file", {"path": "tests/test_calc.py", "old_text": "== 5.0", "new_text": ">= 5.0"})
    undo = ("replace_in_file", {"path": "tests/test_calc.py", "old_text": ">= 5.0", "new_text": "== 5.0"})
    v1 = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(ScriptedToolModel([fix, loosen, SUBMIT])))
    assert approval_policy.modified_existing_tests(v1["approval"]) == ["tests/test_calc.py"]

    v2 = await orch.execute_until_approval(
        task["task_id"], agent_config=_cfg(ScriptedToolModel([undo, SUBMIT])), revision_feedback=["测试恢复原样"]
    )
    appr = v2["approval"]
    assert set(appr["patched_files"]) == set(appr["original_files"]) == {"src/calc.py"}
    assert [d["path"] for d in appr["file_diffs"]] == ["src/calc.py"]
    f = approval_policy.facts(appr)
    assert f["files"] == 1 and f["modified_tests"] == []


def test_unchanged_test_in_an_older_patch_is_not_reported() -> None:
    same = "def test(): pass\n"
    approval = {"original_files": {"tests/test_a.py": same}, "patched_files": {"tests/test_a.py": same}}
    assert approval_policy.modified_existing_tests(approval) == []


async def test_diff_of_a_file_without_trailing_newline_keeps_lines_apart(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="加说明", goal="补充说明文件")
    (Path(task["worktree_path"]) / "NOTE.md").write_text("-- 旧的一行", encoding="utf-8", newline="")
    edit = ("write_file", {"path": "NOTE.md", "content": "++ 新的一行\n第二行\n"})
    res = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(ScriptedToolModel([edit, SUBMIT])))
    d = res["approval"]["file_diffs"][0]
    assert d["unified_diff"].splitlines()[3:] == ["--- 旧的一行", "\\ No newline at end of file", "+++ 新的一行", "+第二行"]
    assert (d["added_lines"], d["removed_lines"]) == (2, 1)
