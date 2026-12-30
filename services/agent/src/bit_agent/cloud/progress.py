"""进度总览：每个需求做到哪、卡在谁手里、谁手上有多少活。

一次把项目的任务、待审补丁、投票、规则、成员、缺陷都查出来，在内存里算，不逐条查库。
“等谁审批”按项目的审批规则算（和审批页同一套 approval_policy），不写死成维护者。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import json
from typing import Any

from bit_agent.cloud import acceptance, approval_policy, bugs, plans, task_links
from bit_agent.cloud.rbac import has_permission

SOON_DAYS = 3
MAX_BLOCKERS = 3
RISK_ORDER = {"overdue": 0, "soon": 1, "failed": 2, "accept": 3, "ok": 4, "done": 5}
# 卡点按“最该先处理”的顺序列：出错的、等人决定的在前，还没开始的在后；等前置的排最后，因为前置自己也会列出来
BLOCKER_ORDER = ["question", "failed", "verify_failed", "reverted", "conflict", "breaks_main", "no_reviewer", "approval", "plan", "merge", "not_started", "waiting_dep"]


def _doer(task: dict[str, Any]) -> str:
    return str(task.get("assignee_id") or task.get("creator_id") or "")


def _pending_approvals(store: Any, project_id: str) -> dict[str, dict[str, Any]]:
    """每个待审批任务手上的那版补丁。带文件全文：要算“改了已有测试”这条规则；待审的通常没几个。"""
    with store.session() as db:
        rows = db.fetchall(
            "SELECT a.* FROM patch_approvals a JOIN agent_tasks t ON t.task_id = a.task_id "
            "WHERE t.project_id = ? AND t.status = 'WAITING_APPROVAL' AND a.status = 'PENDING' ORDER BY a.created_at",
            (project_id,),
        )
    return {r["task_id"]: store._deserialize_approval(r) for r in rows}


def _waiting_reviewers(
    approval: dict[str, Any], task: dict[str, Any], rules: list[dict[str, Any]], votes: list[dict[str, Any]],
    roles: dict[str, str],
) -> list[str]:
    """还没投票、而且他的票能补上缺口的人。空列表表示按现在的规则没人能审。"""
    review = approval_policy.evaluate(approval, task=task, rules=rules, votes=votes, role_of=roles)
    missing = [r for r in review["requirements"] if not r["satisfied"]]
    voted = {v["reviewer_id"] for v in votes}
    out = []
    for u, role in roles.items():
        if u in voted or not approval_policy.can_review(u, role, approval, task, rules, role_of=roles)[0]:
            continue
        if any(u in r["approver_ids"] if r["approver_ids"] else has_permission(role, "patch:approve") for r in missing):
            out.append(u)
    return out


def _event_times(store: Any, project_id: str, week_start: str) -> tuple[dict[str, str], dict[str, str]]:
    """(待开始任务最近一次派发的时间, 本周合并过或正挡着别人的任务的合并时间)。"""
    with store.session() as db:
        assigned = db.fetchall(
            "SELECT e.task_id, MAX(e.created_at) AS last_at FROM task_events e JOIN agent_tasks t ON t.task_id = e.task_id "
            "WHERE t.project_id = ? AND t.status = 'ASSIGNED' AND e.event_type = 'TASK_ASSIGNED' GROUP BY e.task_id",
            (project_id,),
        )
        # 合并时会更新 updated_at，先用它筛掉早就合并的任务，不用翻全部事件
        merged = db.fetchall(
            "SELECT e.task_id, MAX(e.created_at) AS last_at FROM task_events e JOIN agent_tasks t ON t.task_id = e.task_id "
            "WHERE t.project_id = ? AND t.status = 'SUCCEEDED' AND e.event_type = 'BRANCH_MERGED' AND (t.updated_at >= ? "
            "OR t.task_id IN (SELECT d.depends_on FROM task_deps d JOIN agent_tasks w ON w.task_id = d.task_id "
            "WHERE w.project_id = ? AND w.status = 'ASSIGNED')) GROUP BY e.task_id",
            (project_id, week_start, project_id),
        )
    return {r["task_id"]: r["last_at"] for r in assigned}, {r["task_id"]: r["last_at"] for r in merged}


def _risk(due_on: str, tasks: list[dict[str, Any]], today: date) -> str:
    left = [t for t in tasks if not t["merged"]]
    if tasks and not left:
        return "done"
    dues = [d for d in [due_on, *(str(t["due_on"] or "") for t in left)] if d]
    if dues and min(dues) < today.isoformat():
        return "overdue"
    if dues and min(dues) <= (today + timedelta(days=SOON_DAYS)).isoformat():
        return "soon"
    return "failed" if any(t["status"] == "FAILED" for t in left) else "ok"


def build(
    store: Any, project_id: str, *, today: date | None = None, max_blockers: int | None = MAX_BLOCKERS
) -> dict[str, Any]:
    today = today or date.today()
    monday = today - timedelta(days=today.weekday())
    week_start = datetime(monday.year, monday.month, monday.day).astimezone(UTC).isoformat()
    with store.session() as db:
        # 关闭的任务不算数，直接不取
        tasks = db.fetchall(
            "SELECT task_id, title, status, creator_id, assignee_id, started_by, past_doers, requirement_id, due_on, "
            "merge_result_json, error_message, created_at, updated_at FROM agent_tasks "
            "WHERE project_id = ? AND status <> 'CANCELLED' ORDER BY created_at",
            (project_id,),
        )
        reqs = db.fetchall(
            "SELECT requirement_id, project_id, title, priority, due_on, created_at, author_id, ready_at, accepted_at FROM requirements "
            "WHERE project_id = ? AND status = 'DISPATCHED' ORDER BY created_at",
            (project_id,),
        )
        pending_plans = {
            p["task_id"]: p for p in db.fetchall(
                "SELECT task_id, author_id, created_at FROM task_plans WHERE project_id = ? AND status = 'PENDING'",
                (project_id,),
            )
        }
    for t in tasks:
        t["merge_result"] = json.loads(t.pop("merge_result_json") or "{}")
        t["merged"] = task_links.is_merged(t)
    left = [t for t in tasks if not t["merged"]]

    members = store.list_project_members(project_id)
    roles = {m["user_id"]: m["role"] for m in members if not int(m.get("disabled") or 0)}
    rules = store.list_approval_rules(project_id)
    pending = _pending_approvals(store, project_id)
    votes = store.list_votes_for([a["approval_id"] for a in pending.values()])
    deps = task_links.deps_for(store, project_id)
    assigned_at, merged_at = _event_times(store, project_id, week_start)
    # 封版时维护者合不了，等的是所有者
    frozen = bool((store.get_project(project_id) or {}).get("merge_freeze"))
    mergers = [u for u, r in roles.items() if (r == "owner" if frozen else has_permission(r, "branch:merge"))]
    to_review: dict[str, int] = {}

    def blocker(t: dict[str, Any]) -> dict[str, Any] | None:
        """这个任务现在卡在哪：等谁（waiting_on）、因为什么（kind）、从什么时候开始等（since）。Agent 正在干活的不算卡住。"""
        status, since, who, extra = t["status"], t["updated_at"], [_doer(t)], ""
        if status == "FAILED":
            kind = "verify_failed" if str(t["error_message"] or "").startswith("验收") else "failed"
        elif status == "WAITING_APPROVAL":
            ap = pending.get(t["task_id"])
            if not ap:
                return None
            kind, since = "approval", ap["created_at"]
            who = _waiting_reviewers(ap, t, rules, votes.get(ap["approval_id"], []), roles)
            if not who:
                kind = "no_reviewer"
        elif status == "WAITING_INPUT":
            kind, who = "question", list(dict.fromkeys([_doer(t), str(t["creator_id"])]))
        elif status == "PLAN_REVIEW":
            plan = pending_plans.get(t["task_id"]) or {"author_id": _doer(t), "created_at": since}
            kind, since = "plan", plan["created_at"]
            who = [u for u, r in roles.items() if plans.can_review(plan, t, user_id=u, role=r, role_of=roles)[0]]
        elif status == "ASSIGNED":
            waiting = [d for d in deps.get(t["task_id"], []) if not d["merged"]]
            since = assigned_at.get(t["task_id"]) or t["created_at"]
            if waiting:
                kind, extra = "waiting_dep", "、".join(d["title"] for d in waiting)
            else:
                # 前置刚合并的，从能开始的那一刻算起，不冤枉负责人
                kind = "not_started"
                since = max([since, *(merged_at.get(d["task_id"], "") for d in deps.get(t["task_id"], []))])
        elif status == "SUCCEEDED":
            if t["merge_result"].get("reverted"):
                kind, since = "reverted", str(t["merge_result"]["reverted"].get("at") or since)
            elif t["merge_result"].get("has_conflicts"):
                kind = "conflict"
            elif t["merge_result"].get("breaks_main"):
                kind = "breaks_main"
            else:
                kind, who = "merge", mergers
        else:
            return None
        return {"task_id": t["task_id"], "title": t["title"], "kind": kind, "waiting_on": who, "since": since, "detail": extra}

    blockers: dict[str, dict[str, Any]] = {}
    for t in left:
        b = blocker(t)
        if not b:
            continue
        blockers[t["task_id"]] = b
        if b["kind"] in {"approval", "plan"}:
            for u in b["waiting_on"]:
                to_review[u] = to_review.get(u, 0) + 1

    def group(req: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, Any]:
        # 任务都合并了还不算完：等提需求的人验收过才算
        to_accept = bool(req.get("ready_at")) and not req.get("accepted_at")
        done = sum(1 for t in items if t["merged"])
        stuck = sorted(
            (blockers[t["task_id"]] for t in items if t["task_id"] in blockers),
            key=lambda b: (BLOCKER_ORDER.index(b["kind"]), b["since"]),
        )
        return {
            **req,
            "total": len(items),
            "merged": done,
            "percent": done * 100 // len(items) if items else 0,
            "risk": "accept" if to_accept else _risk(str(req["due_on"] or ""), items, today),
            "accept_waiting_on": acceptance.acceptors(store, req, roles) if to_accept else [],
            "blockers": stuck[:max_blockers],
            "blocker_total": len(stuck),
        }

    by_req: dict[str, list[dict[str, Any]]] = {r["requirement_id"]: [] for r in reqs}
    others: list[dict[str, Any]] = []
    for t in tasks:
        by_req.get(t["requirement_id"], others).append(t)
    groups = [group(r, by_req[r["requirement_id"]]) for r in reqs]
    groups.sort(key=lambda g: (RISK_ORDER[g["risk"]], g["due_on"] or "9999", g["priority"]))

    late = [t for t in left if t["due_on"] and t["due_on"] < today.isoformat()]
    load: dict[str, list[int]] = {}
    for t in left:
        load.setdefault(_doer(t), [0, 0])[0] += 1
    for t in late:
        load[_doer(t)][1] += 1
    # 只读成员不接活不列出来；已经离开项目但手上还有活的要列，否则没人发现
    people = [u for u, r in roles.items() if has_permission(r, "task:create")]
    people += [u for u in dict.fromkeys([*load, *to_review]) if u not in people]
    open_bugs = bugs.list_bugs(store, project_id, status="UNCLOSED")
    open_bugs.sort(key=lambda b: bugs.SEVERITY_PRIORITY[b["severity"]])
    return {
        "today": today.isoformat(),
        "summary": {
            "open_tasks": len(left),
            "merged_this_week": sum(1 for t in tasks if t["merged"] and merged_at.get(t["task_id"], "") >= week_start),
            "overdue": len(late),
            "blocked": sum(1 for b in blockers.values() if b["kind"] == "waiting_dep"),
            "pending_review": sum(1 for t in left if t["status"] in {"WAITING_APPROVAL", "PLAN_REVIEW"}),
            "open_bugs": len(open_bugs),
            "bugs_by_severity": {s: sum(1 for b in open_bugs if b["severity"] == s) for s in bugs.SEVERITIES},
        },
        "requirements": groups,
        "others": group({"requirement_id": "", "title": "其他任务", "priority": 2, "due_on": ""}, others) if others else None,
        "members": [
            {"user_id": u, "open_tasks": load.get(u, [0, 0])[0], "to_review": to_review.get(u, 0),
             "overdue": load.get(u, [0, 0])[1], "active": u in roles}
            for u in people
        ],
        "bugs": open_bugs,
    }
