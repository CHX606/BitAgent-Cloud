"""AI 总结的经验：同一件事归到一条，碰到两次才请人审核。用的是团队模拟里真实出现过的草稿。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from typing import Any

from bit_agent.cloud import lessons
from bit_agent.cloud.db import CloudStore, _m18_lessons
from bit_agent.cloud.scripted_model import ScriptedToolModel
from test_agent_loop_and_budget import FIX, _cfg, _setup
from tests.test_first_run import PW, _app

PID = "proj_ag"
MERGE = [
    ("合并组合根时保留各分支的服务及共享依赖", "组合根发生冲突时，要同时保留双方服务注册和依赖注入，避免静默丢失主干功能或创建不一致的服务实例；增加跨服务集成测试验证合并结果。"),
    ("合并组合根时保留双方服务接线", "组合根的冲突不能只选择一侧，否则会静默丢失另一分支服务；应同时保留依赖注入，并用跨服务数据流测试验证共享实例。"),
    ("合并组合根时同时验证各服务", "组合根冲突可能让服务丢失或阻止整个应用导入；合并时应保留双方服务注册，并用集成测试验证共享依赖及功能。"),
]
OTHER = [
    ("批量导入应复用单条写入的领域规则", "逐行调用既有身份服务可保持校验、租户隔离与审计事务一致；文件内重复项应独立追踪，包括首次出现但验证失败的行。"),
    ("公开健康检查须在认证和限流之前路由", "仅定义健康检查函数不能使其通过 HTTP 访问；应在 WSGI 分发中于认证和限流之前注册公开路由，并测试无凭证及限流耗尽时的行为。"),
    ("历史指标应按事件快照分组和授权", "聚合历史评价时，使用评价发生时保存的团队而非工单当前团队，并在同一快照字段上应用团队权限范围，避免团队变更影响结果或泄露数据。"),
]


def _add(store: CloudStore, task: str, lesson: tuple[str, str], **kw: Any) -> dict[str, Any]:
    row = store.record_lesson(project_id=PID, author_id="alice", task_id=task, title=lesson[0], content=lesson[1], **kw)
    assert row is not None
    return row


def test_same_thing_twice_asks_for_review_once(tmp_path: Path) -> None:
    store, _, _ = _setup(tmp_path)
    first = _add(store, "t1", MERGE[0])
    assert first["status"] == "OBSERVED"
    assert _add(store, "t1", MERGE[1])["status"] == "OBSERVED"  # 同一个任务返工后再合并，不算第二次
    for i, o in enumerate(OTHER):
        assert _add(store, f"o{i}", o)["status"] == "OBSERVED"
    second = _add(store, "t2", MERGE[1])
    assert second["memory_id"] == first["memory_id"] and second["status"] == "PENDING_REVIEW"
    _add(store, "t3", MERGE[2])
    view = store.memories_view(PID, viewer_id="bob")
    assert [(m["seen"], m["status"]) for m in view if m["status"] == "PENDING_REVIEW"] == [(3, "PENDING_REVIEW")]
    assert len(view) == 4 and "sources_json" not in view[0]


def test_decided_ones_do_not_come_back(tmp_path: Path) -> None:
    store, _, _ = _setup(tmp_path)
    _add(store, "t1", MERGE[0])
    row = _add(store, "t2", MERGE[1])
    row = store.review_memory_cas(
        row["memory_id"], action="approve", reviewer_id="bob", expected_version=row["version"], title="合并冲突时两边的注册都要留", content="改过措辞的内容，说清楚怎么做。"
    )
    assert row["title"] == "合并冲突时两边的注册都要留" and row["version_history"][-1]["version"] == 1
    again = _add(store, "t3", MERGE[2])
    # 只计数：人改好的措辞、状态和时间都不动
    assert (again["memory_id"], again["status"], again["title"], again["updated_at"]) == (row["memory_id"], "PUBLISHED", row["title"], row["updated_at"])
    store.review_memory_cas(row["memory_id"], action="reject", reviewer_id="bob", expected_version=row["version"])
    assert _add(store, "t4", MERGE[0])["status"] == "REJECTED"
    assert len(store.list_memories(PID)) == 1


def test_two_tasks_merging_together_make_one_entry(tmp_path: Path) -> None:
    store, _, _ = _setup(tmp_path)
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda i: _add(store, f"t{i}", MERGE[i % 3]), range(16)))
    rows = store.memories_view(PID, viewer_id="bob")
    assert [(r["seen"], r["status"]) for r in rows] == [(16, "PENDING_REVIEW")]


async def test_only_real_feedback_skips_the_wait(tmp_path: Path) -> None:
    """Agent 说“来自审批意见”不算数，任务里真有人提过意见才直接请人审核。"""
    store, orch, _ = _setup(tmp_path)
    submit = ("submit_patch", {"summary": "改好了", "lesson_title": OTHER[0][0], "lesson_content": OTHER[0][1], "lesson_from_feedback": True})
    t = orch.submit_task(project_id=PID, creator_id="alice", title="修复截断", goal="负数应截断为 0")["task_id"]
    res = await orch.execute_until_approval(t, agent_config=_cfg(ScriptedToolModel([FIX, submit])))
    assert res["task"]["context_snapshot"]["extracted_memory_candidate"]["from_feedback"] is True
    assert orch._had_feedback(t) is False
    assert orch.post_user_message(t, author_id="bob", content="以后批量导入都走单条写入那套校验")["mode"] == "revise"
    assert orch._had_feedback(t) is True
    assert _add(store, t, OTHER[0], from_feedback=True)["status"] == "PENDING_REVIEW"


async def test_lesson_is_optional(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    t = orch.submit_task(project_id=PID, creator_id="alice", title="修复截断", goal="负数应截断为 0")["task_id"]
    res = await orch.execute_until_approval(t, agent_config=_cfg(ScriptedToolModel([FIX, ("submit_patch", {"summary": "改好了"})])))
    assert res["task"]["status"] == "WAITING_APPROVAL", res["task"]["error_message"]
    assert store.record_lesson(project_id=PID, author_id="alice", task_id=t, title="", content="") is None


async def test_every_published_rule_reaches_the_agent(tmp_path: Path) -> None:
    """以前只给最近的 6 条，页面却说每个任务都会遵守。"""
    store, orch, _ = _setup(tmp_path)
    for i in range(12):
        store.create_memory({"project_id": PID, "author_id": "bob", "tier": "project_shared", "status": "PUBLISHED", "title": f"规矩{i:02d}号", "content": "照做就行"})
    seen: list[str] = []

    model = ScriptedToolModel([FIX, ("submit_patch", {"summary": "改好了"})])
    original = model.get_response

    async def spy(system_instructions: Any, *a: Any, **k: Any) -> Any:
        seen.append(str(system_instructions))
        return await original(system_instructions, *a, **k)

    model.get_response = spy  # type: ignore[method-assign]
    t = orch.submit_task(project_id=PID, creator_id="alice", title="修复截断", goal="负数应截断为 0")["task_id"]
    await orch.execute_until_approval(t, agent_config=_cfg(model))
    assert all(f"规矩{i:02d}号" in seen[0] for i in range(12))


def test_too_many_rules_are_flagged() -> None:
    rows = [{"tier": "project_shared", "status": "PUBLISHED", "title": "t", "content": "长" * 1000} for _ in range(20)]
    assert len(lessons.applied(rows)) == 11
    assert len(lessons.applied([{**r, "content": "短"} for r in rows * 3])) == lessons.MAX_RULES
    assert lessons.applied([{**rows[0], "content": "长" * 20_000}])  # 再长也至少给一条


def test_old_drafts_are_merged_on_upgrade(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    t = orch.submit_task(project_id=PID, creator_id="alice", title="合并服务", goal="合并")["task_id"]
    with store.session() as db:
        db.execute("UPDATE agent_tasks SET context_snapshot_json = ? WHERE task_id = ?",
                   (json.dumps({"extracted_memory_candidate": {"title": MERGE[0][0]}}, ensure_ascii=False), t))
    mk = lambda title, content, tag="core": store.create_memory(  # noqa: E731
        {"project_id": PID, "author_id": "alice", "tier": "project_shared", "module_tag": tag, "title": title, "content": content})
    for x in [*MERGE, *OTHER]:
        mk(*x)
    mk("事故记录：限流整理", "撤回原因：不符合约定", "general")
    mk("金额一律用整数分", "所有金额用整数分保存", "general")
    with store.session() as db:
        _m18_lessons(store, db)
        _m18_lessons(store, db)  # 再跑一遍也不会变
    view = {m["title"]: m for m in store.memories_view(PID, viewer_id="bob")}
    waiting = sorted((m["origin"], m["seen"]) for m in view.values() if m["status"] == "PENDING_REVIEW")
    assert waiting == [("agent", 3), ("human", 0), ("incident", 0)]
    assert sum(m["status"] == "OBSERVED" for m in view.values()) == 3
    merged = next(m for m in view.values() if m["origin"] == "agent" and m["seen"] == 3)
    assert merged["seen_in"] == [{"task_id": t, "title": "合并服务"}]
    with store.session() as db:  # 被并进去的原文还在，没有删
        assert len(db.fetchall("SELECT 1 AS x FROM team_memories WHERE status = 'MERGED'")) == 2


def test_stale_observations_are_cleared(tmp_path: Path) -> None:
    store, _, _ = _setup(tmp_path)
    old, new = _add(store, "t1", OTHER[0]), _add(store, "t2", OTHER[1])
    with store.session() as db:
        db.execute("UPDATE team_memories SET updated_at = '2020-01-01T00:00:00+00:00' WHERE memory_id = ?", (old["memory_id"],))
    assert store.purge_expired()["lessons"] == 1
    assert [m["memory_id"] for m in store.list_memories(PID)] == [new["memory_id"]]
    with store.session() as db:
        assert {r["memory_id"] for r in db.fetchall("SELECT memory_id FROM team_memory_versions")} == {new["memory_id"]}


def test_one_person_project_can_publish(tmp_path: Path) -> None:
    """页面一直说一个人的项目可以自己发布，后端却总是拒绝。"""
    client = _app(tmp_path)
    try:
        client.post("/api/v1/auth/setup", json={"username": "admin", "display_name": "管理员", "password": PW})
        h = {"X-CSRF-Token": client.cookies.get("ba_csrf") or ""}
        assert client.post("/api/v1/projects", headers=h, json={"project_id": "solo", "name": "单人"}).status_code == 200
        m = client.post("/api/v1/memories", headers=h, json={"project_id": "solo", "tier": "project_shared", "title": "金额用整数分", "content": "金额一律用整数分"}).json()
        url = f"/api/v1/memories/{m['memory_id']}/review"
        assert client.post(url, headers=h, json={"expected_version": 1, "action": "approve", "title": "x"}).status_code == 422
        r = client.post(url, headers=h, json={"expected_version": 1, "action": "approve", "content": "金额一律用整数分保存"})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "PUBLISHED" and r.json()["content"] == "金额一律用整数分保存"
        ov = client.get("/api/v1/overview", params={"project_id": "solo"}).json()
        assert ov["memories"][0]["applied"] is True
    finally:
        client.__exit__(None, None, None)
