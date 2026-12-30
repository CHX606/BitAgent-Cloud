"""补丁审批策略：按目录指定审批人 + 多人审批。

- 项目可以配置若干审批规则：`pattern` 命中补丁里的任一文件时，这条规则生效，
  需要 `approver_ids` 中至少 `required_approvals` 人批准；`approver_ids` 为空表示“任意维护者”。
- 没有任何规则命中时，沿用默认规则：任意 1 位维护者批准。
- 每位审批人的批准单独记一票，所有生效规则都满足后补丁才真正放行。
- 干活的人（任务负责人、启动 Agent 的人、补丁提出人）不能投票；派活给别人的发起人可以验收；返工会生成新的补丁版本，旧版本的票不再计入。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from bit_agent.cloud.rbac import has_permission

DEFAULT_RULE_ID = "default"


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    p = pattern.strip().lstrip("/").replace("\\", "/")
    if not p or p in {"*", "**"}:
        return re.compile(r".*")
    if p.endswith("/"):
        p += "**"
    out = ""
    i = 0
    while i < len(p):
        if p.startswith("**/", i):
            out += r"(?:.*/)?"
            i += 3
        elif p.startswith("**", i):
            out += r".*"
            i += 2
        elif p[i] == "*":
            out += r"[^/]*"
            i += 1
        elif p[i] == "?":
            out += r"[^/]"
            i += 1
        else:
            out += re.escape(p[i])
            i += 1
    # 不带通配符的目录名也按目录处理：src/payments 等价于 src/payments/**
    if not any(ch in pattern for ch in "*?"):
        out += r"(?:/.*)?"
    return re.compile(out + r"$")


def path_matches(pattern: str, path: str) -> bool:
    return bool(_pattern_regex(pattern).match(path.replace("\\", "/").lstrip("/")))


def approval_files(approval: dict[str, Any]) -> list[str]:
    files: set[str] = set(approval.get("patched_files") or {})
    files.update(approval.get("original_files") or {})
    for d in approval.get("file_diffs") or []:
        if isinstance(d, dict) and d.get("path"):
            files.add(str(d["path"]))
    return sorted(files)


def _authors(approval: dict[str, Any], task: dict[str, Any] | None) -> set[str]:
    """干活的人：不能审自己的补丁。派活给别人的发起人不算，他正是该验收的人。

    started_by 也算在内：自己启动 Agent 后再把任务改派给别人，不能借此批准自己跑出来的补丁。"""
    t = task or {}
    # past_doers：改派前干过活的人。代码是接着他的改的，改派出去再改回来也不能自己批
    past = str(t.get("past_doers") or "").split(",")
    return {x for x in (approval.get("proposer_id"), t.get("assignee_id") or t.get("creator_id"), t.get("started_by"), *past) if x}


EXISTING_TESTS_RULE_ID = "existing_tests"


def modified_existing_tests(approval: dict[str, Any]) -> list[str]:
    """补丁改动了哪些原来就有的测试文件（新增的测试不算）。"""
    original = approval.get("original_files") or {}
    patched = approval.get("patched_files") or {}
    out = []
    for path, before in original.items():
        name = path.rsplit("/", 1)[-1]
        is_test = path.startswith("tests/") or "/tests/" in path or name.startswith("test_") or name.endswith("_test.py")
        if is_test and before is not None and path in patched and patched[path] != before:
            out.append(path)
    return sorted(out)


def active_rules(rules: Iterable[dict[str, Any]], files: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in rules:
        hit = [f for f in files if path_matches(str(r["pattern"]), f)]
        if hit:
            out.append({**r, "files": hit})
    if not out:
        out.append(
            {
                "rule_id": DEFAULT_RULE_ID,
                "pattern": "",
                "approver_ids": [],
                "required_approvals": 1,
                "files": files,
            }
        )
    return out


def _counts_for(rule: dict[str, Any], voter_id: str, role_of: dict[str, str]) -> bool:
    named = rule.get("approver_ids") or []
    if named:
        return voter_id in named
    return has_permission(role_of.get(voter_id), "patch:approve")


def solo_rule(rule: dict[str, Any], authors: set[str], role_of: dict[str, str]) -> bool:
    """除了发起人，项目里没有任何在用成员能为这条规则投票（比如一个人的项目）。

    这时允许发起人自己批准、并且一票就够，否则任务永远卡在审批这一步；这一票照常记进审批记录。"""
    return not any(_counts_for(rule, u, role_of) for u in role_of if u not in authors)


def _with_fallback(rule: dict[str, Any], authors: set[str], role_of: dict[str, str]) -> dict[str, Any]:
    """点名的审批人全是干活的人自己（或都不在项目里了）：改由任意一位维护者批，既不放行自批，也不会没人能批。"""
    named = rule.get("approver_ids") or []
    others = any(u not in authors and has_permission(r, "patch:approve") for u, r in role_of.items())
    if named and others and not any(u in role_of and u not in authors for u in named):
        return {**rule, "approver_ids": [], "required_approvals": 1}
    return rule


def can_review(
    user_id: str,
    role: str | None,
    approval: dict[str, Any],
    task: dict[str, Any] | None,
    rules: list[dict[str, Any]],
    role_of: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """判断某人能否对这版补丁投票（批准或驳回），返回 (能否, 不能的原因)。

    role_of 是项目里所有在用成员的角色；给了它才能判断“只有发起人自己能审”的情况。"""
    if not role:
        return False, "不是项目成员"
    active = active_rules(rules, approval_files(approval))
    authors = _authors(approval, task)
    if role_of is not None:
        active = [_with_fallback(r, authors, role_of) for r in active]
    if user_id in authors:
        members = {**(role_of or {}), user_id: role}
        if role_of is not None and any(
            solo_rule(r, authors, members) and _counts_for(r, user_id, members) for r in active
        ):
            return True, ""
        return False, "不能审批自己负责的任务"
    # 只有这票能算进至少一条生效规则时才允许投票，避免“批了但不算数”
    for r in active:
        if _counts_for(r, user_id, {user_id: role}):
            return True, ""
    # 改了已有测试要另外有一位维护者批准（见 evaluate）；目录规则只点名了别人时，维护者也得能投这一票，否则永远凑不齐
    if has_permission(role, "patch:approve") and modified_existing_tests(approval):
        return True, ""
    if any(r.get("approver_ids") for r in active):
        return False, "这些文件需要指定审批人批准"
    return False, "只有维护者可以审批"


def evaluate(
    approval: dict[str, Any],
    *,
    task: dict[str, Any] | None,
    rules: list[dict[str, Any]],
    votes: list[dict[str, Any]],
    role_of: dict[str, str],
) -> dict[str, Any]:
    """计算这版补丁的审批进度。"""
    authors = _authors(approval, task)
    approved = [v["reviewer_id"] for v in votes if v.get("decision") == "APPROVED"]
    counted: set[str] = set()
    requirements: list[dict[str, Any]] = []
    applied = active_rules(rules, approval_files(approval))
    changed_tests = modified_existing_tests(approval)
    if changed_tests:
        # 改了已有测试：单独列一条，必须有一位维护者明确批准
        applied.append({"rule_id": EXISTING_TESTS_RULE_ID, "pattern": "已有测试被修改", "approver_ids": [],
                        "required_approvals": 1, "files": changed_tests})
    for r in (_with_fallback(x, authors, role_of) for x in applied):
        solo = solo_rule(r, authors, role_of)
        # 平时发起人的票不算；只有除了发起人没人能审时，发起人自己批准一票就够
        got = [u for u in approved if (solo or u not in authors) and _counts_for(r, u, role_of)]
        counted.update(got)
        required = 1 if solo else int(r.get("required_approvals") or 1)
        named = list(r.get("approver_ids") or [])
        requirements.append(
            {
                "rule_id": r["rule_id"],
                "pattern": r.get("pattern") or "",
                "files": r["files"],
                "approver_ids": named,
                "required": required,
                "approved_by": got,
                "satisfied": len(got) >= required,
                "self_approval": solo,
                # 指定审批人里扣掉发起人和已停用的人后人数不够，这条规则永远无法满足
                "unreachable": (solo and not any(_counts_for(r, a, role_of) for a in authors))
                or (
                    not solo
                    and bool(named)
                    and len([u for u in named if u not in authors and u in role_of]) < required
                ),
            }
        )
    approvers = sorted(counted)
    return {
        "requirements": requirements,
        "votes": [
            {
                "reviewer_id": v["reviewer_id"],
                "decision": v["decision"],
                "comment": v.get("comment") or "",
                "created_at": v.get("created_at"),
            }
            for v in votes
        ],
        "satisfied": all(r["satisfied"] for r in requirements),
        "approved_count": len(set(approvers)),
    }


def validate_rule(pattern: str, approver_ids: list[str], required: int, members: dict[str, str]) -> None:
    if not pattern.strip():
        raise ValueError("请填写目录或文件路径")
    if ".." in pattern.replace("\\", "/").split("/"):
        raise ValueError("路径里不能有 ..")
    if required < 1 or required > 5:
        raise ValueError("需要批准的人数应在 1 到 5 之间")
    unknown = [u for u in approver_ids if u not in members]
    if unknown:
        raise ValueError(f"这些人不是项目成员：{', '.join(unknown)}")
    viewers = [u for u in approver_ids if members.get(u) == "viewer"]
    if viewers:
        raise ValueError(f"只读成员不能做审批人：{', '.join(viewers)}")
    if approver_ids and required > len(set(approver_ids)):
        raise ValueError("需要批准的人数不能多于指定的审批人数")


OPEN_TASK_STATUSES = {"WAITING_INPUT", "QUEUED", "PLANNING", "PLAN_REVIEW", "RUNNING", "WAITING_APPROVAL", "RESUMING", "VERIFYING", "SUCCEEDED"}


def _is_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return path.startswith("tests/") or "/tests/" in path or name.startswith("test_") or name.endswith("_test.py")


DEPENDENCY_FILES = {"package.json", "pyproject.toml", "setup.py", "go.mod", "Cargo.toml", "pom.xml", "build.gradle", "build.gradle.kts", "Pipfile"}


def facts(approval: dict[str, Any], *, open_task_files: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """平台自己从补丁里核对出来的事实，审批人不用只听 Agent 的总结。

    open_task_files：项目里其他还没合并的任务 {task_id: {"title", "status", "files"}}，用来提示“别人也在改同一个文件”。
    """
    diffs = [d for d in approval.get("file_diffs") or [] if isinstance(d, dict) and d.get("path")]
    paths = [str(d["path"]) for d in diffs]
    new_files = [str(d["path"]) for d in diffs if d.get("is_new")]
    markers = []
    for d in diffs:
        added = [ln[1:] for ln in str(d.get("unified_diff") or "").splitlines() if ln.startswith("+") and not ln.startswith("+++ b/")]
        if any(ln.startswith("<<<<<<<") for ln in added) and any(ln.startswith(">>>>>>>") for ln in added):
            markers.append(str(d["path"]))
    from bit_agent.cloud.secret_scan import scan_unified_diff

    secrets = []
    for d in diffs:
        secrets += scan_unified_diff(str(d["path"]), str(d.get("unified_diff") or ""))
    overlaps = []
    mine = set(paths)
    for tid, info in (open_task_files or {}).items():
        if tid == approval.get("task_id"):
            continue
        same = sorted(mine & set(info.get("files") or []))
        if same:
            overlaps.append({"task_id": tid, "title": info.get("title") or tid, "status": info.get("status") or "", "files": same})
    return {
        "files": len(paths),
        "new_files": new_files,
        "added_lines": sum(int(d.get("added_lines") or 0) for d in diffs),
        "removed_lines": sum(int(d.get("removed_lines") or 0) for d in diffs),
        "deleted_files": [str(d["path"]) for d in diffs if d.get("is_deleted")],
        # 动了依赖：联网装来的东西会跟着进主干，审批人要看一眼
        "dependency_files": [p for p in paths if p.rsplit("/", 1)[-1] in DEPENDENCY_FILES or re.fullmatch(r"(.*/)?requirements[^/]*\.txt", p)],
        "new_tests": [p for p in new_files if _is_test_path(p)],
        "modified_tests": modified_existing_tests(approval) if approval.get("original_files") is not None else [
            str(d["path"]) for d in diffs if not d.get("is_new") and _is_test_path(str(d["path"]))
        ],
        "conflict_markers": markers,
        "secrets": secrets,
        "overlaps": overlaps,
        # 提交前平台自己跑的全部测试
        "test_check": approval.get("test_check"),
    }
