"""合并后撤回：在主干上加一个反向提交，把某个任务带来的改动去掉。

- 不改写历史：撤的是“这个任务给主干带来的净改动”（合并前主干 -> 合并后主干），快进合并和三方合并都适用；
- 先在临时工作区里试，应用不上就算冲突，主干一动不动；
- 撤回前把撤回后的代码跑一遍项目测试，和撤回前的主干对比：会弄坏原来能过的测试时默认不撤；
- 跑测试要几十秒，期间不占项目锁；真正动主干时再核对主干没变过，变了就重来。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from bit_agent.cloud import acceptance, bugs, notifications, test_commands
from bit_agent.cloud.baseline_diff import extract_pytest_nodes, failure_excerpt

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
# pytest 收集阶段就报错的文件（没有 ::用例名），比如别的测试 import 了被撤掉的模块
_COLLECT_ERROR = re.compile(r"^ERROR (\S+\.py)(?:\s|$)", re.MULTILINE)


class RevertBlocked(Exception):
    """没有撤回，主干没动；code 让前端区分怎么处理。"""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.detail = {"code": code, "message": message, **extra}


def _merge_info(store: Any, task_id: str) -> tuple[str, dict[str, Any]]:
    raw = store.raw_merge_result(task_id) or "{}"
    info = json.loads(raw)
    if done := info.get("reverted"):
        who = notifications._name(store, str(done.get("by") or ""))
        raise RevertBlocked("already_reverted", f"这次合并已经被 {who} 撤回了")
    if not info.get("merged"):
        raise ValueError("这个任务还没有合并到主干，没有可撤回的改动")
    if not info.get("target_head_before") or not info.get("merged_commit"):
        raise ValueError("缺少合并时的记录，没法自动撤回，请提缺陷单修复")
    return raw, info


def _message(task: dict[str, Any], info: dict[str, Any], reason: str) -> str:
    title = " ".join(str(task.get("title") or task["task_id"]).split())[:72]
    return f"revert: {title}\n\n撤回原因：{reason}\n\n{_mark(task['task_id'])}\nReverted-Merge: {info['merged_commit']}"


def _mark(task_id: str) -> str:
    """写在撤回提交里的记号：提交进了主干但没来得及记进数据库（进程被杀）时，靠它认出来。"""
    return f"Reverted-Task: {task_id}"


def judge(command: list[str], before: dict[str, Any], after: dict[str, Any]) -> RevertBlocked | None:
    """撤回前（before）和撤回后（after）的测试结果对比；None 表示可以撤。"""
    why = after.get("start_error") or ("测试超时" if after.get("timed_out") else "")
    if why or after.get("oom_killed"):
        return _unavailable(str(why or "测试占用内存过多，被中止"))
    before_rc, after_rc = int(before.get("exit_code") or 0), int(after.get("exit_code") or 0)
    if after_rc == 0:
        return None
    if before.get("start_error") or before.get("timed_out") or before.get("oom_killed"):
        return _unavailable("撤回前的主干没能跑完测试，没法比较")
    texts = [f"{r.get('stdout') or ''}\n{r.get('stderr') or ''}" for r in (before, after)]
    (_, failed0), (passed1, failed1) = (extract_pytest_nodes(t) for t in texts)
    if test_commands.is_pytest(command):
        if after_rc == 5:
            return None  # 仅有的测试就是这个任务加的，撤回后没有测试可跑
        failed0 |= set(_COLLECT_ERROR.findall(texts[0]))
        failed1 |= set(_COLLECT_ERROR.findall(texts[1]))
    broken = sorted(failed1 - failed0)
    if broken or before_rc == 0:
        msg = f"撤回后有 {len(broken)} 个原来能过的测试会失败" if broken else "撤回后项目测试会失败，撤回前是能过的"
        return RevertBlocked(
            "tests_failed", msg, failed_tests=broken[:50],
            output=failure_excerpt(str(after.get("stdout") or ""), str(after.get("stderr") or ""), limit=3000),
        )
    if passed1 or failed1:
        return None  # 只剩撤回前就有的失败
    return _unavailable("撤回前后测试都没有跑起来，没法比较")


def _unavailable(why: str) -> RevertBlocked:
    return RevertBlocked("tests_unavailable", f"没能跑测试确认撤回是否安全：{why[-300:]}")


async def _check_tests(orchestrator: Any, project_id: str, before: str, after: str) -> None:
    """把撤回前、撤回后的主干各导出一份，在沙箱里跑项目测试；不该撤时抛 RevertBlocked。"""
    wts = orchestrator.worktrees
    timeout = float(os.getenv("BITAGENT_VERIFY_TIMEOUT_SECONDS", "600"))
    try:
        command = test_commands.verify_command(
            await asyncio.to_thread(orchestrator._project_test_command, project_id)
        )
        with tempfile.TemporaryDirectory(prefix="ba_revert_", ignore_cleanup_errors=True) as tmp:
            dirs = [
                await asyncio.to_thread(wts.export_commit_snapshot, project_id, sha, Path(tmp) / name)
                for name, sha in (("before", before), ("after", after))
            ]
            runs = await asyncio.gather(
                *(orchestrator.sandbox_for(project_id).execute_in_warm_pool(d, command, timeout_s=timeout) for d in dirs),
                return_exceptions=True,  # 等两边都结束再清理临时目录
            )
        for r in runs:
            if isinstance(r, BaseException):
                raise r
    except Exception as exc:  # noqa: BLE001 - Docker 没开、镜像缺失、导出失败，都算“没跑成”，由人决定
        log.warning("撤回前的测试没跑成", exc_info=True)
        raise _unavailable(f"{str(exc) or type(exc).__name__}（多半是 Docker 没有运行，或缺少沙箱镜像）") from exc
    blocked = judge(command, runs[0].to_dict(), runs[1].to_dict())
    if blocked:
        raise blocked


def _publish(
    orchestrator: Any, task: dict[str, Any], raw: str, info: dict[str, Any], *,
    branch: str, head: str, done: dict[str, Any], advance: bool,
) -> bool:
    """记下撤回并推进主干，要么都成要么都不成。主干已被别人推进时返回 False。

    先拿项目锁再开数据库事务：反过来的话，等锁期间会一直占着数据库的写锁。"""
    store, wts = orchestrator.store, orchestrator.worktrees
    project_id = task["project_id"]
    with wts.project_lock(project_id):
        if wts.get_branch_head(project_id, branch) != head:
            return False
        with store.session() as db:
            cur = db.execute(
                "UPDATE agent_tasks SET merge_result_json = ?, updated_at = ? WHERE task_id = ? AND merge_result_json = ?",
                (json.dumps({**info, "reverted": done}, ensure_ascii=False), done["at"], task["task_id"], raw),
            )
            if (cur.rowcount or 0) != 1:
                raise RevertBlocked("already_reverted", "别人刚刚撤回了这次合并，请刷新")
            if advance:  # 推进失败会抛错，上面的记录跟着回滚
                wts.advance_branch(project_id, branch=branch, commit=done["commit"])
    return True


def _pushed_branch(store: Any, project_id: str, task_id: str) -> str:
    """这个任务的改动推到过原仓库的哪个分支；没推过返回空。"""
    branch = f"bitagent/{task_id}"
    with store.session() as db:
        row = db.fetchone(
            "SELECT target FROM project_audit_logs WHERE project_id = ? AND action = 'push_to_source' AND target = ?",
            (project_id, branch),
        )
    return branch if row else ""


def _after(store: Any, task_id: str, done: dict[str, Any], *, force: bool) -> None:
    """撤回已经生效，剩下的是留痕和提醒：哪一步失败都只记日志，不影响撤回结果。"""
    task = store.get_task(task_id) or {}
    project_id, title, user_id = task["project_id"], str(task.get("title") or task_id), done["by"]
    who = notifications._name(store, user_id)
    steps = {
        "记任务事件": lambda: store.append_task_event(
            task_id, event_type="BRANCH_REVERTED", actor_id=user_id,
            payload={"reason": done["reason"], "commit": done["commit"]},
        ),
        "更新缺陷单": lambda: bugs.on_reverted(store, task),
        "需求重新验收": lambda: acceptance.on_reverted(store, task),
        "发提醒": lambda: notifications._to_people(
            store, task, kind="rejected", title=f"{who} 把合并撤回了：{title}", body=done["reason"], actor_id=user_id
        ),
        "发群提醒": lambda: notifications.group(
            store, project_id, "reverted", title=f"{who} 把合并撤回了：{title}", body=done["reason"], task_id=task_id
        ),
        "记操作记录": lambda: store.record_project_audit(
            project_id, actor_id=user_id, action="task_revert", target=title,
            detail={"task_id": task_id, "commit": done["commit"], "reason": done["reason"], "force": force},
        ),
        # 留个底稿给复盘用：由别的维护者改好、审核后才会成为团队规范
        "写事故记录草稿": lambda: store.create_memory({
            "project_id": project_id, "author_id": user_id, "tier": "project_shared", "status": "PENDING_REVIEW", "origin": "incident",
            "module_tag": "general", "title": f"事故记录：{title}"[:160],
            "content": f"任务「{title}」（{task_id}）合并进主干后被 {who} 撤回。\n撤回原因：{done['reason']}\n"
                       "复盘后请补充：为什么测试和评审没发现、以后怎么避免。",
        }),
    }
    for name, step in steps.items():
        try:
            step()
        except Exception:  # noqa: BLE001
            log.exception("撤回后%s失败：%s", name, task_id)


async def revert_merged_task(
    orchestrator: Any, task: dict[str, Any], *, user_id: str, reason: str, force: bool = False
) -> dict[str, Any]:
    """撤回一个已合并的任务。没撤成时抛 RevertBlocked（带原因代码）或 ValueError，主干保持不动。

    force：测试会失败、或测试跑不起来时仍要撤（冲突不能强行撤）。"""
    store, wts = orchestrator.store, orchestrator.worktrees
    task_id, project_id = task["task_id"], task["project_id"]
    reason = reason.strip()
    if not reason:
        raise ValueError("请写明撤回原因")

    for _ in range(MAX_ATTEMPTS):
        raw, info = await asyncio.to_thread(_merge_info, store, task_id)
        branch = str(info.get("target_branch") or "main")
        trial = await asyncio.to_thread(
            wts.prepare_revert, project_id, task_id=task_id, target_branch=branch,
            before=info["target_head_before"], after=info["merged_commit"],
            author=user_id, message=_message(task, info, reason),
        )
        if trial.conflicting_files:
            raise RevertBlocked(
                "conflict",
                "后来的改动动过同样的地方，没法自动撤回，主干没有变。"
                "可以提缺陷单让 Agent 修复，或者先撤回后面依赖它的任务。",
                files=trial.conflicting_files,
            )
        commit, advance = trial.commit, True
        if commit is None:
            # 上次撤回已经进了主干、只差记录（中途进程被杀）时，补上记录就行
            commit, advance = await asyncio.to_thread(
                wts.find_commit, project_id, branch=branch, since=info["merged_commit"], line=_mark(task_id)
            ), False
            if commit is None:
                raise ValueError("主干上已经没有这个任务的改动了，不用撤回")
        elif not force:
            await _check_tests(orchestrator, project_id, trial.head, commit)
        done = {"commit": commit, "by": user_id, "reason": reason, "at": datetime.now(UTC).isoformat()}
        if pushed := await asyncio.to_thread(_pushed_branch, store, project_id, task_id):
            done["pushed_branch"] = pushed  # 原仓库那边要自己处理，界面上据此提醒
        if await asyncio.to_thread(
            _publish, orchestrator, task, raw, info, branch=branch, head=trial.head, done=done, advance=advance
        ):
            await asyncio.to_thread(_after, store, task_id, done, force=force)
            return {"task": await asyncio.to_thread(store.get_task, task_id), "reverted": done}
    raise RevertBlocked("busy", "撤回期间主干一直有新的合并，请稍后再试")
