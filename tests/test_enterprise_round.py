"""团队模拟后的一轮体验与可靠性改进：缓存打折计费、按本地日期重置预算、验收报错输出与重跑验收、
仓库损坏自检修复、合并进度提醒全员、提交信息按任务内容选类型。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
import subprocess
from typing import Any

import pytest

from bit_agent.cloud import notifications
from bit_agent.cloud.baseline_diff import diagnose_incremental_baseline, failure_excerpt
from bit_agent.cloud.db import _budget_day
from bit_agent.cloud.orchestrator import commit_message
from bit_agent.cloud.scripted_model import ScriptedToolModel
from bit_agent.cloud.worktree import GitWorktreeManager
from test_agent_loop_and_budget import FIX, SUBMIT, _cfg, _setup


async def test_cached_input_is_billed_at_discount(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="缓存计费", goal="x")
    main = ScriptedToolModel([FIX, SUBMIT], cached_tokens_per_call=800)  # 每次 800 入 + 120 出，其中 800 命中缓存
    res = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(main))
    # 默认缓存按一折计：920 - 800 * 0.9 = 200
    assert res["task"]["tokens_used"] == 2 * 200
    assert store.get_project("proj_ag")["tokens_used_today"] == 2 * 200


def test_budget_day_follows_configured_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BITAGENT_BUDGET_UTC_OFFSET_HOURS", "14")
    assert _budget_day() == (datetime.now(UTC) + timedelta(hours=14)).date().isoformat()
    monkeypatch.delenv("BITAGENT_BUDGET_UTC_OFFSET_HOURS")
    assert _budget_day() == datetime.now().astimezone().date().isoformat()


def test_failed_verification_keeps_the_error_output() -> None:
    out = (
        "tests/test_a.py::test_ok PASSED\n"
        "tests/test_a.py::test_bad FAILED\n"
        "=================================== FAILURES ===================================\n"
        "___ test_bad ___\n    assert add(1, 1) == 3\nE   assert 2 == 3\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_a.py::test_bad - assert 2 == 3\n"
    )
    assert failure_excerpt(out).startswith("=") and "assert 2 == 3" in failure_excerpt(out)
    rep = diagnose_incremental_baseline(
        command=["pytest"],
        baseline_run={"stdout": "tests/test_a.py::test_ok PASSED\ntests/test_a.py::test_bad PASSED\n", "exit_code": 0},
        patched_run={"stdout": out, "exit_code": 1},
    )
    assert rep.verdict == "FAILED_NEW_REGRESSION"
    assert "E   assert 2 == 3" in rep.failure_output
    long = failure_excerpt("x" * 20_000)
    assert len(long) < 7_000 and "中间省略" in long


async def test_reverify_only_after_verification_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")
    tid = task["task_id"]
    res = await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([FIX, SUBMIT])))
    with pytest.raises(ValueError, match="只有验收失败"):
        await orch.reverify(tid, user_id="alice", background=False)

    async def docker_down(*_a: Any) -> dict[str, Any]:
        raise RuntimeError("Docker 没有运行")

    monkeypatch.setattr(orch, "_verify_after_approval", docker_down)
    appr = res["approval"]
    with pytest.raises(RuntimeError):
        await orch.decide_approval_and_resume(
            appr["approval_id"], reviewer_id="bob", expected_version=int(appr["version"]), decision="APPROVED"
        )
    failed = store.get_task(tid)
    assert failed["status"] == "FAILED" and failed["error_message"].startswith("验收出错：")

    seen: dict[str, Any] = {}

    async def docker_back(task_row: dict[str, Any], task_id: str, _pid: str, approval_id: str, approval: dict[str, Any], _cmd: Any) -> dict[str, Any]:
        seen.update(status=task_row["status"], approval=approval_id, files=sorted(approval["patched_files"]))
        return {"task": store.get_task(task_id)}

    monkeypatch.setattr(orch, "_verify_after_approval", docker_back)
    with pytest.raises(Exception, match="只有任务的发起人、负责人和维护者"):
        store.upsert_user("dave", "dave", "Dave Viewer")
        store.set_project_member("proj_ag", "dave", "developer")
        await orch.reverify(tid, user_id="dave", background=False)
    await orch.reverify(tid, user_id="alice", background=False)
    assert seen == {"status": "RESUMING", "approval": appr["approval_id"], "files": ["src/calc.py"]}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


def test_corrupted_git_metadata_is_repaired(tmp_path: Path) -> None:
    wt = GitWorktreeManager(workspace_root=tmp_path / "ws")
    repo, head = wt.init_or_register_project_repo("rp", seed_files={"a.py": "x = 1\n"})
    lease = wt.create_task_worktree("rp", "task_rp")
    wt_dir = Path(lease.worktree_path)
    git_dir = repo / ".git"
    assert wt.check_and_repair("rp") == {}

    # 模拟服务被强杀：HEAD、main 分支、ORIG_HEAD、任务工作区的 HEAD 都被写成全 0
    (git_dir / "HEAD").write_bytes(b"\x00" * 23)
    (git_dir / "ORIG_HEAD").write_bytes(b"\x00" * 41)
    main_ref = git_dir / "refs" / "heads" / "main"
    if main_ref.exists():
        main_ref.write_bytes(b"\x00" * 41)
    (git_dir / "worktrees" / "task_rp" / "HEAD").write_bytes(b"")

    res = wt.check_and_repair("rp")
    assert any("HEAD 损坏" in n for n in res["主仓库"])
    assert any("ORIG_HEAD" in n for n in res["主仓库"])
    assert any("HEAD 损坏，已指回 refs/heads/agent/task_rp" in n for n in res["任务 task_rp"])
    assert not any(n.startswith("！") for notes in res.values() for n in notes)
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(wt_dir, "rev-parse", "--abbrev-ref", "HEAD") == "agent/task_rp"
    assert wt.check_and_repair("rp") == {}


def test_commit_message_type_follows_task() -> None:
    feat = commit_message(
        {"task_id": "t1", "title": "实现工单批量导入", "goal": "按 PRD 第 11 节"},
        {"summary": "新增 importer 模块", "patched_files": {"app/importer.py": "x"}, "file_diffs": [{"path": "app/importer.py", "is_new": True}]},
    )
    assert feat.startswith("feat: 实现工单批量导入\n\n新增 importer 模块") and "BitAgent-Task: t1" in feat
    fix = commit_message({"task_id": "t2", "title": "QA-002 自动分派把组长算进候选人", "goal": ""}, {"summary": "", "patched_files": {"a.py": "x"}})
    assert fix.startswith("fix: QA-002")
    # 目标描述里带“错误码”这类通用要求，不能因此把新功能判成 fix
    common = commit_message({"task_id": "t4", "title": "工单查询与游标分页", "goal": "错误码必须和 PRD 一致"},
                            {"summary": "", "patched_files": {"app/search.py": "x"}, "file_diffs": [{"path": "app/search.py", "is_new": True}]})
    assert common.startswith("feat: ")
    test = commit_message({"task_id": "t3", "title": "补充边界用例", "goal": ""}, {"summary": "", "patched_files": {"tests/test_a.py": "x"}})
    assert test.startswith("test: ")


def test_merge_notifies_every_other_member_including_viewers(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    store.upsert_user("pm", "pm", "PM Qian")
    store.set_project_member("proj_ag", "pm", "viewer")
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="通知", goal="x")
    notifications.merged(store, task, merger_id="bob", target_branch="main")
    for uid in ("pm", "alice", "erin"):
        kinds = [n["kind"] for n in store.list_notifications(uid)]
        assert "merged" in kinds, uid
    assert "merged" not in [n["kind"] for n in store.list_notifications("bob")]
