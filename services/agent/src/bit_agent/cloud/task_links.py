"""任务之间的先后关系：前置任务没合进主干，后面的任务就不能开始。

- 任务有没满足的前置时停在“待开始”（派给自己的也一样）；
- 前置合并后提醒负责人可以开始；前置合并后又被撤回，还没开始的后续任务会重新被挡住；
- 前置被关闭时仍然挡着，由维护者改掉前置（避免悄悄跳过一个没做的依赖）。
"""

from __future__ import annotations

import json
from typing import Any


def is_merged(task: dict[str, Any]) -> bool:
    """改动现在在主干上：合并过，而且没有被撤回。"""
    mr = task.get("merge_result") or {}
    return bool(mr.get("merged")) and not mr.get("reverted")


def _dep_rows(db: Any, project_id: str) -> list[dict[str, Any]]:
    return db.fetchall(
        "SELECT d.task_id AS child, t.task_id, t.title, t.status, t.merge_result_json FROM task_deps d "
        "JOIN agent_tasks t ON t.task_id = d.depends_on WHERE t.project_id = ? ORDER BY t.created_at",
        (project_id,),
    )


def deps_for(store: Any, project_id: str) -> dict[str, list[dict[str, Any]]]:
    """项目里每个任务的前置任务 {任务号: [{task_id, title, status, merged}]}。"""
    with store.session() as db:
        rows = _dep_rows(db, project_id)
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        merged = is_merged({"merge_result": json.loads(r["merge_result_json"] or "{}")})
        out.setdefault(r["child"], []).append(
            {"task_id": r["task_id"], "title": r["title"], "status": r["status"], "merged": merged}
        )
    return out


def blocking(store: Any, task: dict[str, Any]) -> list[dict[str, Any]]:
    """还没合进主干、挡着这个任务的前置。"""
    return [d for d in deps_for(store, task["project_id"]).get(task["task_id"], []) if not d["merged"]]


def check_deps(store: Any, project_id: str, task_id: str, depends_on: list[str]) -> list[str]:
    """校验并去重：必须是同项目的任务，不能依赖自己，不能绕成一圈。"""
    wanted = [d for d in dict.fromkeys(x.strip() for x in depends_on) if d]
    if not wanted:
        return []
    if len(wanted) > 20:
        raise ValueError("前置任务最多 20 个")
    for d in wanted:
        t = store.get_task(d)
        if not t or t["project_id"] != project_id:
            raise ValueError(f"前置任务不存在：{d}")
    with store.session() as db:
        _check_circle(db, project_id, task_id, wanted)
    return wanted


def _check_circle(db: Any, project_id: str, task_id: str, wanted: list[str]) -> None:
    graph: dict[str, list[str]] = {}
    for r in _dep_rows(db, project_id):
        graph.setdefault(r["child"], []).append(r["task_id"])
    stack, seen = list(wanted), set()
    while stack:
        cur = stack.pop()
        if cur == task_id:
            raise ValueError("前置任务绕成了一圈，请调整先后顺序")
        if cur not in seen:
            seen.add(cur)
            stack.extend(graph.get(cur, []))


def set_deps(store: Any, project_id: str, task_id: str, depends_on: list[str]) -> list[str]:
    wanted = check_deps(store, project_id, task_id, depends_on)
    with store.session() as db:
        # 排队后再查一次：两个人同时改，单看各自的都没问题，合起来可能正好绕成一圈
        db.lock(f"deps:{project_id}")
        _check_circle(db, project_id, task_id, wanted)
        db.execute("DELETE FROM task_deps WHERE task_id = ?", (task_id,))
        for d in wanted:
            db.execute("INSERT INTO task_deps(task_id, depends_on) VALUES (?, ?)", (task_id, d))
    return wanted


def notify_unblocked(store: Any, merged_task: dict[str, Any]) -> list[str]:
    """一个任务合并后，提醒“前置刚好全部完成”的后续任务的负责人可以开始了。"""
    ready = []
    for child, deps in deps_for(store, merged_task["project_id"]).items():
        if merged_task["task_id"] not in {d["task_id"] for d in deps} or not all(d["merged"] for d in deps):
            continue
        t = store.get_task(child)
        if t and t["status"] == "ASSIGNED":
            ready.append(t)
    store.create_notifications(
        [
            {"user_id": t.get("assignee_id") or t["creator_id"], "project_id": t["project_id"], "kind": "assigned",
             "task_id": t["task_id"], "actor_id": "", "title": f"可以开始了：{t['title']}",
             "body": f"前置任务「{merged_task.get('title')}」已合并"}
            for t in ready
        ]
    )
    return [t["task_id"] for t in ready]
