"""进度总览：完成度、风险、卡在谁手里（按审批规则算）、成员负载。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import json
from pathlib import Path
from typing import Any

from bit_agent.cloud import bugs, progress
from test_agent_loop_and_budget import _setup
from tests.test_rbac_worktree_and_relay import _bootstrap, _offline_task

PID = "proj_ag"
TODAY = date.today()


def _day(n: int) -> str:
    return (TODAY + timedelta(days=n)).isoformat()


def _req(store: Any, rid: str, *, due: str = "", status: str = "DISPATCHED", priority: int = 2) -> str:
    now = datetime.now(UTC).isoformat()
    with store.session() as db:
        db.execute("INSERT INTO requirements(requirement_id, project_id, title, body, status, author_id, priority, due_on, "
                   "created_at, updated_at) VALUES (?, ?, ?, '说明', ?, 'bob', ?, ?, ?, ?)",
                   (rid, PID, f"需求{rid}", status, priority, due, now, now))
    return rid


def _task(orch: Any, title: str, **kw: Any) -> str:
    kw = {"creator_id": "bob", "assignee_id": "alice", "hold": True, **kw}
    return orch.submit_task(project_id=PID, title=title, goal="目标说明", **kw)["task_id"]


def _set(store: Any, tid: str, status: str, *, merge: dict[str, Any] | None = None, error: str = "", event: bool = False) -> None:
    with store.session() as db:
        db.execute("UPDATE agent_tasks SET status = ?, merge_result_json = ?, error_message = ? WHERE task_id = ?",
                   (status, json.dumps(merge or {}), error, tid))
    if event:
        store.append_task_event(tid, event_type="BRANCH_MERGED", actor_id="bob", payload={})


def _approval(store: Any, tid: str, path: str = "src/calc.py", **kw: Any) -> str:
    _set(store, tid, "WAITING_APPROVAL")
    return store.create_patch_approval({"task_id": tid, "project_id": PID, "proposer_id": "alice",
                                        "patched_files": {path: "x"}, "original_files": {path: "y"}, **kw})["approval_id"]


def _group(data: dict[str, Any], rid: str) -> dict[str, Any]:
    return next(g for g in data["requirements"] if g["requirement_id"] == rid)


def test_empty_project(tmp_path: Path) -> None:
    store, _, _ = _setup(tmp_path)
    data = progress.build(store, PID)
    assert data["requirements"] == [] and data["others"] is None and data["bugs"] == []
    assert data["summary"]["open_tasks"] == 0 and {m["user_id"] for m in data["members"]} == {"alice", "bob", "erin"}


def test_percent_ignores_closed_and_does_not_count_reverted(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    _req(store, "r1")
    _req(store, "draft", status="DRAFT")
    a, b, c, d = (_task(orch, f"任务{i}", requirement_id="r1") for i in range(4))
    _set(store, a, "SUCCEEDED", merge={"merged": True}, event=True)
    _set(store, b, "SUCCEEDED", merge={"merged": True, "reverted": {"by": "bob", "at": "2026-01-01T00:00:00+00:00"}}, event=True)
    _set(store, c, "CANCELLED")
    loose = _task(orch, "不属于需求")
    data = progress.build(store, PID)
    g = _group(data, "r1")
    assert [x["requirement_id"] for x in data["requirements"]] == ["r1"]
    assert (g["total"], g["merged"], g["percent"], g["blocker_total"]) == (3, 1, 33, 2)
    assert [(x["kind"], x["task_id"]) for x in g["blockers"]] == [("reverted", b), ("not_started", d)]
    assert data["others"]["total"] == 1 and data["others"]["blockers"][0]["task_id"] == loose
    assert (data["summary"]["open_tasks"], data["summary"]["merged_this_week"]) == (3, 1)


def test_merged_last_week_is_not_this_week(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    a = _task(orch, "上周合并的")
    _set(store, a, "SUCCEEDED", merge={"merged": True}, event=True)
    with store.session() as db:
        db.execute("UPDATE task_events SET created_at = '2026-01-06T12:00:00+00:00' WHERE task_id = ?", (a,))
    assert progress.build(store, PID)["summary"]["merged_this_week"] == 0
    # 以那一周的某天来看就算本周
    assert progress.build(store, PID, today=date(2026, 1, 7))["summary"]["merged_this_week"] == 1


def test_risk_levels(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    for rid, due in [("late", _day(-1)), ("today", _day(0)), ("soon", _day(3)), ("far", _day(4)), ("bad", ""), ("done", _day(-9)), ("inner", "")]:
        _req(store, rid, due=due)
        t = _task(orch, f"任务{rid}", requirement_id=rid, due_on=_day(-2) if rid == "inner" else "")
        if rid == "bad":
            _set(store, t, "FAILED", error="验收未通过：新增失败：a")
        if rid == "done":
            _set(store, t, "SUCCEEDED", merge={"merged": True})
    data = progress.build(store, PID)
    assert {g["requirement_id"]: g["risk"] for g in data["requirements"]} == {
        "late": "overdue", "today": "soon", "soon": "soon", "far": "ok", "bad": "failed", "done": "done", "inner": "overdue"}
    assert data["requirements"][0]["risk"] == "overdue" and data["requirements"][-1]["risk"] == "done"
    assert _group(data, "bad")["blockers"][0]["kind"] == "verify_failed"
    assert data["summary"]["overdue"] == 1
    alice = next(m for m in data["members"] if m["user_id"] == "alice")
    assert (alice["open_tasks"], alice["overdue"]) == (6, 1)


def test_waiting_on_follows_approval_rules(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    store.upsert_user("dan", "dan", "Dan")
    store.set_project_member(PID, "dan", "developer")
    store.create_approval_rule(PID, pattern="src/pay/", approver_ids=["dan", "erin"], required_approvals=2, created_by="bob")
    plain, pay, mine = _task(orch, "普通改动"), _task(orch, "支付改动"), _task(orch, "维护者自己做的", assignee_id="erin", creator_id="erin")
    _approval(store, plain)
    ap = _approval(store, pay, "src/pay/a.py")
    _approval(store, mine, proposer_id="erin")

    def waiting() -> dict[str, tuple[str, set[str]]]:
        return {b["task_id"]: (b["kind"], set(b["waiting_on"])) for b in progress.build(store, PID)["others"]["blockers"]}

    # 没有命中规则：任意维护者，但不含干活的人；命中规则：只等指定的人，不含别的维护者
    assert waiting() == {plain: ("approval", {"bob", "erin"}), pay: ("approval", {"dan", "erin"}), mine: ("approval", {"bob"})}
    store.record_approval_vote(ap, reviewer_id="dan", decision="APPROVED")
    assert waiting()[pay] == ("approval", {"erin"})
    data = progress.build(store, PID)
    assert {m["user_id"]: m["to_review"] for m in data["members"]} == {"alice": 0, "bob": 2, "erin": 2, "dan": 0}
    assert data["summary"]["pending_review"] == 3
    # 指定的审批人离开项目：没人能审，要直说
    store.remove_project_member(PID, "erin")
    assert waiting()[pay] == ("no_reviewer", set())


def test_changed_existing_test_still_needs_a_maintainer(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    store.upsert_user("dan", "dan", "Dan")
    store.set_project_member(PID, "dan", "developer")
    store.create_approval_rule(PID, pattern="tests/", approver_ids=["dan"], required_approvals=1, created_by="bob")
    ap = _approval(store, _task(orch, "改测试"), "tests/test_calc.py")
    store.record_approval_vote(ap, reviewer_id="dan", decision="APPROVED")
    b = progress.build(store, PID)["others"]["blockers"][0]
    # 指定审批人批了，还差“改了已有测试”这一条：等任意一位维护者
    assert b["kind"] == "approval" and set(b["waiting_on"]) == {"bob", "erin"}


def test_dependencies_plans_and_merge_queue(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    first = _task(orch, "先做的")
    second = _task(orch, "后做的", depends_on=[first])
    data = progress.build(store, PID)
    kinds = {b["task_id"]: b for b in data["others"]["blockers"]}
    assert kinds[first]["kind"] == "not_started" and kinds[first]["waiting_on"] == ["alice"]
    assert kinds[second]["kind"] == "waiting_dep" and kinds[second]["detail"] == "先做的" and data["summary"]["blocked"] == 1

    # 前置合并后从合并那一刻开始算等待时间
    with store.session() as db:
        db.execute("UPDATE task_events SET created_at = '2026-01-01T00:00:00+00:00' WHERE task_id = ?", (second,))
    _set(store, first, "SUCCEEDED", merge={"merged": True}, event=True)
    b = progress.build(store, PID)["others"]["blockers"][0]
    assert b["task_id"] == second and b["kind"] == "not_started" and b["since"] > "2026-02"

    _set(store, second, "PLAN_REVIEW")
    b = progress.build(store, PID)["others"]["blockers"][0]
    assert b["kind"] == "plan" and set(b["waiting_on"]) == {"bob", "erin"}
    _set(store, second, "SUCCEEDED")
    b = progress.build(store, PID)["others"]["blockers"][0]
    assert b["kind"] == "merge" and set(b["waiting_on"]) == {"bob", "erin"}
    _set(store, second, "SUCCEEDED", merge={"merged": False, "has_conflicts": True})
    assert progress.build(store, PID)["others"]["blockers"][0]["kind"] == "conflict"
    _set(store, second, "RUNNING")
    assert progress.build(store, PID)["others"]["blockers"] == []


def test_at_most_three_blockers_worst_first(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    ids = [_task(orch, f"任务{i}") for i in range(5)]
    _set(store, ids[4], "FAILED", error="模型出错")
    g = progress.build(store, PID)["others"]
    assert [b["task_id"] for b in g["blockers"]] == [ids[4], ids[0], ids[1]] and g["blocker_total"] == 5


def test_people_who_left_with_open_work_are_listed(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    _task(orch, "没人管的")
    store.remove_project_member(PID, "alice")
    alice = next(m for m in progress.build(store, PID)["members"] if m["user_id"] == "alice")
    assert alice == {"user_id": "alice", "open_tasks": 1, "to_review": 0, "overdue": 0, "active": False}


def test_open_bugs_by_severity(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    t = _task(orch, "已上线")
    _set(store, t, "SUCCEEDED", merge={"merged": True})
    for title, sev in [("小问题", "minor"), ("大问题", "blocker")]:
        bugs.open_bug(orch, store.get_task(t), reporter_id="erin", title=title, detail="现象说明", severity=sev)
    data = progress.build(store, PID)
    assert data["summary"]["open_bugs"] == 2
    assert data["summary"]["bugs_by_severity"] == {"blocker": 1, "major": 0, "normal": 0, "minor": 1}
    assert [b["title"] for b in data["bugs"]] == ["大问题", "小问题"]


def test_query_count_does_not_grow_with_tasks(tmp_path: Path, monkeypatch: Any) -> None:
    store, orch, _ = _setup(tmp_path)
    count = 0
    real = type(store).session

    def counting(self: Any) -> Any:
        nonlocal count
        count += 1
        return real(self)

    def measure() -> int:
        nonlocal count
        with monkeypatch.context() as m:
            m.setattr(type(store), "session", counting)
            count = 0
            progress.build(store, PID)
        return count

    _approval(store, _task(orch, "任务0"))
    before = measure()
    for i in range(1, 8):
        _approval(store, _task(orch, f"任务{i}"))
    assert measure() == before


def test_http_visible_to_every_member_only(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "progress.db")
    try:
        _offline_task(client, h["alice_dev"], "真实补丁")
        r = client.get("/api/v1/projects/proj_relay/progress", headers=h["dave_viewer"])
        assert r.status_code == 200, r.text
        data = r.json()
        b = data["others"]["blockers"][0]
        assert b["kind"] == "approval" and set(b["waiting_on"]) == {"bob_maintainer", "carol_owner"}
        assert "dave_viewer" not in {m["user_id"] for m in data["members"]}
        client.app.state.store.remove_project_member("proj_relay", "dave_viewer")
        assert client.get("/api/v1/projects/proj_relay/progress", headers=h["dave_viewer"]).status_code == 403
        assert client.get("/api/v1/projects/proj_relay/progress").status_code == 401
    finally:
        client.__exit__(None, None, None)
