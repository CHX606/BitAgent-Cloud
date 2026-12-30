"""需求验收：任务都合并了不等于需求做好了，要由提需求的人对照当初写的要求看一遍。

- 需求下没关闭的任务全部合并后，自动变成“待验收”（ready_at 有值），提醒提需求的人；他不在项目里了就找维护者；
- 通过：记下谁、什么时候验收的（accepted_by / accepted_at），需求才算完成；
- 不通过：写清哪里不对，自动派出一个修改任务，合并后再回到“待验收”；
- 验收过的需求，又有任务的改动从主干撤回：之前的验收作废，重新来。

合并、撤回、关闭、新增任务之后都调用 refresh，由它统一判断现在该不该待验收，不靠各处自己改状态。
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
import logging
import secrets
from typing import Any

from bit_agent.cloud import task_links
from bit_agent.cloud.db import OptimisticLockConflictError
from bit_agent.cloud.notifications import _name
from bit_agent.cloud.rbac import has_permission

log = logging.getLogger(__name__)
GOAL_MAX = 4000


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _all_merged(db: Any, requirement_id: str) -> bool:
    rows = db.fetchall(
        "SELECT merge_result_json FROM agent_tasks WHERE requirement_id = ? AND status <> 'CANCELLED'", (requirement_id,)
    )
    return bool(rows) and all(task_links.is_merged({"merge_result": json.loads(r["merge_result_json"] or "{}")}) for r in rows)


def _active(store: Any, project_id: str) -> dict[str, str]:
    return {m["user_id"]: m["role"] for m in store.list_project_members(project_id) if not int(m.get("disabled") or 0)}


def acceptors(store: Any, req: dict[str, Any], roles: dict[str, str] | None = None) -> list[str]:
    """该由谁验收：提需求的人；他已经不在项目里就由维护者代劳，不会卡住。"""
    roles = _active(store, req["project_id"]) if roles is None else roles
    if req["author_id"] in roles:
        return [req["author_id"]]
    return [u for u, r in roles.items() if has_permission(r, "task:assign")]


def can_accept(req: dict[str, Any], *, user_id: str, role: str | None) -> bool:
    return req["author_id"] == user_id or has_permission(role, "task:assign")


def refresh(store: Any, requirement_id: str) -> None:
    """按任务现在的状态重新判断：该待验收就待验收并提醒，不该了就收回。"""
    if not requirement_id:
        return
    with store.session() as db:
        db.lock(f"requirement:{requirement_id}")  # 最后两个任务同时合并时，只提醒一次
        req = db.fetchone("SELECT * FROM requirements WHERE requirement_id = ?", (requirement_id,))
        if not req or req["status"] != "DISPATCHED" or req["accepted_at"]:
            return
        ready = _all_merged(db, requirement_id)
        if ready == bool(req["ready_at"]):
            return
        db.execute("UPDATE requirements SET ready_at = ?, version = version + 1 WHERE requirement_id = ?",
                   (_now() if ready else "", requirement_id))
    if ready:
        _notify(store, req, acceptors(store, req), actor_id="", title=f"需求做完了，等你验收：{req['title']}",
                body="任务已全部合并。对照当初写的要求看一遍，没问题就通过，不对就写下来让人改。")


def moved(store: Any, task: dict[str, Any]) -> None:
    """任务合并、关闭或新增之后调用。失败只记日志，不能影响任务本身。"""
    try:
        refresh(store, str(task.get("requirement_id") or ""))
    except Exception:  # noqa: BLE001
        log.exception("更新需求的验收状态失败：%s", task.get("requirement_id"))


def on_reverted(store: Any, task: dict[str, Any]) -> None:
    """已经合并的改动又从主干撤回：需求不再完整，之前的验收作废。"""
    rid = str(task.get("requirement_id") or "")
    if not rid:
        return
    with store.session() as db:
        db.lock(f"requirement:{rid}")
        req = db.fetchone("SELECT * FROM requirements WHERE requirement_id = ?", (rid,))
        if not req or not (req["accepted_at"] or req["ready_at"]):
            return
        db.execute(
            "UPDATE requirements SET accepted_at = '', accepted_by = '', ready_at = '', version = version + 1 WHERE requirement_id = ?",
            (rid,),
        )
        if req["accepted_at"]:
            _comment(db, rid, str(((task.get("merge_result") or {}).get("reverted") or {}).get("by") or req["author_id"]),
                     f"任务「{task.get('title')}」的改动被撤回，之前的验收作废，改好后要重新验收")
    if req["accepted_at"]:
        _notify(store, req, acceptors(store, req), actor_id="", title=f"需求要重新验收：{req['title']}",
                body=f"任务「{task.get('title')}」的改动从主干撤回了")


def _comment(db: Any, requirement_id: str, author_id: str, body: str) -> None:
    db.execute(
        "INSERT INTO requirement_comments(comment_id, requirement_id, author_id, body, created_at) VALUES (?, ?, ?, ?, ?)",
        (f"rc_{secrets.token_hex(5)}", requirement_id, author_id, body, _now()),
    )


def _notify(store: Any, req: dict[str, Any], people: list[str], *, actor_id: str, title: str, body: str) -> None:
    store.create_notifications([
        {"user_id": u, "project_id": req["project_id"], "kind": "requirement", "actor_id": actor_id,
         "ref_id": req["requirement_id"], "title": title, "body": body[:200]}
        for u in dict.fromkeys(people) if u and u != actor_id
    ])


def _claim(db: Any, req: dict[str, Any], version: int) -> dict[str, Any]:
    """两个人同时点，或者看的时候情况已经变了：只有看到最新样子的那个人能做决定。"""
    db.lock(f"requirement:{req['requirement_id']}")
    row = db.fetchone("SELECT * FROM requirements WHERE requirement_id = ?", (req["requirement_id"],))
    if not row or row["accepted_at"]:
        raise OptimisticLockConflictError("这个需求已经验收过了")
    if not row["ready_at"]:
        raise OptimisticLockConflictError("还有任务没合并，现在不能验收")
    if int(row["version"]) != version:
        raise OptimisticLockConflictError("需求刚刚有变化，请看过最新内容再决定")
    return row


def _doers(store: Any, requirement_id: str) -> list[str]:
    with store.session() as db:
        rows = db.fetchall(
            "SELECT assignee_id, creator_id FROM agent_tasks WHERE requirement_id = ? AND status <> 'CANCELLED' ORDER BY created_at DESC",
            (requirement_id,),
        )
    return list(dict.fromkeys(r["assignee_id"] or r["creator_id"] for r in rows))


def accept(store: Any, req: dict[str, Any], *, actor_id: str, version: int, note: str = "") -> None:
    rid, now = req["requirement_id"], _now()
    with store.session() as db:
        _claim(db, req, version)
        db.execute(
            "UPDATE requirements SET accepted_by = ?, accepted_at = ?, version = version + 1, updated_at = ? WHERE requirement_id = ?",
            (actor_id, now, now, rid),
        )
        _comment(db, rid, actor_id, "验收通过" + (f"：{note}" if note else ""))
    _notify(store, req, [req["author_id"], req["reviewer_id"], *_doers(store, rid)], actor_id=actor_id,
            title=f"需求验收通过：{req['title']}", body=f"{_name(store, actor_id)} 验收{('：' + note) if note else ''}")


def send_back(
    store: Any, orchestrator: Any, req: dict[str, Any], *, actor_id: str, version: int, reason: str, assignee_id: str = ""
) -> None:
    """验收不通过：派一个修改任务出去，合并后自动回到待验收。"""
    rid, pid = req["requirement_id"], req["project_id"]
    roles = _active(store, pid)
    devs = [u for u, r in roles.items() if has_permission(r, "task:create")]
    if assignee_id and assignee_id not in devs:
        raise ValueError("选的人不在项目里，或没有开发权限")
    who = assignee_id or next((u for u in _doers(store, rid) if u in devs), "")
    if not who:
        raise ValueError("项目里没有能改的人，请先选一位开发者")
    # 产品经理可能是只读成员，不能当任务的发起人：换成派发需求的人，由他审批
    owner = next((u for u in (actor_id, req["reviewer_id"], *devs) if u in devs), who)
    with store.session() as db:
        row = _claim(db, req, version)
        db.execute("UPDATE requirements SET ready_at = '', version = version + 1, updated_at = ? WHERE requirement_id = ?", (_now(), rid))
    try:
        orchestrator.submit_task(
            project_id=pid, creator_id=owner, title=_clip(f"验收没通过：{req['title']}", 160), goal=_goal(req, reason),
            assignee_id=who, requirement_id=rid, priority=min(int(req["priority"]), 1), due_on=req["due_on"],
            skip_assign_check=True, hold=True,
        )
    except Exception:
        with store.session() as db:  # 任务没建成：还原成待验收，可以再点一次
            db.execute("UPDATE requirements SET ready_at = ?, version = version + 1 WHERE requirement_id = ? AND accepted_at = ''",
                       (row["ready_at"], rid))
        raise
    with store.session() as db:
        _comment(db, rid, actor_id, f"验收没通过：{reason}")
    _notify(store, req, [req["author_id"], req["reviewer_id"]], actor_id=actor_id, title=f"需求验收没通过：{req['title']}",
            body=f"已派给 {_name(store, who)} 修改：{reason}")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def _goal(req: dict[str, Any], reason: str) -> str:
    head = f"需求「{req['title']}」的任务都合并了，但验收没通过，请按下面说的改。\n\n哪里不对：\n{_clip(reason, 2000)}\n\n"
    tail = "\n\n要求：先在现有代码里找到对应的实现，确认问题确实存在；能写测试的先写一个能重现的测试，再改。只改和上面说的有关的地方，已有测试要全部通过。"
    done = "\n".join(f"- {t['title']}" for t in req.get("tasks", []) if t.get("merged"))
    middle = f"需求原文：\n{req['body']}" + (f"\n\n已经合并的任务：\n{done}" if done else "")
    return head + _clip(middle, GOAL_MAX - len(head) - len(tail)) + tail


def waiting(store: Any, project_id: str) -> list[dict[str, Any]]:
    """项目里正在等验收的需求。"""
    with store.session() as db:
        return db.fetchall(
            "SELECT requirement_id, project_id, title, author_id, reviewer_id, ready_at FROM requirements "
            "WHERE project_id = ? AND ready_at <> '' AND accepted_at = '' AND status = 'DISPATCHED' ORDER BY ready_at",
            (project_id,),
        )
