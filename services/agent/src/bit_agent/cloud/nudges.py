"""催办：事情卡在谁那里太久了，提醒他一下。

- 自动：每小时看一遍，等了超过一天的提醒该处理的人，同一件事一天最多催一次；
  只在工作日白天发，半夜和周末不打扰；过了截止日的提醒负责人和发起人；
- 手动：在任务或进度页点“催一下”，几小时内不重复催。
卡在谁那里由 progress 按审批规则算，不会去催一个批不了的人。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import os
from typing import Any

from bit_agent.cloud import acceptance, progress
from bit_agent.cloud.notifications import _name
from bit_agent.cloud.rbac import has_permission

WHAT = {
    "question": "回答 Agent 的问题", "approval": "审批补丁", "plan": "看方案", "merge": "合并", "not_started": "开始任务", "failed": "处理失败的任务",
    "verify_failed": "处理没通过的验收", "conflict": "解决合并冲突", "breaks_main": "同步主干并修好测试",
    "reverted": "重新处理被撤回的改动",
}
MANUAL_GAP_HOURS = 4


def _hours() -> float:
    try:
        return float(os.getenv("BITAGENT_NUDGE_HOURS", "24"))
    except ValueError:
        return 24.0


def _last_nudge(store: Any, project_id: str) -> dict[str, str]:
    with store.session() as db:
        rows = db.fetchall(
            "SELECT task_id, MAX(created_at) AS at FROM notifications WHERE project_id = ? AND kind = 'nudge' GROUP BY task_id",
            (project_id,),
        )
    return {r["task_id"]: r["at"] for r in rows}


def _blockers(data: dict[str, Any]) -> list[dict[str, Any]]:
    groups = [*data["requirements"], *([data["others"]] if data["others"] else [])]
    return [b for g in groups for b in g["blockers"]]


def _waited(since: str, now: datetime) -> str:
    minutes = int((now - datetime.fromisoformat(since)).total_seconds() // 60)
    if minutes >= 24 * 60:
        return f"{minutes // (24 * 60)} 天"
    if minutes >= 60:
        return f"{minutes // 60} 小时"
    return f"{minutes} 分钟" if minutes >= 1 else "不到 1 分钟"


def auto(store: Any, *, now: datetime | None = None) -> int:
    """返回发出的提醒条数。"""
    wait = _hours()
    now = now or datetime.now(UTC)
    local = now.astimezone()
    if wait <= 0 or local.weekday() >= 5 or not 9 <= local.hour < 19:
        return 0
    sent = 0
    for p in store.list_all_projects():
        if p.get("archived_at"):
            continue
        pid = p["project_id"]
        last = _last_nudge(store, pid)
        fresh = (now - timedelta(hours=24)).isoformat()
        items = []
        data = progress.build(store, pid, max_blockers=None)
        members = [m for m in store.list_project_members(pid) if not int(m.get("disabled") or 0)]
        here = {m["user_id"] for m in members}
        leads = [m["user_id"] for m in members if has_permission(m["role"], "task:assign")]
        frozen = bool((store.get_project(pid) or {}).get("merge_freeze"))
        for b in _blockers(data):
            if b["kind"] not in WHAT or (frozen and b["kind"] == "merge") or b["since"] > (now - timedelta(hours=wait)).isoformat() or last.get(b["task_id"], "") > fresh:
                continue
            last[b["task_id"]] = now.isoformat()
            items += [
                {"user_id": u, "project_id": pid, "kind": "nudge", "task_id": b["task_id"], "actor_id": "",
                 "title": f"等你{WHAT[b['kind']]}：{b['title']}", "body": f"已经等了 {_waited(b['since'], now)}"}
                # 负责人已经不在项目里：催维护者来改派
                for u in ([x for x in b["waiting_on"] if x in here] or leads)
            ]
        for r in acceptance.waiting(store, pid):
            if r["ready_at"] > (now - timedelta(hours=wait)).isoformat() or _last_req_nudge(store, r["requirement_id"]) > fresh:
                continue
            items += [
                {"user_id": u, "project_id": pid, "kind": "nudge", "ref_id": r["requirement_id"], "actor_id": "",
                 "title": f"等你验收需求：{r['title']}", "body": f"任务都合并了，已经等了 {_waited(r['ready_at'], now)}"}
                for u in acceptance.acceptors(store, r)
            ]
        for t in _overdue(store, pid, local.date()):
            if last.get(t["task_id"], "") > fresh:
                continue
            items += [
                {"user_id": u, "project_id": pid, "kind": "nudge", "task_id": t["task_id"], "actor_id": "",
                 "title": f"已过截止日：{t['title']}", "body": f"截止 {t['due_on']}，还没合并"}
                for u in dict.fromkeys([t["assignee_id"] or t["creator_id"], t["creator_id"]])
            ]
        sent += store.create_notifications(items)
    return sent


def _overdue(store: Any, project_id: str, today: date) -> list[dict[str, Any]]:
    from bit_agent.cloud.task_links import is_merged

    return [
        t for t in store.list_tasks(project_id, light=True)
        if t["due_on"] and t["due_on"] < today.isoformat() and t["status"] != "CANCELLED" and not is_merged(t)
    ]


def _last_req_nudge(store: Any, requirement_id: str) -> str:
    with store.session() as db:
        row = db.fetchone("SELECT MAX(created_at) AS at FROM notifications WHERE kind = 'nudge' AND ref_id = ?", (requirement_id,))
    return str((row or {}).get("at") or "")


def requirement(store: Any, req: dict[str, Any], *, user_id: str) -> list[str]:
    """催一下该验收这个需求的人。"""
    if req["stage"] != "TO_ACCEPT":
        raise ValueError("这个需求现在不在等验收，不用催")
    who = [u for u in acceptance.acceptors(store, req) if u != user_id]
    if not who:
        raise ValueError("现在就等你自己验收")
    now, last = datetime.now(UTC), _last_req_nudge(store, req["requirement_id"])
    if last > (now - timedelta(hours=MANUAL_GAP_HOURS)).isoformat() or store.hit_rate_limit(f"nudge:{req['requirement_id']}", 60):
        raise ValueError(f"刚催过不久，过 {MANUAL_GAP_HOURS} 小时再催")
    store.create_notifications([
        {"user_id": u, "project_id": req["project_id"], "kind": "nudge", "ref_id": req["requirement_id"], "actor_id": user_id,
         "title": f"{_name(store, user_id)} 催你验收需求：{req['title']}", "body": f"已经等了 {_waited(req['ready_at'], now)}"}
        for u in who
    ])
    return who


def manual(store: Any, task: dict[str, Any], *, user_id: str) -> list[str]:
    """催一下这个任务现在卡住的人，返回催了谁。"""
    pid, now = task["project_id"], datetime.now(UTC)
    b = next((x for x in _blockers(progress.build(store, pid, max_blockers=None)) if x["task_id"] == task["task_id"]), None)
    if not b or b["kind"] not in WHAT:
        raise ValueError("这个任务现在没有卡在谁那里，不用催")
    who = [u for u in b["waiting_on"] if u != user_id]
    if not who:
        raise ValueError(f"现在就等你自己{WHAT[b['kind']]}")
    last = _last_nudge(store, pid).get(task["task_id"], "")
    if last > (now - timedelta(hours=MANUAL_GAP_HOURS)).isoformat():
        raise ValueError(f"{_waited(last, now)}前刚催过，过 {MANUAL_GAP_HOURS} 小时再催")
    if store.hit_rate_limit(f"nudge:{task['task_id']}", 60):
        raise ValueError("刚刚有人催过了")  # 连点两下，或两个人同时点
    store.create_notifications([
        {"user_id": u, "project_id": pid, "kind": "nudge", "task_id": task["task_id"], "actor_id": user_id,
         "title": f"{_name(store, user_id)} 催你{WHAT[b['kind']]}：{b['title']}", "body": f"已经等了 {_waited(b['since'], now)}"}
        for u in who
    ])
    return who
