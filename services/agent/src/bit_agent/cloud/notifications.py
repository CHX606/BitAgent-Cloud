"""审批提醒：谁该审、审到哪一步、结果如何，都推到相关人的站内提醒里。

- 任务派给某人、改派：提醒新负责人，改派时也告诉原负责人；
- 补丁进入待审批（含返工后的新版本）：提醒所有“这票能算数”的审批人，不提醒干活的人；
- 有人批准但票数还不够：提醒负责人和发起人进度；
- 任务被关闭、验收通过或失败、执行中断：提醒负责人和发起人；
- 补丁有了结论或被作废：其他人那里的“待你审批”自动变已读，避免过期提醒；
- 成员角色变动、被加入或移出项目：提醒本人；
- 改动合进主干：提醒项目其他所有成员（只读成员也能跟上进度，默认不发邮件）。
"""

from __future__ import annotations

from typing import Any

from bit_agent.cloud import approval_policy


def _name(store: Any, user_id: str) -> str:
    u = store.get_user(user_id) if user_id else None
    return str((u or {}).get("display_name") or user_id)


def _doer(task: dict[str, Any]) -> str:
    """负责人；老数据没有这个字段时就是发起人。"""
    return str(task.get("assignee_id") or task.get("creator_id") or "")


def assigned(store: Any, task: dict[str, Any], *, actor_id: str, previous: str = "") -> None:
    title, who = str(task.get("title") or task["task_id"]), _doer(task)
    base = {"project_id": task["project_id"], "task_id": task["task_id"], "actor_id": actor_id}
    items = []
    if who and who != actor_id:
        items.append({**base, "user_id": who, "kind": "assigned", "title": f"派给你的任务：{title}",
                      "body": f"{_name(store, actor_id)} 派发" + ("，看清要求后点“开始”" if task.get("status") == "ASSIGNED" else "")})
    if previous and previous not in {who, actor_id}:
        items.append({**base, "user_id": previous, "kind": "assigned", "title": f"任务已改派给 {_name(store, who)}：{title}",
                      "body": f"由 {_name(store, actor_id)} 改派，你不用再跟进"})
    store.create_notifications(items)


def question(store: Any, task: dict[str, Any], text: str) -> None:
    _to_people(store, task, kind="question", title=f"Agent 有问题要问：{task.get('title')}", body=text[:200])


def withdrawn(store: Any, task: dict[str, Any], *, actor_id: str, reason: str = "") -> None:
    _to_people(store, task, kind="rejected", title=f"{_name(store, actor_id)} {'撤回' if (task.get('worktree_path') or '') == '' else '关闭'}了任务：{task.get('title')}",
               body=reason, actor_id=actor_id)


def task_note(store: Any, task: dict[str, Any], *, author_id: str, text: str) -> None:
    """任务还没开始时的留言（多半是在问需求）：告诉派活和干活的另一方。"""
    _to_people(store, task, kind="task_note", title=f"{_name(store, author_id)} 在任务里留言：{task.get('title')}",
               body=text[:200], actor_id=author_id)


def review_requested(store: Any, approval: dict[str, Any], task: dict[str, Any]) -> list[str]:
    project_id = approval["project_id"]
    rules = store.list_approval_rules(project_id)
    targets: list[str] = []
    active = [m for m in store.list_project_members(project_id) if not int(m.get("disabled") or 0)]
    role_of = {m["user_id"]: m["role"] for m in active}
    for m in active:
        ok, _ = approval_policy.can_review(m["user_id"], m["role"], approval, task, rules, role_of=role_of)
        if ok:
            targets.append(m["user_id"])
    files = approval_policy.approval_files(approval)
    group(
        store, project_id, "review_requested",
        title=f"待审批：{task.get('title') or task['task_id']}",
        body=f"{_name(store, _doer(task))} 负责，改动 {len(files)} 个文件；"
        f"可以审批：{'、'.join(_name(store, u) for u in targets) or '暂无'}",
        task_id=task["task_id"],
    )
    store.create_notifications(
        [
            {
                "user_id": u,
                "project_id": project_id,
                "kind": "review_requested",
                "task_id": task["task_id"],
                "approval_id": approval["approval_id"],
                "actor_id": _doer(task),
                "title": f"待你审批：{task.get('title') or task['task_id']}",
                "body": f"{_name(store, _doer(task))} 负责，改动 {len(files)} 个文件",
            }
            for u in targets
        ]
    )
    return targets


def _to_people(store: Any, task: dict[str, Any], *, kind: str, title: str, body: str = "", actor_id: str = "", approval_id: str = "") -> None:
    """负责人要接着处理，派活的发起人要知道进度：两边都提醒（同一个人只发一条，不提醒操作者自己）。"""
    people = [u for u in dict.fromkeys([_doer(task), str(task.get("creator_id") or "")]) if u and u != actor_id]
    store.create_notifications(
        [
            {
                "user_id": u,
                "project_id": task["project_id"],
                "kind": kind,
                "task_id": task["task_id"],
                "approval_id": approval_id,
                "actor_id": actor_id,
                "title": title,
                "body": body,
            }
            for u in people
        ]
    )


