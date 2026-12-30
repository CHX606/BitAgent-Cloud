"""合并后撤回：快进 / 三方合并都撤得干净、冲突和测试失败时主干不动、并发只成功一次、留痕与提醒。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from bit_agent.cloud import bugs, revert, task_links
from bit_agent.cloud.revert import RevertBlocked, judge, revert_merged_task
from bit_agent.cloud.sandbox_pool import SandboxRunResult
from bit_agent.cloud.worktree import _run_git
from test_agent_loop_and_budget import _docker_ok, _setup
from tests.test_rbac_worktree_and_relay import _bootstrap, _offline_task

CALC = "def clamp_non_negative(val: float) -> float:\n    return val\n"
FIXED = "def clamp_non_negative(val: float) -> float:\n    return max(0.0, val)\n"
PYTEST = ["python", "-m", "pytest", "-v"]


class FakePool:
    """假沙箱：broken(导出的代码目录) 返回失败的用例名；也可以抛错模拟 Docker 没开。"""

    def __init__(self, broken: Any = lambda _d: []) -> None:
        self.broken, self.calls = broken, 0

    async def execute_in_warm_pool(self, d: Any, command: list[str], *, timeout_s: float = 0) -> SandboxRunResult:
        self.calls += 1
        await asyncio.sleep(0.01)
        bad = self.broken(Path(d))
        out = "\n".join([*(f"{n} FAILED" for n in bad), "tests/t.py::test_ok PASSED"])
        return SandboxRunResult(
            mode="fake", container_name="c", exit_code=1 if bad else 0, stdout=out, stderr="", timed_out=False,
            oom_killed=False, duration_ms=1, lease_acquire_ms=0, stage_workspace_ms=0, exec_command_ms=1,
        )


def _prepare(tmp_path: Path, broken: Any = lambda _d: []) -> tuple[Any, Any, FakePool]:
    store, orch, _ = _setup(tmp_path)
    orch.sandbox_pool = pool = FakePool(broken)
    return store, orch, pool


def _start(orch: Any, title: str) -> dict[str, Any]:
    return orch.submit_task(project_id="proj_ag", creator_id="alice", title=title, goal="改代码的目标")


def _commit(orch: Any, task: dict[str, Any], files: dict[str, str | None]) -> None:
    wt = Path(task["worktree_path"])
    for name, text in files.items():
        if text is None:
            (wt / name).unlink()
            continue
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text(text, encoding="utf-8", newline="")
    orch.worktrees.commit_all_in_worktree(wt, author_name="alice", message="work")


def _merge(store: Any, orch: Any, task: dict[str, Any]) -> dict[str, Any]:
    with store.session() as db:
        db.execute("UPDATE agent_tasks SET status = 'SUCCEEDED' WHERE task_id = ?", (task["task_id"],))
    out = orch.merge_verified_task(task["task_id"], merger_id="bob")
    assert out["merge_report"]["merged"], out
    return out["task"]


def _repo(orch: Any) -> Path:
    return orch.worktrees.base_repo_path("proj_ag")


def _tree(orch: Any, ref: str = "main") -> str:
    return _run_git(_repo(orch), ["rev-parse", f"{ref}^{{tree}}"]).stdout.strip()


async def test_fast_forward_with_sync_merge_reverts_only_this_task(tmp_path: Path) -> None:
    """快进合并，分支里有好几个提交，还有一次同步主干的合并提交：只撤这个任务的，别人的保留，历史不改写。"""
    store, orch, pool = _prepare(tmp_path)
    mine, other = _start(orch, "修复负数截断"), _start(orch, "加汇总函数")
    _commit(orch, mine, {"src/calc.py": FIXED})
    _commit(orch, other, {"src/sum.py": "def total(xs):\n    return sum(xs)\n"})
    _merge(store, orch, other)
    assert orch.worktrees.merge_target_into_worktree(mine["worktree_path"], "main") == []
    _commit(orch, mine, {"src/中文 说明.md": "新文件\n", "tests/test_calc.py": None})
    task = _merge(store, orch, mine)
    assert task["merge_result"]["fast_forward"] is True
    head, before = orch.worktrees.get_branch_head("proj_ag"), task["merge_result"]["target_head_before"]

    out = await revert_merged_task(orch, task, user_id="bob", reason="线上金额算错")
    commit = out["reverted"]["commit"]
    assert _tree(orch) == _tree(orch, before)  # 内容回到合并前，别人的 sum.py 还在
    assert (_repo(orch) / "src/sum.py").exists() and (_repo(orch) / "tests/test_calc.py").exists()
    parents = _run_git(_repo(orch), ["rev-list", "--parents", "-1", "main"]).stdout.split()
    assert parents == [commit, head]  # 只多一个普通提交，原来的历史都在
    msg = _run_git(_repo(orch), ["log", "-1", "--format=%an|%B"]).stdout
    assert msg.startswith("bob|revert: 修复负数截断") and "线上金额算错" in msg
    assert pool.calls == 2 and _run_git(_repo(orch), ["status", "--porcelain"]).stdout == ""
    assert "_revert_" not in _run_git(_repo(orch), ["worktree", "list"]).stdout


async def test_three_way_merge_revert_keeps_later_work_and_leaves_trail(tmp_path: Path, monkeypatch: Any) -> None:
    store, orch, _ = _prepare(tmp_path)
    seen: list[str] = []
    monkeypatch.setattr(bugs, "on_reverted", lambda _s, t: seen.append(t["task_id"]))
    monkeypatch.setattr(bugs, "on_merged", lambda *_: None)
    a, b, later = _start(orch, "任务甲"), _start(orch, "任务乙"), _start(orch, "任务丙")
    _commit(orch, a, {"src/a.py": "A = 1\n"})
    _commit(orch, b, {"src/calc.py": FIXED})
    _merge(store, orch, a)
    task = _merge(store, orch, b)
    assert task["merge_result"]["fast_forward"] is False
    _commit(orch, later, {"src/later.py": "L = 1\n"})
    _merge(store, orch, later)
    follow = orch.submit_task(project_id="proj_ag", creator_id="alice", title="后续任务", goal="依赖任务乙的改动",
                              depends_on=[b["task_id"]])
    assert task_links.blocking(store, follow) == []

    out = await revert_merged_task(orch, task, user_id="bob", reason="  客户反馈异常 ")
    repo = _repo(orch)
    assert (repo / "src/calc.py").read_text(encoding="utf-8") == CALC
    assert (repo / "src/a.py").exists() and (repo / "src/later.py").exists()

    mr = store.get_task(b["task_id"])["merge_result"]
    assert mr["merged"] is True and set(mr["reverted"]) == {"commit", "by", "reason", "at"}
    assert mr["reverted"]["reason"] == "客户反馈异常" and mr["reverted"] == out["reverted"]
    assert [d["task_id"] for d in task_links.blocking(store, follow)] == [b["task_id"]]  # 后续任务重新被挡住
    assert seen == [b["task_id"]]
    ev = [e for e in store.list_task_events(b["task_id"]) if e["event_type"] == "BRANCH_REVERTED"]
    assert len(ev) == 1 and ev[0]["payload"] == {"reason": "客户反馈异常", "commit": mr["reverted"]["commit"]}
    note = store.list_notifications("alice")[0]
    assert note["kind"] == "rejected" and "Bob Maintainer" in note["title"] and "撤回" in note["title"]
    assert not [n for n in store.list_notifications("bob") if n["kind"] == "rejected"]
    assert store.list_project_audit("proj_ag")[0]["action"] == "task_revert"
    mem = next(m for m in store.list_memories("proj_ag") if m["title"].startswith("事故记录：任务乙"))
    assert (mem["status"], mem["author_id"], mem["tier"]) == ("PENDING_REVIEW", "bob", "project_shared")
    assert "客户反馈异常" in mem["content"]

    # 再点一次：说清楚已经被谁撤回
    with pytest.raises(RevertBlocked) as e:
        await revert_merged_task(orch, store.get_task(b["task_id"]), user_id="erin", reason="再撤一次")
    assert e.value.detail["code"] == "already_reverted" and "Bob Maintainer" in e.value.detail["message"]


async def test_conflict_leaves_main_untouched_even_when_forced(tmp_path: Path) -> None:
    store, orch, pool = _prepare(tmp_path)
    a = _start(orch, "先改的任务")
    _commit(orch, a, {"src/calc.py": FIXED, "src/中文.py": "X = 1\n"})
    first = _merge(store, orch, a)
    b = _start(orch, "后改的任务")
    _commit(orch, b, {"src/calc.py": FIXED.replace("max(0.0, val)", "max(0.0, round(val, 2))"), "src/中文.py": "X = 2\n"})
    _merge(store, orch, b)
    head = orch.worktrees.get_branch_head("proj_ag")
    for force in (False, True):
        with pytest.raises(RevertBlocked) as e:
            await revert_merged_task(orch, first, user_id="bob", reason="想撤第一个", force=force)
        assert e.value.detail["code"] == "conflict" and e.value.detail["files"] == ["src/calc.py", "src/中文.py"]
    assert orch.worktrees.get_branch_head("proj_ag") == head and pool.calls == 0
    assert "reverted" not in store.get_task(a["task_id"])["merge_result"]
    # 先撤后面的，再撤前面的，就能成
    await revert_merged_task(orch, store.get_task(b["task_id"]), user_id="bob", reason="先撤后面的")
    await revert_merged_task(orch, first, user_id="bob", reason="再撤前面的")
    assert (_repo(orch) / "src/calc.py").read_text(encoding="utf-8") == CALC


async def test_failing_or_missing_tests_need_force(tmp_path: Path) -> None:
    def broken(d: Path) -> list[str]:
        return ["tests/t.py::test_old"] + ([] if "max(" in (d / "src/calc.py").read_text("utf-8") else ["tests/t.py::test_neg"])

    store, orch, pool = _prepare(tmp_path, broken)
    a = _start(orch, "修复负数截断")
    _commit(orch, a, {"src/calc.py": FIXED})
    task = _merge(store, orch, a)
    head = orch.worktrees.get_branch_head("proj_ag")
    with pytest.raises(RevertBlocked) as e:
        await revert_merged_task(orch, task, user_id="bob", reason="撤回试试")
    assert e.value.detail["code"] == "tests_failed"
    assert e.value.detail["failed_tests"] == ["tests/t.py::test_neg"]  # 撤回前就失败的不算

    def no_docker(_d: Path) -> list[str]:
        raise RuntimeError("Cannot connect to the Docker daemon")

    pool.broken = no_docker
    with pytest.raises(RevertBlocked) as e:
        await revert_merged_task(orch, task, user_id="bob", reason="撤回试试")
    assert e.value.detail["code"] == "tests_unavailable" and "Docker" in e.value.detail["message"]
    assert orch.worktrees.get_branch_head("proj_ag") == head
    assert not [ev for ev in store.list_task_events(a["task_id"]) if ev["event_type"] == "BRANCH_REVERTED"]

    calls = pool.calls
    out = await revert_merged_task(orch, task, user_id="bob", reason="确认要撤", force=True)
    assert out["reverted"]["by"] == "bob" and pool.calls == calls
    assert store.list_project_audit("proj_ag")[0]["detail"]["force"] is True


async def test_two_people_at_once_only_one_wins(tmp_path: Path) -> None:
    store, orch, _ = _prepare(tmp_path)
    a = _start(orch, "被撤的任务")
    _commit(orch, a, {"src/calc.py": FIXED})
    task = _merge(store, orch, a)
    n = int(_run_git(_repo(orch), ["rev-list", "--count", "main"]).stdout)
    res = await asyncio.gather(
        *(revert_merged_task(orch, task, user_id=u, reason=f"{u} 要撤") for u in ("bob", "erin")), return_exceptions=True
    )
    won = [r for r in res if isinstance(r, dict)]
    lost = [r for r in res if isinstance(r, RevertBlocked)]
    assert len(won) == 1 and len(lost) == 1 and lost[0].detail["code"] == "already_reverted"
    assert int(_run_git(_repo(orch), ["rev-list", "--count", "main"]).stdout) == n + 1
    assert len([m for m in store.list_memories("proj_ag") if m["title"].startswith("事故记录")]) == 1


async def test_main_moving_during_tests_is_retried_not_overwritten(tmp_path: Path) -> None:
    store, orch, pool = _prepare(tmp_path)
    a, b = _start(orch, "被撤的任务"), _start(orch, "测试期间合并的任务")
    _commit(orch, a, {"src/calc.py": FIXED})
    _commit(orch, b, {"src/b.py": "B = 1\n"})
    task = _merge(store, orch, a)

    todo = [b]

    def merge_meanwhile(_d: Path) -> list[str]:
        if todo:
            _merge(store, orch, todo.pop())
        return []

    pool.broken = merge_meanwhile
    await revert_merged_task(orch, task, user_id="bob", reason="撤回期间有人合并")
    assert pool.calls == 4  # 主干变了，重新试、重新测
    assert (_repo(orch) / "src/b.py").exists()
    assert (_repo(orch) / "src/calc.py").read_text(encoding="utf-8") == CALC


async def test_failure_between_record_and_push_recovers(tmp_path: Path, monkeypatch: Any) -> None:
    store, orch, _ = _prepare(tmp_path)
    a = _start(orch, "被撤的任务")
    _commit(orch, a, {"src/calc.py": FIXED})
    task = _merge(store, orch, a)
    wts, real = orch.worktrees, orch.worktrees.advance_branch

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("磁盘满了")

    monkeypatch.setattr(wts, "advance_branch", boom)
    with pytest.raises(RuntimeError):
        await revert_merged_task(orch, task, user_id="bob", reason="第一次没成")
    assert "reverted" not in store.get_task(a["task_id"])["merge_result"]  # 主干没动，记录也跟着回滚

    def advance_then_die(*args: Any, **kw: Any) -> None:
        real(*args, **kw)
        raise RuntimeError("进程被杀")

    monkeypatch.setattr(wts, "advance_branch", advance_then_die)
    with pytest.raises(RuntimeError):
        await revert_merged_task(orch, task, user_id="bob", reason="第二次断在中间")
    head = wts.get_branch_head("proj_ag")
    monkeypatch.setattr(wts, "advance_branch", real)
    out = await revert_merged_task(orch, task, user_id="bob", reason="第三次补上记录")
    assert out["reverted"]["commit"] == head == wts.get_branch_head("proj_ag")  # 不会再撤一遍


async def test_nothing_to_revert_and_not_merged(tmp_path: Path) -> None:
    store, orch, _ = _prepare(tmp_path)
    a = _start(orch, "还没合并")
    with pytest.raises(ValueError, match="还没有合并"):
        await revert_merged_task(orch, a, user_id="bob", reason="点早了")
    empty = _merge(store, orch, a)  # 分支上没有任何提交
    with pytest.raises(ValueError, match="不用撤回"):
        await revert_merged_task(orch, empty, user_id="bob", reason="没有改动")
    b = _start(orch, "被人手工改回去了")
    _commit(orch, b, {"src/calc.py": FIXED})
    merged = _merge(store, orch, b)
    c = _start(orch, "手工改回去")
    _commit(orch, c, {"src/calc.py": CALC})
    _merge(store, orch, c)
    with pytest.raises(ValueError, match="不用撤回"):
        await revert_merged_task(orch, merged, user_id="bob", reason="没有改动")
    with pytest.raises(ValueError, match="原因"):
        await revert_merged_task(orch, merged, user_id="bob", reason="   ")


def test_judge_edge_cases() -> None:
    def run(rc: int, out: str = "", **kw: Any) -> dict[str, Any]:
        return {"exit_code": rc, "stdout": out, "stderr": "", **kw}

    ok = run(0, "t.py::a PASSED")
    assert judge(PYTEST, ok, run(5)) is None  # 唯一的测试是这个任务带来的
    collect = judge(PYTEST, ok, run(2, "ERROR tests/test_b.py - ImportError\n"))
    assert collect and collect.detail["failed_tests"] == ["tests/test_b.py"]
    npm = judge(["npm", "test"], run(0), run(1, "1 failing"))
    assert npm and npm.detail["code"] == "tests_failed" and "1 failing" in npm.detail["output"]
    for before, after in [(ok, run(-1, timed_out=True)), (run(-1, timed_out=True), run(1, "t.py::a FAILED")),
                          (run(127), run(127)), (ok, run(137, oom_killed=True))]:
        res = judge(PYTEST, before, after)
        assert res and res.detail["code"] == "tests_unavailable"


@pytest.mark.skipif(not _docker_ok(), reason="需要 Docker")
async def test_real_sandbox_blocks_then_allows(tmp_path: Path) -> None:
    store, orch, pool = _setup(tmp_path)
    try:
        a, b = _start(orch, "修复负数截断"), _start(orch, "加个小工具")
        _commit(orch, a, {"src/calc.py": FIXED})
        _commit(orch, b, {"src/b.py": "B = 1\n", "tests/test_b.py": "from b import B\n\ndef test_b():\n    assert B == 1\n"})
        ta, tb = _merge(store, orch, a), _merge(store, orch, b)
        with pytest.raises(RevertBlocked) as e:
            await revert_merged_task(orch, ta, user_id="bob", reason="会弄坏测试")
        assert e.value.detail["code"] == "tests_failed", e.value.detail
        assert e.value.detail["failed_tests"] == ["tests/test_calc.py::test_negative_clamped"]
        await revert_merged_task(orch, tb, user_id="bob", reason="不影响别的测试")
        assert not (_repo(orch) / "src/b.py").exists()
    finally:
        await pool.close()


def test_http_revert_permissions_and_structured_errors(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "revert.db")
    try:
        orch, store = client.app.state.orchestrator, client.app.state.store
        real, orch.sandbox_pool = orch.sandbox_pool, FakePool()
        made = _offline_task(client, h["alice_dev"], "修复负数截断函数")
        tid = made["task"]["task_id"]
        url = f"/api/v1/tasks/{tid}/revert"
        assert client.post(url, headers=h["bob_maintainer"], json={"reason": "还没合并"}).status_code == 400
        r = client.post(f"/api/v1/approvals/{made['approval']['approval_id']}/decide", headers=h["bob_maintainer"],
                        json={"expected_version": 1, "decision": "APPROVED"})
        assert r.json()["task"]["status"] == "SUCCEEDED", r.text
        assert client.post(f"/api/v1/tasks/{tid}/merge", headers=h["bob_maintainer"], json={}).status_code == 200

        for who in ("alice_dev", "dave_viewer"):
            assert client.post(url, headers=h[who], json={"reason": "我想撤"}).status_code == 403
        assert client.post(url, json={"reason": "没登录"}).status_code == 401
        assert client.post(url, headers=h["bob_maintainer"], json={}).status_code == 422
        assert client.post(url, headers=h["bob_maintainer"], json={"reason": "   "}).status_code == 400
        assert client.post("/api/v1/tasks/nope/revert", headers=h["bob_maintainer"], json={"reason": "x"}).status_code == 404

        orch.sandbox_pool.broken = lambda d: [] if "max(" in (d / "src/calc.py").read_text("utf-8") else ["tests/t.py::test_neg"]
        r = client.post(url, headers=h["bob_maintainer"], json={"reason": "线上出错"})
        assert r.status_code == 409 and r.json()["detail"]["failed_tests"] == ["tests/t.py::test_neg"]
        store.record_project_audit("proj_relay", actor_id="bob_maintainer", action="push_to_source", target=f"bitagent/{tid}")
        r = client.post(url, headers=h["carol_owner"], json={"reason": "线上出错", "force": True})
        assert r.status_code == 200, r.text
        assert r.json()["reverted"]["pushed_branch"] == f"bitagent/{tid}"
        assert r.json()["task"]["merge_result"]["reverted"]["by"] == "carol_owner"
        r = client.post(url, headers=h["bob_maintainer"], json={"reason": "再来"})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "already_reverted"
        orch.sandbox_pool = real
    finally:
        client.__exit__(None, None, None)


async def test_side_effect_failures_do_not_undo_the_revert(tmp_path: Path, monkeypatch: Any) -> None:
    store, orch, _ = _prepare(tmp_path)
    a = _start(orch, "被撤的任务")
    _commit(orch, a, {"src/calc.py": FIXED})
    task = _merge(store, orch, a)

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("写不进去")

    monkeypatch.setattr(store, "create_memory", boom)
    monkeypatch.setattr(revert.bugs, "on_reverted", boom)
    out = await revert_merged_task(orch, task, user_id="bob", reason="草稿写不进去也要撤")
    assert out["task"]["merge_result"]["reverted"]["commit"] == orch.worktrees.get_branch_head("proj_ag")
    assert store.list_notifications("alice")[0]["kind"] == "rejected"
