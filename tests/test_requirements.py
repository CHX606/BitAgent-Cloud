"""需求：提出、讨论、AI 拆解、人工调整、一次派发；权限、并发和失败恢复。模型一律用脚本。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import time
from typing import Any

import pytest

from bit_agent.cloud import requirements as rq
from bit_agent.cloud.db import OptimisticLockConflictError
from bit_agent.cloud.scripted_model import ScriptedToolModel
from test_agent_loop_and_budget import _setup
from tests.test_members_and_notifications import _clear, _unread
from tests.test_rbac_worktree_and_relay import _bootstrap

API = "/api/v1/requirements"
LIST = "/api/v1/projects/proj_relay/requirements"


def _item(key: str, **kw: Any) -> dict[str, Any]:
    return {"key": key, "title": f"任务 {key}", "goal": f"做完 {key}，验收标准：测试通过", "assignee_id": "alice", **kw}


PLAN = [
    _item("T2", depends_on=["T1"], assignee_id="alice", priority=1),
    _item("T1", assignee_id="bob", plan_first=True, reason="公共底座"),
]


def _new(store: Any, **kw: Any) -> dict[str, Any]:
    return rq.create_requirement(
        store, **{"project_id": "proj_ag", "author_id": "alice", "title": "支持优惠券", "body": "背景、要什么、怎样算完成", **kw}
    )


def _saved(store: Any, items: list[dict[str, Any]] = PLAN, **kw: Any) -> dict[str, Any]:
    req = _new(store, **kw)
    return rq.save_items(store, req, actor_id="bob", version=1, items=items)


async def _break(store: Any, orch: Any, req: dict[str, Any], model: Any) -> dict[str, Any]:
    token = rq.begin_breakdown(store, req, actor_id="bob")
    await rq.run_breakdown(store, orch.worktrees, req["requirement_id"], token=token, actor_id="bob", model_factory=lambda _r: model)
    return rq.get_requirement(store, req["requirement_id"]) or {}


def _titles(store: Any, user: str) -> list[str]:
    return [n["title"] for n in store.list_notifications(user, limit=50) if n["kind"] == "requirement"]


def _all_tasks(store: Any) -> list[dict[str, Any]]:
    return store.list_tasks("proj_ag")


# ===== 校验 =====


def test_clean_items_repairs_and_refuses() -> None:
    raw = [
        _item("A", assignee_id="离职的人", depends_on=["A", "没有这个", "B", "B"], priority=9),
        _item("B", title="长" * 300, goal="说明" * 3000, priority=None, assignee_id=None, depends_on=None, plan_first=None),
    ]
    a, b = rq.clean_items(raw, {"alice"}, from_model=True)
    assert (a["assignee_id"], a["depends_on"], a["priority"]) == ("", ["B"], 3)
    assert (len(b["title"]), len(b["goal"]), b["priority"], b["assignee_id"], b["plan_first"]) == (160, 4000, 2, "", False)
    assert [i["key"] for i in rq.in_order([a, b])] == ["B", "A"]
    bad = {
        "绕成了一圈": [_item("A", depends_on=["B"]), _item("B", depends_on=["A"])],
        "重复": [_item("A"), _item("A")],
        "现在是 21 个": [_item(f"T{i}") for i in range(21)],
        "现在是 0 个": [],
        "第 1 个任务的标题至少": [_item("A", title=" ")],
        "第 1 个任务的标题最多": [_item("A", title="长" * 300)],  # 人写的超长要提示，不悄悄截断
    }
    for words, items in bad.items():
        with pytest.raises(ValueError, match=words):
            rq.clean_items(items, {"alice"})


# ===== AI 拆解 =====


async def test_breakdown_gives_model_the_facts_and_saves_plan(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path, daily_budget=500_000)
    store.upsert_user("dave", "dave", "Dave 产品")
    store.set_project_member("proj_ag", "dave", "viewer")
    orch.submit_task(project_id="proj_ag", creator_id="bob", title="已经在做的事", goal="别重复拆", assignee_id="alice")
    req = _new(store, author_id="dave")
    rq.add_comment(store, req, author_id="alice", body="券能叠加吗？")
    seen: dict[str, Any] = {}

    def step(model_input: Any) -> tuple[str, dict[str, Any]]:
        text = model_input if isinstance(model_input, str) else model_input[0]["content"]
        seen.update(json.loads(text))
        return "submit_breakdown", {"items": PLAN}

    model = ScriptedToolModel([step], tokens_per_call=(1000, 200))
    out = await _break(store, orch, rq.get_requirement(store, req["requirement_id"]), model)

    assert (out["status"], out["planning"], out["error"], model.calls) == ("PLANNED", False, "", 1)
    assert [i["key"] for i in out["items"]] == ["T2", "T1"] and out["items"][1]["plan_first"]
    assert seen["需求"]["讨论"] == ["Alice Dev：券能叠加吗？"]
    assert "src/calc.py" in seen["仓库主干"]["文件清单（最多列 500 个）"]
    people = {m["assignee_id"]: m["手上未完成任务数"] for m in seen["成员"]}
    assert people == {"alice": 1, "bob": 0, "erin": 0}  # 只读成员不在名单里
    assert seen["已有未合并的任务"][0]["标题"] == "已经在做的事"
    assert store.get_project("proj_ag")["tokens_used_today"] == 1200
    assert any("已拆成 2 个任务" in t for t in _titles(store, "bob"))


async def test_model_can_fix_a_refused_breakdown(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    loop = [_item("A", depends_on=["B"]), _item("B", depends_on=["A"])]
    told: list[bool] = []

    def again(model_input: Any) -> tuple[str, dict[str, Any]]:
        told.append("绕成了一圈" in str(model_input))
        return "submit_breakdown", {"items": PLAN}

    out = await _break(store, orch, _new(store), ScriptedToolModel([("submit_breakdown", {"items": loop}), again]))
    assert told == [True] and out["status"] == "PLANNED" and len(out["items"]) == 2


async def test_breakdown_failure_is_recorded_and_can_retry(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    req = _new(store)

    def boom(_i: Any) -> Any:
        raise RuntimeError("网关断了")

    out = await _break(store, orch, req, ScriptedToolModel([boom]))
    assert (out["status"], out["planning"], out["items"]) == ("DRAFT", False, []) and "网关断了" in out["error"]
    assert any("拆解失败" in t for t in _titles(store, "bob"))

    out = await _break(store, orch, out, ScriptedToolModel([("submit_breakdown", {"items": []})] * 9))
    assert "没有给出合格的拆解" in out["error"] and "现在是 0 个" in out["error"]

    out = await _break(store, orch, out, ScriptedToolModel([("submit_breakdown", {"items": PLAN})]))
    assert (out["status"], out["error"]) == ("PLANNED", "")


async def test_budget_stops_breakdown_before_and_during(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path, daily_budget=1000)
    # 第一次调用就把当天的额度用完，被退回后不能再调用
    model = ScriptedToolModel([("submit_breakdown", {"items": []})] * 9, tokens_per_call=(900, 200))
    out = await _break(store, orch, _new(store), model)
    assert model.calls == 1 and "硬预算上限" in out["error"] and not out["planning"]
    with pytest.raises(RuntimeError, match="硬预算上限"):
        rq.begin_breakdown(store, out, actor_id="bob")


async def test_only_one_breakdown_and_interrupted_one_can_restart(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    req = _new(store)
    rid = req["requirement_id"]
    old = rq.begin_breakdown(store, req, actor_id="bob")
    live = rq.get_requirement(store, rid)
    assert live["planning"]
    with pytest.raises(OptimisticLockConflictError, match="正在拆解"):
        rq.begin_breakdown(store, req, actor_id="erin")
    for act in (
        lambda: rq.save_items(store, live, actor_id="bob", version=live["version"], items=PLAN),
        lambda: rq.reject(store, live, actor_id="bob", version=live["version"], reason="不做了"),
    ):
        with pytest.raises(OptimisticLockConflictError, match="正在拆解"):
            act()

    # 服务重启：没人收尾，过了时限就能重新发起；旧的那次迟到了也写不进来
    stale = old - rq.STALE_SECONDS - 5
    with store.session() as db:
        db.execute("UPDATE requirements SET planning = ? WHERE requirement_id = ?", (stale, rid))
    view = rq.get_requirement(store, rid)
    assert not view["planning"] and "中断" in view["error"]
    new = rq.begin_breakdown(store, view, actor_id="erin")
    late = ScriptedToolModel([("submit_breakdown", {"items": [_item("旧的")]})])
    await rq.run_breakdown(store, orch.worktrees, rid, token=stale, actor_id="bob", model_factory=lambda _r: late)
    assert rq.get_requirement(store, rid)["planning"] and not rq.get_requirement(store, rid)["items"]
    good = ScriptedToolModel([("submit_breakdown", {"items": PLAN})])
    await rq.run_breakdown(store, orch.worktrees, rid, token=new, actor_id="erin", model_factory=lambda _r: good)
    assert rq.get_requirement(store, rid)["status"] == "PLANNED"


async def test_shutdown_releases_the_requirement(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    req = _new(store)
    token = rq.begin_breakdown(store, req, actor_id="bob")
    slow = ScriptedToolModel([("submit_breakdown", {"items": PLAN})], latency_s=(30, 30))
    run = asyncio.create_task(
        rq.run_breakdown(store, orch.worktrees, req["requirement_id"], token=token, actor_id="bob", model_factory=lambda _r: slow)
    )
    await asyncio.sleep(1)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    out = rq.get_requirement(store, req["requirement_id"])
    assert not out["planning"] and "请重新发起" in out["error"]


# ===== 派发 =====


def test_dispatch_creates_tasks_in_order_and_reports_progress(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    items = [dict(PLAN[0], due_on="2027-01-05"), PLAN[1]]
    req = _saved(store, items, due_on="2027-01-31")
    out = rq.dispatch(store, orch, req, actor_id="bob", version=req["version"])
    assert out["status"] == "DISPATCHED" and out["progress"] == {"total": 2, "merged": 0}
    by_title = {t["title"]: t for t in _all_tasks(store)}
    base, child = by_title["任务 T1"], by_title["任务 T2"]
    # 派给自己的也先停在待开始
    assert {base["status"], child["status"]} == {"ASSIGNED"} and base["assignee_id"] == base["creator_id"] == "bob"
    assert (base["due_on"], child["due_on"]) == ("2027-01-31", "2027-01-05")
    assert base["plan_first"] == 1 and child["priority"] == 1 and child["requirement_id"] == req["requirement_id"]
    with pytest.raises(ValueError, match="前置任务还没合并"):
        orch.start_assigned_task(child["task_id"], user_id="alice")
    assert any("需求已派发" in t for t in _titles(store, "alice"))

    with store.session() as db:
        db.execute("UPDATE agent_tasks SET status = 'SUCCEEDED', merge_result_json = ? WHERE task_id = ?",
                   ('{"merged": true}', base["task_id"]))
    orch.cancel_assigned_task(child["task_id"], user_id="bob")
    listed = rq.list_requirements(store, "proj_ag")[0]
    assert listed == rq.get_requirement(store, req["requirement_id"])
    assert listed["progress"] == {"total": 1, "merged": 1} and len(listed["tasks"]) == 2


def test_double_click_dispatches_once(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    req = _saved(store)

    def go(_n: int) -> str:
        try:
            return rq.dispatch(store, orch, req, actor_id="bob", version=req["version"])["status"]
        except OptimisticLockConflictError:
            return "conflict"

    with ThreadPoolExecutor(4) as pool:
        got = list(pool.map(go, range(4)))
    assert sorted(got) == ["DISPATCHED", "conflict", "conflict", "conflict"]
    assert len(_all_tasks(store)) == 2


@pytest.mark.parametrize("after_insert", [False, True])
def test_failed_dispatch_leaves_nothing_and_can_retry(tmp_path: Path, monkeypatch: Any, after_insert: bool) -> None:
    store, orch, _ = _setup(tmp_path)
    req = _saved(store)
    real, calls = orch.submit_task, []

    def flaky(**kw: Any) -> Any:
        calls.append(kw["title"])
        if len(calls) == 2:
            if after_insert:  # 任务已经写进库，后面的步骤才出错
                real(**kw)
            raise RuntimeError("数据库断了")
        return real(**kw)

    monkeypatch.setattr(orch, "submit_task", flaky)
    with pytest.raises(RuntimeError):
        rq.dispatch(store, orch, req, actor_id="bob", version=req["version"])
    back = rq.get_requirement(store, req["requirement_id"])
    assert (back["status"], back["planning"], back["tasks"]) == ("PLANNED", False, []) and "全部撤回" in back["error"]
    assert {t["status"] for t in _all_tasks(store)} == {"CANCELLED"}

    out = rq.dispatch(store, orch, back, actor_id="bob", version=back["version"])
    assert out["status"] == "DISPATCHED" and out["progress"]["total"] == 2


def test_interrupted_dispatch_is_cleaned_up_on_retry(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    req = _saved(store)
    # 建到一半进程没了：留下一个任务，需求还占着
    orch.submit_task(project_id="proj_ag", creator_id="bob", title="任务 T1", goal="半截任务", hold=True,
                     requirement_id=req["requirement_id"])
    with store.session() as db:
        db.execute("UPDATE requirements SET planning = ?", (int(time.time()) - rq.STALE_SECONDS - 5,))
    out = rq.dispatch(store, orch, req, actor_id="bob", version=req["version"])
    assert out["status"] == "DISPATCHED" and out["progress"]["total"] == 2
    assert sorted(t["status"] for t in _all_tasks(store)) == ["ASSIGNED", "ASSIGNED", "CANCELLED"]


def test_dispatch_needs_assignees_who_are_still_there(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    req = _saved(store, [_item("T1", title="没人做", assignee_id="")])
    with pytest.raises(ValueError, match="没人做"):
        rq.dispatch(store, orch, req, actor_id="bob", version=req["version"])
    req = _saved(store, [_item("T1", title="人走了")])
    store.remove_project_member("proj_ag", "alice")
    with pytest.raises(ValueError, match="人走了"):
        rq.dispatch(store, orch, req, actor_id="bob", version=req["version"])
    assert rq.get_requirement(store, req["requirement_id"])["status"] == "PLANNED" and _all_tasks(store) == []


# ===== HTTP：权限、版本、提醒 =====


def test_http_flow_permissions_and_notifications(tmp_path: Path, monkeypatch: Any) -> None:
    client, h = _bootstrap(tmp_path, "req.db")
    try:
        _clear(client, h)
        pm, lead, dev, other = h["dave_viewer"], h["bob_maintainer"], h["alice_dev"], h["erin_dev"]
        new = {"title": "支持优惠券", "body": "背景：…\n要什么：…\n怎样算完成：…", "due_on": "2027-01-31"}

        # 只读成员（产品经理）能提；项目外的人看不到也提不了
        assert client.post(LIST, json=new).status_code == 401
        client.app.state.store.upsert_user("mallory", "mallory", "外人")
        client.app.state.auth.set_password("mallory", "outsider-pw-1")
        token = client.post("/api/v1/auth/login", json={"username": "mallory", "password": "outsider-pw-1", "token_in_body": True}).json()
        out = {"Authorization": f"Bearer {token['token']}"}
        r = client.post(LIST, headers=pm, json=new)
        assert r.status_code == 200, r.text
        req = r.json()["requirement"]
        url = f"{API}/{req['requirement_id']}"
        assert client.post(LIST, headers=pm, json={**new, "title": "   "}).status_code == 422
        assert "待评审" in _unread(client, lead)["items"][0]["title"] and all(
            n["kind"] != "requirement" for n in _unread(client, dev)["items"]
        )
        for call in (
            client.get(LIST, headers=out), client.get(url, headers=out), client.post(LIST, headers=out, json=new),
            client.post(f"{url}/comments", headers=out, json={"body": "x"}),
        ):
            assert call.status_code == 403
        assert client.get(f"{API}/req_none", headers=pm).status_code == 404

        # 开发者能评论，不能改别人的需求、拆解、派发、拒绝；作者是只读成员时同样不能拆解
        r = client.post(f"{url}/comments", headers=dev, json={"body": "能叠加吗？"})
        assert r.json()["requirement"]["comments"][0]["author_id"] == "alice_dev"
        assert "评论了需求" in _unread(client, pm)["items"][0]["title"]
        edit = {**new, "expected_version": 1}
        item = {"key": "T1", "title": "加优惠券", "goal": "做完并通过测试", "assignee_id": "alice_dev"}
        for who in (dev, pm):
            assert client.post(f"{url}/plan", headers=who).status_code == 403
            assert client.put(f"{url}/plan", headers=who, json={"items": [item], "expected_version": 1}).status_code == 403
            assert client.post(f"{url}/dispatch", headers=who, json={"expected_version": 1}).status_code == 403
            assert client.post(f"{url}/reject", headers=who, json={"reason": "不要", "expected_version": 1}).status_code == 403
        assert client.patch(url, headers=other, json=edit).status_code == 403

        # 不做要写原因；作者改后重新变回待评审，别人不能替他改
        assert client.post(f"{url}/reject", headers=lead, json={"reason": " ", "expected_version": 1}).status_code == 422
        r = client.post(f"{url}/reject", headers=lead, json={"reason": "这个季度不排", "expected_version": 1}).json()["requirement"]
        assert (r["status"], r["reject_reason"], r["error"]) == ("REJECTED", "这个季度不排", "")
        assert _unread(client, pm)["items"][0]["body"] == "这个季度不排"
        assert client.patch(url, headers=lead, json={**edit, "expected_version": 2}).status_code == 403
        assert client.post(f"{url}/plan", headers=lead).status_code == 409
        r = client.patch(url, headers=pm, json={**edit, "body": "缩小范围，只做满减券", "expected_version": 2}).json()["requirement"]
        assert (r["status"], r["reject_reason"], r["version"]) == ("DRAFT", "", 3)

        # AI 拆解：后台跑，页面轮询
        model = ScriptedToolModel([("submit_breakdown", {"items": [item]})])
        monkeypatch.setattr(rq, "default_model_factory", lambda _role: model)
        assert client.post(f"{url}/plan", headers=lead).json()["requirement"]["planning"]
        for _ in range(100):
            r = client.get(url, headers=lead).json()["requirement"]
            if not r["planning"]:
                break
            time.sleep(0.05)
        assert r["status"] == "PLANNED" and r["items"][0]["assignee_id"] == "alice_dev"

        # 作者改了正文：维护者手里的旧版本派不出去，重新确认后才行
        stale = r["version"]
        r = client.patch(url, headers=pm, json={**new, "body": "再改一次范围", "expected_version": stale}).json()["requirement"]
        assert r["status"] == "DRAFT" and len(r["items"]) == 1
        assert client.post(f"{url}/dispatch", headers=lead, json={"expected_version": stale}).status_code == 409
        r = client.put(f"{url}/plan", headers=lead, json={"items": [item], "expected_version": r["version"]}).json()["requirement"]
        r = client.post(f"{url}/dispatch", headers=lead, json={"expected_version": r["version"]})
        assert r.status_code == 200, r.text
        r = r.json()["requirement"]
        assert r["status"] == "DISPATCHED" and r["tasks"][0]["assignee_id"] == "alice_dev" and r["reviewer_id"] == "bob_maintainer"
        assert client.patch(url, headers=pm, json={**edit, "expected_version": r["version"]}).status_code == 409
        assert "已派发" in _unread(client, pm)["items"][0]["title"]
        assert client.get(LIST, headers=pm).json()["requirements"][0]["progress"] == {"total": 1, "merged": 0}

        # 归档后只能看
        client.app.state.store.set_project_archived("proj_relay", True)
        assert client.get(LIST, headers=pm).status_code == 200
        assert client.post(LIST, headers=pm, json=new).status_code == 403
        assert client.post(f"{url}/comments", headers=pm, json={"body": "x"}).status_code == 403
        assert client.post(f"{url}/plan", headers=lead).status_code == 403
    finally:
        client.__exit__(None, None, None)