def vote_cast(store: Any, approval: dict[str, Any], task: dict[str, Any], *, reviewer_id: str, review: dict[str, Any]) -> None:
    left = sum(max(0, r["required"] - len(r["approved_by"])) for r in review["requirements"] if not r["satisfied"])
    _to_people(
        store,
        task,
        kind="vote",
        title=f"{_name(store, reviewer_id)} 批准了：{task.get('title')}",
        body=f"还差 {left} 人批准" if left else "",
        actor_id=reviewer_id,
        approval_id=approval["approval_id"],
    )


def decided(store: Any, approval: dict[str, Any], task: dict[str, Any], *, reviewer_id: str, decision: str, comment: str = "") -> None:
    store.resolve_review_requests(approval["approval_id"])
    if decision == "REJECTED":
        group(
            store, task["project_id"], "rejected",
            title=f"{_name(store, reviewer_id)} 关闭了任务：{task.get('title')}", body=comment, task_id=task["task_id"],
        )
        _to_people(
            store,
            task,
            kind="rejected",
            title=f"{_name(store, reviewer_id)} 关闭了任务：{task.get('title')}",
            body=comment,
            actor_id=reviewer_id,
            approval_id=approval["approval_id"],
        )


def verified(store: Any, task: dict[str, Any], *, passed: bool, approval_id: str = "") -> None:
    group(
        store, task["project_id"], "verified" if passed else "verify_failed",
        title=("验收通过，可以合并：" if passed else "验收未通过：") + str(task.get("title")),
        body="" if passed else str(task.get("error_message") or ""), task_id=task["task_id"],
    )
    _to_people(
        store,
        task,
        kind="verified" if passed else "verify_failed",
        title=("验收通过，可以合并：" if passed else "验收未通过：") + str(task.get("title")),
        body="" if passed else str(task.get("error_message") or ""),
        approval_id=approval_id,
    )


def membership_changed(store: Any, project_id: str, user_id: str, *, actor_id: str, title: str) -> None:
    if user_id == actor_id:
        return
    store.create_notifications(
        [{"user_id": user_id, "project_id": project_id, "kind": "membership", "actor_id": actor_id, "title": title}]
    )


def interrupted(store: Any, task: dict[str, Any]) -> None:
    """任务所在的后端挂了，执行被中断：提醒负责人发消息接着做。"""
    group(store, task["project_id"], "interrupted", title=f"执行中断：{task.get('title')}",
          body="运行它的服务器停止了响应，负责人发条消息即可让 Agent 接着做。", task_id=task["task_id"])
    _to_people(
        store,
        task,
        kind="interrupted",
        title=f"执行中断：{task.get('title')}",
        body="运行它的服务器停止了响应。给任务发一条消息，Agent 会接着做。",
        actor_id="",
    )


def agent_failed(store: Any, task: dict[str, Any]) -> None:
    """Agent 没做完就停了：告诉负责人和发起人原因。"""
    why = str(task.get("error_message") or "没有说明原因")[:300]
    group(store, task["project_id"], "interrupted", title=f"Agent 没做完：{task.get('title')}", body=why, task_id=task["task_id"])
    _to_people(store, task, kind="interrupted", title=f"Agent 没做完：{task.get('title')}", body=why, actor_id="")


def merged(store: Any, task: dict[str, Any], *, merger_id: str, target_branch: str) -> None:
    """有改动合进主干：提醒项目里其他所有成员（含只读的产品、项目经理），大家都能跟上进度。"""
    members = [m for m in store.list_project_members(task["project_id"]) if not int(m.get("disabled") or 0)]
    title = f"已合并进 {target_branch}：{task.get('title') or task['task_id']}"
    body = f"{_name(store, _doer(task))} 负责，{_name(store, merger_id)} 合并"
    store.create_notifications(
        [
            {
                "user_id": m["user_id"],
                "project_id": task["project_id"],
                "kind": "merged",
                "task_id": task["task_id"],
                "actor_id": merger_id,
                "title": title,
                "body": body,
            }
            for m in members
            if m["user_id"] != merger_id
        ]
    )


def group(store: Any, project_id: str, event: str, *, title: str, body: str = "", task_id: str = "") -> None:
    """推到项目配置的群机器人（企业微信 / 飞书 / Webhook）；失败不影响主流程。"""
    try:
        store.queue_group_event(project_id, event, {"title": title, "body": body, "task_id": task_id})
    except Exception:  # noqa: BLE001
        pass
