"""后端被强杀、发版重启：任务由另一台自动接着做，写了一半的代码不丢，旧的那台不会继续捣乱。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from bit_agent.cloud.db import LeaseLostError
from bit_agent.cloud.orchestrator import RESUME_NOTE, VERIFY_ERROR_PREFIX, CloudAgentOrchestrator
from bit_agent.cloud.scripted_model import ScriptedToolModel
from test_agent_loop_and_budget import FIX, SUBMIT, _cfg, _setup


def _second_backend(store: Any, first: Any, tmp_path: Path) -> CloudAgentOrchestrator:
    return CloudAgentOrchestrator(
        store=store, worktree_manager=first.worktrees, sandbox_pool=first.sandbox_pool, artifacts_dir=tmp_path / "artifacts"
    )


def _with_model(orch: Any, model: ScriptedToolModel, monkeypatch: pytest.MonkeyPatch) -> None:
    real = orch.revise_with_feedback
    monkeypatch.setattr(orch, "revise_with_feedback", lambda tid, **kw: real(tid, **{**kw, "agent_config": _cfg(model)}))


async def _until(store: Any, tid: str, status: str) -> dict[str, Any]:
    for _ in range(200):
        if (t := store.get_task(tid))["status"] == status:
            return t
        await asyncio.sleep(0.05)
    raise AssertionError(f"一直没到 {status}：{store.get_task(tid)['status']} {store.get_task(tid)['error_message']}")


def _task(orch: Any) -> str:
    return orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")["task_id"]


async def _crash_after_first_edit(store: Any, orch: Any, tid: str) -> None:
    """改完一个文件、正等模型下一次回答时进程没了：没有任何收尾代码会执行。"""
    hang = asyncio.Event()

    class Hanging(ScriptedToolModel):
        async def get_response(self, *a: Any, **kw: Any) -> Any:
            if self.calls == 1:
                hang.set()
                await asyncio.sleep(3600)
            return await super().get_response(*a, **kw)

    run = asyncio.create_task(orch.execute_until_approval(tid, agent_config=_cfg(Hanging([FIX, SUBMIT]))))
    await asyncio.wait_for(hang.wait(), 20)
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)
    assert store.get_task(tid)["status"] == "RUNNING"


async def test_another_backend_picks_up_with_the_half_done_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, a, _ = _setup(tmp_path)
    tid = _task(a)
    store.append_task_event(tid, event_type="USER_MESSAGE", actor_id="bob", payload={"content": "负零也要处理", "mode": "steer"})
    await _crash_after_first_edit(store, a, tid)

    b = _second_backend(store, a, tmp_path)
    b.loop = asyncio.get_running_loop()
    seen: dict[str, bool] = {}

    def check(model_input: Any) -> Any:
        text = str(model_input)
        seen.update(note=RESUME_NOTE[:20] in text, said="负零也要处理" in text)
        return SUBMIT

    _with_model(b, ScriptedToolModel([check]), monkeypatch)
    assert await asyncio.to_thread(b.reap_stale) == []  # 心跳还新鲜，不抢
    a.release_leases()  # 正常关机会这样交出来；强杀则等 90 秒
    assert await asyncio.to_thread(b.reap_stale) == [tid]
    t = await _until(store, tid, "WAITING_APPROVAL")
    assert seen == {"note": True, "said": True}
    patch = store.list_patch_approvals(task_id=tid)[0]
    assert "max(0.0, val)" in patch["patched_files"]["src/calc.py"], "崩溃前改好的代码丢了"
    assert not (t["context_snapshot"].get("draft") or {})
    kinds = [e["event_type"] for e in store.list_task_events(tid, after_seq=0)]
    assert kinds.count("AUTO_RESUMED") == 1
    # 自己接上了，就不用打扰人
    assert not [n for n in store.list_notifications("alice") if n["kind"] == "interrupted"]


async def test_gives_up_after_two_automatic_tries(tmp_path: Path) -> None:
    store, a, _ = _setup(tmp_path)
    tid = _task(a)
    await _crash_after_first_edit(store, a, tid)
    for _ in range(2):
        store.append_task_event(tid, event_type="AUTO_RESUMED", actor_id="orchestrator", payload={})
    b = _second_backend(store, a, tmp_path)
    b.loop = asyncio.get_running_loop()
    a.release_leases()
    assert await asyncio.to_thread(b.reap_stale) == [tid]
    t = store.get_task(tid)
    assert t["status"] == "FAILED" and "发一条消息" in t["error_message"]
    assert [n for n in store.list_notifications("alice") if n["kind"] == "interrupted"]


async def test_people_are_told_when_the_agent_gives_up(tmp_path: Path) -> None:
    store, a, _ = _setup(tmp_path)
    tid = _task(a)
    res = await a.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([FIX])))  # 改了但没提交就结束
    assert res["task"]["status"] == "FAILED"
    told = [n for n in store.list_notifications("alice") if n["kind"] == "interrupted"]
    assert len(told) == 1 and told[0]["title"].startswith("Agent 没做完")
    # 重新开跑后，旧的失败原因不再挂着
    seen: list[str] = []

    def look(_: Any) -> Any:
        seen.append(store.get_task(tid)["error_message"])
        return SUBMIT

    out = await a.revise_with_feedback(tid, feedback=["接着做"], agent_config=_cfg(ScriptedToolModel([look])))
    assert out["task"]["status"] == "WAITING_APPROVAL" and seen == [""]


async def test_old_backend_stops_once_the_task_is_taken_over(tmp_path: Path) -> None:
    """只是网络断了一阵、进程没死：回来后发现任务已经归别人，立刻停，不提交、不改状态。"""
    store, a, _ = _setup(tmp_path)
    b = _second_backend(store, a, tmp_path)
    tid = _task(a)

    def stolen(_: Any) -> Any:
        a.release_leases()
        b.claim(tid)
        return FIX

    with pytest.raises(LeaseLostError):
        await a.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([stolen, SUBMIT])))
    t = store.get_task(tid)
    assert t["status"] == "RUNNING" and t["runner_id"] == b.runner_id
    assert not store.list_patch_approvals(task_id=tid)
    assert not (t["context_snapshot"].get("draft") or {}), "旧进程不能盖掉接手那台存的进度"


async def test_two_backends_cannot_run_the_same_task(tmp_path: Path) -> None:
    store, a, _ = _setup(tmp_path)
    b = _second_backend(store, a, tmp_path)
    tid = _task(a)

    async def try_b(_: Any = None) -> None:
        with pytest.raises(ValueError, match="另一台"):
            await b.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([FIX, SUBMIT])))

    class Meanwhile(ScriptedToolModel):
        async def get_response(self, *x: Any, **kw: Any) -> Any:
            if self.calls == 1:
                await try_b()
            return await super().get_response(*x, **kw)

    res = await a.execute_until_approval(tid, agent_config=_cfg(Meanwhile([FIX, SUBMIT])))
    assert res["task"]["status"] == "WAITING_APPROVAL"
    assert len(store.list_patch_approvals(task_id=tid)) == 1


async def test_interrupted_verification_reruns_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, a, _ = _setup(tmp_path)
    tid = _task(a)
    res = await a.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([FIX, SUBMIT])))
    ap = res["approval"]

    async def die(*_: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(a, "_verify_after_approval", die)
    with pytest.raises(asyncio.CancelledError):
        await a.decide_approval_and_resume(ap["approval_id"], reviewer_id="bob", decision="APPROVED", expected_version=ap["version"])
    assert store.get_task(tid)["status"] in {"RESUMING", "VERIFYING"}

    b = _second_backend(store, a, tmp_path)
    assert await asyncio.to_thread(b.reap_stale, stale_seconds=-5) == [tid]  # 没有事件循环（脚本里用）：只标记
    assert store.get_task(tid)["error_message"].startswith(VERIFY_ERROR_PREFIX)  # 页面上能点“重跑验收”

    store.transition_task(tid, "RESUMING")
    store.release_task_leases(b.runner_id)
    b.loop = asyncio.get_running_loop()
    ran: list[str] = []

    async def verified(task: Any, *_: Any) -> dict[str, Any]:
        ran.append(task["task_id"])
        store.transition_task(tid, "VERIFYING")
        return {"task": store.transition_task(tid, "SUCCEEDED")}

    monkeypatch.setattr(b, "_verify_after_approval", verified)
    assert await asyncio.to_thread(b.reap_stale) == [tid]
    await _until(store, tid, "SUCCEEDED")
    assert ran == [tid]
