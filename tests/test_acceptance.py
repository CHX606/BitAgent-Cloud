"""需求验收：任务全合并了才能验；通过才算完成，不通过派出修改任务，撤回后要重验。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from bit_agent.cloud import acceptance, nudges, progress, requirements as rq, revert
from bit_agent.cloud.db import OptimisticLockConflictError, _m19_acceptance
from tests.test_first_run import PW, _app
from tests.test_revert import _commit, _merge, _prepare

PID = "proj_ag"


def _dispatched(store: Any, orch: Any, *, author: str = "alice", n: int = 2) -> dict[str, Any]:
    """alice 提需求，bob 拆成 n 个任务派出去。"""
    req = rq.create_requirement(store, project_id=PID, author_id=author, title="支持优惠券", body="怎样算完成：过期的券选不了")
    items = [{"key": f"T{i}", "title": f"券{i}", "goal": "做完，测试通过", "assignee_id": "alice"} for i in range(n)]
    req = rq.save_items(store, req, actor_id="bob", version=1, items=items)
    return rq.dispatch(store, orch, req, actor_id="bob", version=req["version"])


def _finish(store: Any, orch: Any, task_id: str, path: str) -> None:
    """不跑 AI，直接把改动放到分支上合并，走的是真实的合并流程。"""
    orch.start_assigned_task(task_id, user_id="alice")
    task = store.get_task(task_id)
    _commit(orch, task, {path: f"# {task_id}\n"})
    _merge(store, orch, task)


def _get(store: Any, req: dict[str, Any]) -> dict[str, Any]:
    return rq.get_requirement(store, req["requirement_id"]) or {}


def _ready(store: Any, orch: Any, **kw: Any) -> dict[str, Any]:
    req = _dispatched(store, orch, **kw)
    for i, t in enumerate(req["tasks"]):
        _finish(store, orch, t["task_id"], f"src/new{i}.py")
    return _get(store, req)


def _told(store: Any, user: str, word: str) -> int:
    return sum(word in n["title"] for n in store.list_notifications(user, limit=50))


async def test_ready_only_when_every_task_is_merged(tmp_path: Path) -> None:
    store, orch, _ = _prepare(tmp_path)
    req = _dispatched(store, orch)
    assert req["stage"] == "DOING"
    a, b = (t["task_id"] for t in req["tasks"])
    _finish(store, orch, a, "src/a.py")
    assert _get(store, req)["stage"] == "DOING" and _told(store, "alice", "等你验收") == 0
    with pytest.raises(OptimisticLockConflictError, match="还有任务没合并"):
        acceptance.accept(store, req, actor_id="alice", version=_get(store, req)["version"])
    _finish(store, orch, b, "src/b.py")
    now = _get(store, req)
    # 提醒提需求的人，只提醒一次；进度里从“正常”变成“待验收”，不算做完
    assert now["stage"] == "TO_ACCEPT" and _told(store, "alice", "等你验收") == 1 and _told(store, "bob", "等你验收") == 0
    acceptance.refresh(store, req["requirement_id"])
    assert _told(store, "alice", "等你验收") == 1
    g = progress.build(store, PID)["requirements"][0]
    assert (g["risk"], g["accept_waiting_on"], g["percent"]) == ("accept", ["alice"], 100)

    acceptance.accept(store, now, actor_id="alice", version=now["version"], note="用过期的券试了，选不了")
    done = _get(store, req)
    assert (done["stage"], done["accepted_by"]) == ("ACCEPTED", "alice") and done["comments"][-1]["body"].startswith("验收通过")
    assert progress.build(store, PID)["requirements"][0]["risk"] == "done" and _told(store, "bob", "验收通过") == 1
    with pytest.raises(OptimisticLockConflictError, match="已经验收过"):
        acceptance.accept(store, now, actor_id="bob", version=done["version"])


async def test_closing_the_last_task_also_makes_it_ready(tmp_path: Path) -> None:
    store, orch, _ = _prepare(tmp_path)
    req = _dispatched(store, orch)
    a, b = (t["task_id"] for t in req["tasks"])
    _finish(store, orch, a, "src/a.py")
    orch.cancel_assigned_task(b, user_id="bob", reason="不需要了")
    assert _get(store, req)["stage"] == "TO_ACCEPT"
    # 一个都没做、全撤回了：没有东西可验
    other = _dispatched(store, orch, n=1)
    orch.cancel_assigned_task(other["tasks"][0]["task_id"], user_id="bob", reason="不做了")
    assert _get(store, other)["stage"] == "DOING"


async def test_sent_back_makes_a_fix_task_and_comes_round_again(tmp_path: Path) -> None:
    store, orch, _ = _prepare(tmp_path)
    req = _ready(store, orch)
    with pytest.raises(ValueError, match="没有开发权限"):
        acceptance.send_back(store, orch, req, actor_id="alice", version=req["version"], reason="过期的券还能选", assignee_id="ghost")
    assert _get(store, req)["stage"] == "TO_ACCEPT"
    acceptance.send_back(store, orch, req, actor_id="alice", version=req["version"], reason="过期的券还能选")
    now = _get(store, req)
    fix = next(t for t in now["tasks"] if not t["merged"])
    assert now["stage"] == "DOING" and now["progress"] == {"total": 3, "merged": 2} and fix["assignee_id"] == "alice"
    task = store.get_task(fix["task_id"])
    assert task["status"] == "ASSIGNED" and "过期的券还能选" in task["goal"] and "怎样算完成：过期的券选不了" in task["goal"]
    assert "验收没通过：过期的券还能选" in now["comments"][-1]["body"]
    # 旧页面上再点一次：不会又派一个
    with pytest.raises(OptimisticLockConflictError):
        acceptance.send_back(store, orch, req, actor_id="bob", version=req["version"], reason="过期的券还能选")
    _finish(store, orch, fix["task_id"], "src/fix.py")
    assert _get(store, req)["stage"] == "TO_ACCEPT" and _told(store, "alice", "等你验收") == 2


async def test_failed_to_create_fix_task_puts_it_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, orch, _ = _prepare(tmp_path)
    req = _ready(store, orch, n=1)

    def boom(**_: Any) -> None:
        raise RuntimeError("磁盘满了")

    monkeypatch.setattr(orch, "submit_task", boom)
    with pytest.raises(RuntimeError):
        acceptance.send_back(store, orch, req, actor_id="alice", version=req["version"], reason="不对，要改")
    now = _get(store, req)
    assert now["stage"] == "TO_ACCEPT" and not any("没通过" in c["body"] for c in now["comments"])


async def test_revert_cancels_the_acceptance(tmp_path: Path) -> None:
    store, orch, _ = _prepare(tmp_path)
    req = _ready(store, orch)
    acceptance.accept(store, req, actor_id="alice", version=req["version"])
    tid = req["tasks"][0]["task_id"]
    await revert.revert_merged_task(orch, store.get_task(tid), user_id="bob", reason="线上有问题")
    now = _get(store, req)
    assert (now["stage"], now["accepted_at"], now["progress"]["merged"]) == ("DOING", "", 1)
    assert "之前的验收作废" in now["comments"][-1]["body"] and _told(store, "alice", "重新验收") == 1


async def test_maintainer_steps_in_when_the_author_left(tmp_path: Path) -> None:
    store, orch, _ = _prepare(tmp_path)
    store.upsert_user("pm", "pm", "产品小周")
    store.set_project_member(PID, "pm", "viewer")
    req = _ready(store, orch, author="pm", n=1)
    assert acceptance.acceptors(store, req) == ["pm"]
    # 只读的产品经理打回时，任务发起人换成维护者，否则没人能管这个任务
    acceptance.send_back(store, orch, req, actor_id="pm", version=req["version"], reason="页面上看不到券")
    fix = next(t for t in _get(store, req)["tasks"] if not t["merged"])
    assert store.get_task(fix["task_id"])["creator_id"] == "bob"
    store.remove_project_member(PID, "pm")
    _finish(store, orch, fix["task_id"], "src/fix.py")
    assert set(acceptance.acceptors(store, req)) == {"bob", "erin"} and _told(store, "bob", "等你验收") == 1


async def test_waiting_too_long_gets_nudged(tmp_path: Path) -> None:
    store, orch, _ = _prepare(tmp_path)
    req = _ready(store, orch, n=1)
    noon = datetime(2026, 12, 23, 12).astimezone(UTC)  # 工作日中午
    with store.session() as db:
        db.execute("UPDATE requirements SET ready_at = ? WHERE requirement_id = ?", ((noon - timedelta(days=2)).isoformat(), req["requirement_id"]))
        db.execute("UPDATE notifications SET created_at = '2026-12-01T00:00:00+00:00'")
    assert nudges.auto(store, now=noon) == 1 and _told(store, "alice", "等你验收需求") == 1
    req = _get(store, req)
    with pytest.raises(ValueError, match="等你自己"):
        nudges.requirement(store, req, user_id="alice")
    with pytest.raises(ValueError, match="刚催过"):
        nudges.requirement(store, req, user_id="bob")


async def test_upgrade_does_not_dig_up_finished_work(tmp_path: Path) -> None:
    store, orch, _ = _prepare(tmp_path)
    old, half = _ready(store, orch, n=1), _dispatched(store, orch, n=1)
    with store.session() as db:
        db.execute("UPDATE requirements SET ready_at = '', accepted_at = '', accepted_by = ''")
        _m19_acceptance(store, db)
    assert _get(store, old)["stage"] == "ACCEPTED" and _get(store, half)["stage"] == "DOING"
    assert acceptance.waiting(store, PID) == []


def test_http_who_may_accept(tmp_path: Path) -> None:
    c = _app(tmp_path)
    try:
        c.post("/api/v1/auth/setup", json={"username": "boss", "display_name": "王磊", "password": PW})
        h = lambda x: {"X-CSRF-Token": x.cookies.get("ba_csrf") or ""}  # noqa: E731
        c.post("/api/v1/projects", headers=h(c), json={"project_id": "pay", "name": "支付"})
        people = {}
        for name, role in (("pm", "viewer"), ("dev", "developer")):
            c.post("/api/v1/projects/pay/members", headers=h(c), json={"username": name, "display_name": name, "role": role, "initial_password": f"{name}-pass-12"})
            people[name] = TestClient(c.app)
            people[name].post("/api/v1/auth/login", json={"username": name, "password": f"{name}-pass-12"})
        pm, dev = people["pm"], people["dev"]
        rid = pm.post("/api/v1/projects/pay/requirements", headers=h(pm), json={"title": "支持优惠券", "body": "过期的券选不了"}).json()["requirement"]["requirement_id"]
        store = c.app.state.store
        url = f"/api/v1/requirements/{rid}"
        assert pm.post(f"{url}/accept", headers=h(pm), json={"expected_version": 1}).status_code == 409  # 还没做
        with store.session() as db:
            db.execute("UPDATE requirements SET status = 'DISPATCHED', ready_at = ? WHERE requirement_id = ?", (datetime.now(UTC).isoformat(), rid))
        # 提的人和维护者能验，别的开发者不行；概览里只有该验的人看到
        assert dev.post(f"{url}/accept", headers=h(dev), json={"expected_version": 1}).status_code == 403
        seen = {n: x.get("/api/v1/overview", params={"project_id": "pay"}).json()["to_accept"] for n, x in (("pm", pm), ("dev", dev), ("boss", c))}
        assert seen == {"pm": [rid], "dev": [], "boss": []}
        assert pm.post(f"{url}/send-back", headers=h(pm), json={"expected_version": 1, "reason": "  "}).status_code == 422
        assert c.post(f"{url}/nudge", headers=h(c)).json() == {"nudged": ["pm"]}
        r = pm.post(f"{url}/accept", headers=h(pm), json={"expected_version": 1, "note": "可以"})
        assert r.status_code == 200 and r.json()["requirement"]["stage"] == "ACCEPTED", r.text
        json.dumps(r.json())
    finally:
        c.__exit__(None, None, None)
