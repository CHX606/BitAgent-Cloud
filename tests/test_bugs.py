"""缺陷单：提缺陷自动派回原负责人，合并后待验证，通过关闭、不通过再派修；修复没了也不会卡死。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from typing import Any

import pytest

from bit_agent.cloud import bugs
from test_agent_loop_and_budget import _setup
from tests.test_rbac_worktree_and_relay import _bootstrap

PID = "proj_relay"


def _merged(store: Any, task_id: str, **extra: Any) -> dict[str, Any]:
    """把任务直接改成“已合并”（不走真的验收），并像编排器那样通知缺陷单。"""
    with store.session() as db:
        db.execute("UPDATE agent_tasks SET status = 'SUCCEEDED', merge_result_json = ? WHERE task_id = ?",
                   (json.dumps({"merged": True, **extra}), task_id))
    task = store.get_task(task_id)
    (bugs.on_reverted if extra.get("reverted") else bugs.on_merged)(store, task)
    return task


def _source(app: Any, *, doer: str = "alice_dev", creator: str = "bob_maintainer", pid: str = PID) -> str:
    t = app.state.orchestrator.submit_task(project_id=pid, creator_id=creator, assignee_id=doer, title="优惠券封顶",
                                           goal="负数截断为 0", hold=True, requirement_id="req_1")
    return _merged(app.state.store, t["task_id"])["task_id"]


def _report(client: Any, headers: Any, tid: str, **kw: Any) -> Any:
    return client.post(f"/api/v1/tasks/{tid}/bugs", headers=headers, json={
        "title": "金额变成负数", "detail": "满 100 减 200 时显示 -100；应该显示 0", "severity": "major", **kw})


def _events(store: Any, tid: str) -> list[tuple[str, dict[str, Any]]]:
    return [(e["event_type"], e["payload"]) for e in store.list_task_events(tid) if e["event_type"].startswith("BUG_")]


def test_report_fix_verify_reopen_and_close(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "bugs.db")
    try:
        app, store = client.app, client.app.state.store
        tid = _source(app)
        assert _report(client, h["dave_viewer"], tid).status_code == 403
        assert _report(client, h["erin_dev"], tid, title="  ").status_code == 422
        r = _report(client, h["erin_dev"], tid)
        assert r.status_code == 200, r.text
        bug = r.json()["bug"]
        assert (bug["status"], bug["reporter_id"], bug["can_manage"], bug["can_refix"]) == ("OPEN", "erin_dev", True, False)
        # 同一个问题重复提交只留一张单
        assert _report(client, h["erin_dev"], tid).status_code == 409

        fix = store.get_task(bug["fix_task_id"])
        assert (fix["creator_id"], fix["assignee_id"], fix["status"], fix["kind"], fix["priority"], fix["requirement_id"]) == (
            "erin_dev", "alice_dev", "ASSIGNED", "bug", 1, "req_1")
        assert all(s in fix["goal"] for s in ("优惠券封顶", tid, "满 100 减 200", "先写一个能复现"))
        assert store.list_notifications("alice_dev")[0]["kind"] == "assigned"
        assert [k for k, _ in _events(store, tid)] == ["BUG_OPENED"]

        # 成员都能看，外人看不到；修复任务上能看出修的是哪个
        seen = client.get(f"/api/v1/tasks/{tid}/bugs", headers=h["dave_viewer"]).json()
        assert [b["bug_id"] for b in seen["bugs"]] == [bug["bug_id"]] and seen["fix_for"] is None
        assert not seen["bugs"][0]["can_manage"]
        mine = client.get(f"/api/v1/tasks/{fix['task_id']}/bugs", headers=h["alice_dev"]).json()
        assert mine["bugs"] == [] and mine["fix_for"]["task_id"] == tid

        url = f"/api/v1/bugs/{bug['bug_id']}"
        # 修复还没合并：不能验证，也不能重复派修或关闭
        assert client.post(f"{url}/verify", headers=h["erin_dev"], json={"passed": True}).status_code == 409
        assert client.post(f"{url}/refix", headers=h["erin_dev"], json={}).status_code == 409
        assert client.post(f"{url}/close", headers=h["erin_dev"], json={"note": "算了"}).status_code == 409

        _merged(store, fix["task_id"])
        note = store.list_notifications("erin_dev")[0]
        assert note["kind"] == "bug" and "等你验证" in note["title"]
        # 不是提单人的开发者不能验证
        assert client.post(f"{url}/verify", headers=h["alice_dev"], json={"passed": True}).status_code == 403
        assert client.post(f"{url}/verify", headers=h["erin_dev"], json={"passed": False}).status_code == 400
        r = client.post(f"{url}/verify", headers=h["erin_dev"], json={"passed": False, "note": "满减叠加时还是负数"})
        assert r.status_code == 200, r.text
        again = r.json()["bug"]
        assert (again["status"], again["reopen_count"]) == ("OPEN", 1) and again["fix_task_id"] != fix["task_id"]
        fix2 = store.get_task(again["fix_task_id"])
        assert fix2["assignee_id"] == "alice_dev" and "满减叠加时还是负数" in fix2["goal"] and fix["task_id"] in fix2["goal"]
        assert client.post(f"{url}/verify", headers=h["erin_dev"], json={"passed": False, "note": "再来"}).status_code == 409
        # 换了新修复任务后，旧的那个仍然找得到它修的缺陷
        old = client.get(f"/api/v1/tasks/{fix['task_id']}/bugs", headers=h["alice_dev"]).json()
        assert old["fix_for"]["bug_id"] == bug["bug_id"]

        _merged(store, fix2["task_id"])
        r = client.post(f"{url}/verify", headers=h["bob_maintainer"], json={"passed": True, "note": "测过了"})
        assert r.json()["bug"]["status"] == "CLOSED" and r.json()["bug"]["close_note"] == "测过了"
        assert client.post(f"{url}/verify", headers=h["bob_maintainer"], json={"passed": True}).status_code == 409
        evs = _events(store, tid)
        assert [k for k, _ in evs] == ["BUG_OPENED", "BUG_REOPENED", "BUG_CLOSED"]
        assert all(p["title"] == "金额变成负数" and p["bug_id"] == bug["bug_id"] for _, p in evs)

        listing = f"/api/v1/projects/{PID}/bugs"
        assert len(client.get(listing, headers=h["dave_viewer"]).json()["bugs"]) == 1
        assert client.get(f"{listing}?status=UNCLOSED", headers=h["dave_viewer"]).json()["bugs"] == []
        assert client.get(f"{listing}?status=xx", headers=h["dave_viewer"]).status_code == 422
    finally:
        client.__exit__(None, None, None)


def test_outsiders_cannot_touch_bugs(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "bugs_out.db")
    try:
        store = client.app.state.store
        tid = _source(client.app)
        bug = _report(client, h["erin_dev"], tid).json()["bug"]
        store.remove_project_member(PID, "erin_dev")
        store.upsert_project(project_id="proj_other", name="别的项目", repo_path=store.get_project(PID)["repo_path"])
        store.set_project_member("proj_other", "erin_dev", "owner")
        # 别的项目的所有者（也是原来的提单人）按编号也碰不到
        assert client.get(f"/api/v1/projects/{PID}/bugs", headers=h["erin_dev"]).status_code == 403
        assert client.get(f"/api/v1/tasks/{tid}/bugs", headers=h["erin_dev"]).status_code == 403
        assert _report(client, h["erin_dev"], tid, title="别的").status_code == 403
        for action, body in [("verify", {"passed": True}), ("refix", {}), ("close", {"note": "x"})]:
            assert client.post(f"/api/v1/bugs/{bug['bug_id']}/{action}", headers=h["erin_dev"], json=body).status_code == 404
        # 提单人走了：修好后改为提醒维护者来验证
        _merged(store, bug["fix_task_id"])
        assert "等你验证" in store.list_notifications("bob_maintainer")[0]["title"]
        # 归档后不能再改
        store.set_project_archived(PID, True)
        assert client.post(f"/api/v1/bugs/{bug['bug_id']}/verify", headers=h["bob_maintainer"], json={"passed": True}).status_code == 403
        assert client.get(f"/api/v1/projects/{PID}/bugs", headers=h["bob_maintainer"]).status_code == 200
    finally:
        client.__exit__(None, None, None)


def test_withdrawn_or_reverted_fix_does_not_leave_the_bug_stuck(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "bugs_stuck.db")
    try:
        store = client.app.state.store
        tid = _source(client.app)
        # 自己负责的任务自己也能提
        bug = _report(client, h["alice_dev"], tid).json()["bug"]
        url = f"/api/v1/bugs/{bug['bug_id']}"
        assert store.get_task(bug["fix_task_id"])["assignee_id"] == "alice_dev"
        assert client.post(f"/api/v1/tasks/{bug['fix_task_id']}/cancel", headers=h["alice_dev"], json={}).status_code == 200
        assert client.get(f"/api/v1/tasks/{tid}/bugs", headers=h["alice_dev"]).json()["bugs"][0]["can_refix"]
        assert client.post(f"{url}/refix", headers=h["erin_dev"], json={}).status_code == 403
        b2 = client.post(f"{url}/refix", headers=h["alice_dev"], json={"note": "还是要修"}).json()["bug"]
        assert b2["fix_task_id"] != bug["fix_task_id"] and b2["reopen_count"] == 0
        assert "还是要修" in store.get_task(b2["fix_task_id"])["goal"]

        # 验证关闭以后修复又被撤回：缺陷重新变成待修
        _merged(store, b2["fix_task_id"])
        assert client.post(f"{url}/verify", headers=h["alice_dev"], json={"passed": True}).status_code == 200
        _merged(store, b2["fix_task_id"], reverted={"by": "bob_maintainer", "reason": "拖慢了结算", "commit": "x", "at": ""})
        now = client.get(f"/api/v1/tasks/{tid}/bugs", headers=h["alice_dev"]).json()["bugs"][0]
        assert (now["status"], now["can_refix"], now["close_note"], now["closed_at"]) == ("OPEN", True, "", "")
        assert "重新派修" in store.list_notifications("alice_dev")[0]["title"]
        assert _events(store, tid)[-1][1]["reason"] == "reverted"

        assert client.post(f"{url}/close", headers=h["alice_dev"], json={}).status_code == 400
        done = client.post(f"{url}/close", headers=h["bob_maintainer"], json={"note": "活动已下线"}).json()["bug"]
        assert (done["status"], done["close_note"]) == ("CLOSED", "活动已下线")
        assert _events(store, tid)[-1] == ("BUG_CLOSED", {"title": bug["title"], "bug_id": bug["bug_id"], "note": "活动已下线", "fixed": False})
        assert client.post(f"{url}/refix", headers=h["bob_maintainer"], json={}).status_code == 409
    finally:
        client.__exit__(None, None, None)


def _direct(tmp_path: Path) -> tuple[Any, Any, dict[str, Any]]:
    store, orch, _ = _setup(tmp_path)
    t = orch.submit_task(project_id="proj_ag", creator_id="bob", assignee_id="alice", title="优惠券封顶", goal="负数截断为 0")
    return store, orch, _merged(store, t["task_id"])


def _open(orch: Any, task: dict[str, Any], who: str = "erin", **kw: Any) -> dict[str, Any]:
    return bugs.open_bug(orch, task, reporter_id=who, **{"title": "金额为负", "detail": "应为 0", "severity": "normal", **kw})


def test_assignee_falls_back_to_creator_then_owner(tmp_path: Path) -> None:
    store, orch, task = _direct(tmp_path)
    store.set_project_member("proj_ag", "alice", "viewer")
    a = _open(orch, task, severity="blocker")
    assert store.get_task(a["fix_task_id"])["assignee_id"] == "bob" and store.get_task(a["fix_task_id"])["priority"] == 0
    store.remove_project_member("proj_ag", "bob")
    with pytest.raises(ValueError, match="没有可以派修的人"):
        _open(orch, task, title="第二个")
    store.upsert_user("carol", "carol", "Carol")
    store.set_project_member("proj_ag", "carol", "owner")
    b = _open(orch, task, title="第二个", severity="minor")
    assert store.get_task(b["fix_task_id"])["assignee_id"] == "carol" and store.get_task(b["fix_task_id"])["priority"] == 3


def test_only_merged_tasks_accept_bugs(tmp_path: Path) -> None:
    store, orch, task = _direct(tmp_path)
    fresh = orch.submit_task(project_id="proj_ag", creator_id="bob", assignee_id="alice", title="没合并", goal="目标说明")
    for t in (fresh, _merged(store, task["task_id"], reverted={"by": "bob"})):
        with pytest.raises(ValueError, match="已合并"):
            _open(orch, t)


def test_failed_task_creation_restores_the_bug(tmp_path: Path, monkeypatch: Any) -> None:
    store, orch, task = _direct(tmp_path)
    real = orch.submit_task

    def boom(**_: Any) -> Any:
        raise RuntimeError("数据库忙")

    monkeypatch.setattr(orch, "submit_task", boom)
    with pytest.raises(RuntimeError):
        _open(orch, task)
    assert bugs.list_bugs(store, "proj_ag") == []

    monkeypatch.setattr(orch, "submit_task", real)
    bug = _open(orch, task)
    _merged(store, bug["fix_task_id"])
    monkeypatch.setattr(orch, "submit_task", boom)
    with pytest.raises(RuntimeError):
        bugs.verify(orch, bug["bug_id"], user_id="erin", passed=False, note="还有问题")
    back = bugs.get_bug(store, bug["bug_id"])
    assert (back["status"], back["fix_task_id"], back["reopen_count"]) == ("TO_VERIFY", bug["fix_task_id"], 0)
    monkeypatch.setattr(orch, "submit_task", real)
    assert bugs.verify(orch, bug["bug_id"], user_id="erin", passed=False, note="还有问题")["reopen_count"] == 1


def test_concurrent_clicks_create_one_fix_task(tmp_path: Path) -> None:
    store, orch, task = _direct(tmp_path)

    def attempt(run: Any) -> bool:
        try:
            run()
            return True
        except bugs.BugConflictError:
            return False

    def race(run: Any) -> int:
        with ThreadPoolExecutor(6) as ex:
            return sum(ex.map(lambda _: attempt(run), range(6)))

    assert race(lambda: _open(orch, task)) == 1
    bug = bugs.list_bugs(store, "proj_ag")[0]
    _merged(store, bug["fix_task_id"])
    assert race(lambda: bugs.verify(orch, bug["bug_id"], user_id="erin", passed=False, note="还有问题")) == 1
    bug = bugs.get_bug(store, bug["bug_id"])
    orch.cancel_assigned_task(bug["fix_task_id"], user_id="erin")
    assert race(lambda: bugs.refix(orch, bug["bug_id"], user_id="erin", note="")) == 1
    assert sum(t["kind"] == "bug" for t in store.list_tasks("proj_ag")) == 3


def test_missed_merge_callback_and_half_created_fix_recover(tmp_path: Path) -> None:
    store, orch, task = _direct(tmp_path)
    bug = _open(orch, task)
    with store.session() as db:  # 合并了，但回调没跑到
        db.execute("UPDATE agent_tasks SET status = 'SUCCEEDED', merge_result_json = ? WHERE task_id = ?",
                   (json.dumps({"merged": True}), bug["fix_task_id"]))
    assert bugs.get_bug(store, bug["bug_id"])["status"] == "TO_VERIFY"
    assert bugs.verify(orch, bug["bug_id"], user_id="erin", passed=True, note="")["status"] == "CLOSED"

    b2 = _open(orch, task, title="另一个")
    with store.session() as db:  # 刚占住缺陷单、任务还没建出来时进程挂了
        db.execute("UPDATE bugs SET fix_task_id = 'task_gone' WHERE bug_id = ?", (b2["bug_id"],))
    with pytest.raises(bugs.BugConflictError, match="正在建"):
        bugs.refix(orch, b2["bug_id"], user_id="erin", note="")
    with store.session() as db:
        db.execute("UPDATE bugs SET updated_at = '2026-01-01T00:00:00+00:00' WHERE bug_id = ?", (b2["bug_id"],))
    assert bugs.refix(orch, b2["bug_id"], user_id="erin", note="")["fix_task"]["status"] == "ASSIGNED"


def test_goal_always_fits_and_keeps_the_instructions(tmp_path: Path) -> None:
    store, orch, task = _direct(tmp_path)
    bug = _open(orch, task, title="长" * 120, detail="现" * 2000)
    for _ in range(4):
        _merged(store, bug["fix_task_id"])
        bug = bugs.verify(orch, bug["bug_id"], user_id="erin", passed=False, note="没" * 800)
    fix = store.get_task(bug["fix_task_id"])
    assert len(fix["goal"]) <= 4000 and len(fix["title"]) <= 160
    assert "先写一个能复现" in fix["goal"] and "没没没" in fix["goal"] and "之前的修复经过" in fix["goal"]
