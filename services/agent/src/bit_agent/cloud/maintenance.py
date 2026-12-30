"""后台维护：任务续租、接管挂掉的后端留下的任务、发群提醒、定期清理过期数据。

分两个线程，慢的事情不能拖住心跳（否则别的后端会把这里正常在跑的任务当成“中断”）：
- 续租线程：只做心跳和接管，都是几条 SQL；
- 杂务线程：发群提醒（要连外网，最慢可能几十秒）和定期清理。

- 每 5 秒：发送群提醒（企业微信 / 飞书 / Webhook）；
- 每 15 秒：给本进程名下在跑的任务续租（心跳）；
- 每 30 秒：找出心跳超过 90 秒的任务（所在后端挂了），标记为“执行中断”并提醒发起人；
- 每小时：清理过期的安全日志、已读提醒、已发邮件、失效会话等，保留天数可在 .env 里调；
- 每小时：删掉已合并或已关闭超过 BITAGENT_WORKTREE_KEEP_DAYS 天（默认 3 天）的任务工作区，
  每个任务都是一份完整代码，不清理磁盘会一直涨（分支保留，历史还在）；
- 每 10 分钟（启动半分钟后先查一次）：检查各项目 git 仓库有没有被强杀写坏（HEAD 全 0 之类），能修的自动修，
  修了什么记进安全日志并推到群里，修不了的提醒管理员；
- 每天一次（默认凌晨 3 点）：备份数据库和全部仓库，单独一个线程跑，失败提醒管理员（见 backup.py）。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

from bit_agent.cloud.backup import BackupConfig
from bit_agent.cloud.project_env import prune_images

log = logging.getLogger(__name__)


def _days(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, "").strip() or default))
    except ValueError:
        return default


class Maintenance:
    def __init__(
        self,
        store: Any,
        orchestrator: Any,
        *,
        heartbeat_every: float = 15.0,
        reap_every: float = 30.0,
        purge_every: float = 3600.0,
        repo_check_every: float = 600.0,
        webhooks: Any = None,
    ) -> None:
        self.webhooks = webhooks
        self.store = store
        self.orchestrator = orchestrator
        self.heartbeat_every = heartbeat_every
        self.reap_every = reap_every
        self.purge_every = purge_every
        self.repo_check_every = repo_check_every
        self.retention = {
            "security_days": _days("BITAGENT_SECURITY_LOG_DAYS", 180),
            "notification_days": _days("BITAGENT_NOTIFICATION_DAYS", 90),
            "mail_days": _days("BITAGENT_MAIL_LOG_DAYS", 30),
        }
        self.backup_cfg = BackupConfig.from_env(orchestrator.worktrees.root) if hasattr(orchestrator, "worktrees") else BackupConfig(None)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def purge(self) -> dict[str, int]:
        counts = self.store.purge_expired(**self.retention)
        if any(counts.values()):
            self.store.record_security_event("maintenance.purge", detail=counts)
        return counts

    def cleanup_worktrees(self) -> list[str]:
        """删掉已合并或已关闭一段时间的任务工作区，返回清理了哪些任务。"""
        from datetime import UTC, datetime, timedelta
        from pathlib import Path

        keep = timedelta(days=_days("BITAGENT_WORKTREE_KEEP_DAYS", 3))
        now = datetime.now(UTC)
        removed: list[str] = []
        for t in self.store.list_tasks(None, light=True):
            done = t["status"] == "CANCELLED" or (
                t["status"] == "SUCCEEDED" and (t.get("merge_result") or {}).get("merged")
            )
            wt = str(t.get("worktree_path") or "")
            if not done or not wt or not Path(wt).exists():
                continue
            try:
                updated = datetime.fromisoformat(str(t.get("updated_at") or ""))
            except ValueError:
                continue
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=UTC)
            if now - updated < keep:
                continue
            try:
                self.orchestrator.worktrees.remove_task_worktree(t["project_id"], t["task_id"])
                removed.append(t["task_id"])
            except Exception:  # noqa: BLE001
                log.exception("清理任务工作区出错：%s", t["task_id"])
        if removed:
            self.store.record_security_event("maintenance.worktrees_removed", detail={"tasks": removed[:200], "count": len(removed)})
        return removed

    def nudge(self) -> int:
        from bit_agent.cloud import nudges

        # 每台后端都有这个定时任务：抢到的那台发，免得同一件事催好几遍
        return nudges.auto(self.store) if self._mine("nudge") else 0

    def _mine(self, chore: str, seconds: int = 300) -> bool:
        """几台后端里只要一台做的杂事：先抢到的做，其他的在 seconds 秒内跳过。"""
        return self.store.hit_rate_limit(f"chore:{chore}", seconds) == 0

    def backup(self, *, by: str = "") -> dict[str, Any] | None:
        """备份一次并留记录；失败或不完整时提醒所有管理员。返回结果，失败返回 None。"""
        from bit_agent.cloud import backup

        assert self.backup_cfg.dir is not None
        try:
            res = backup.create(self.store, self.orchestrator.worktrees, self.backup_cfg.dir, keep=self.backup_cfg.keep)
        except backup.BackupError as exc:
            log.exception("备份失败")
            res, why = None, str(exc)
        else:
            why = "；".join(res["problems"])
        self.store.record_security_event(
            "backup.failed" if why else "backup.created", outcome="failed" if why else "ok", user_id=by,
            detail={"error": why[:500]} if why else {"name": res["name"], "size": res["size"], "seconds": res["seconds"]},  # type: ignore[index]
        )
        if why:
            self.store.create_notifications([
                {"user_id": u["user_id"], "project_id": "", "kind": "platform",
                 "title": "备份不完整，请尽快处理" if res else "备份失败，请尽快处理", "body": why[:300]}
                for u in self.store.list_all_users() if int(u["is_admin"] or 0) and not u["disabled_at"]
            ])
        return res

    def backup_tick(self, now: float, last: dict[str, float]) -> None:
        from bit_agent.cloud import backup

        # 失败了也隔一小时再试，不会一直占着磁盘和 CPU
        if self._step("看要不要备份", lambda: backup.is_due(self.backup_cfg) and self._mine("backup", 3600)):
            self._step("备份", self.backup)

    def check_repos(self) -> dict[str, dict[str, list[str]]]:
        """逐个项目检查并修复 git 元数据；返回 {项目: {位置: [说明]}}，只含有问题的项目。"""
        from bit_agent.cloud import notifications

        found: dict[str, dict[str, list[str]]] = {}
        wt = self.orchestrator.worktrees
        for p in self.store.list_all_projects():
            pid = p["project_id"]
            if p.get("archived_at"):
                continue
            branch = str((self.store.get_project(pid) or {}).get("default_branch") or "main")
            try:
                res = wt.check_and_repair(pid, default_branch=branch)
            except Exception:  # noqa: BLE001
                log.exception("检查项目仓库出错：%s", pid)
                continue
            if not res:
                continue
            found[pid] = res
            unfixed = any(n.startswith("！") for notes in res.values() for n in notes)
            log.warning("项目 %s 的仓库有损坏：%s", pid, res)
            self.store.record_security_event(
                "repo.repaired" if not unfixed else "repo.corrupted", project_id=pid, detail=res
            )
            if unfixed and not self._mine(f"repo_alert:{pid}", 6 * 3600):
                continue  # 还没人处理：6 小时提醒一次就够，不要每次自检都刷屏
            lines = [f"{where}：{'；'.join(notes)}" for where, notes in res.items()]
            notifications.group(
                self.store, pid, "interrupted",
                title=("项目仓库损坏，需要管理员处理" if unfixed else "项目仓库有损坏，已自动修复"),
                body="\n".join(lines)[:1500],
            )
        return found

    def _step(self, name: str, fn: Any) -> Any:
        try:
            return fn()
        except Exception:  # noqa: BLE001
            log.exception("后台维护出错：%s", name)
            return None

    def lease_tick(self, now: float, last: dict[str, float]) -> None:
        """心跳和接管：每一步单独兜底，一步出错不影响另一步。"""
        if now - last.get("hb", 0) >= self.heartbeat_every:
            self._step("心跳", self.orchestrator.heartbeat)
            last["hb"] = now
        if now - last.get("reap", 0) >= self.reap_every:
            reaped = self._step("接管中断任务", self.orchestrator.reap_stale)
            if reaped:
                log.warning("接管了中断的任务：%s", reaped)
            last["reap"] = now

    def chores_tick(self, now: float, last: dict[str, float]) -> None:
        if self.webhooks is not None:
            self._step("群提醒", self.webhooks.process_once)
        if now - last.get("purge", 0) >= self.purge_every:
            self._step("清理过期数据", self.purge)
            self._step("清理任务工作区", self.cleanup_worktrees)
            if self._step("清理旧环境", lambda: self._mine("env_images", 3000)):
                self._step("清理旧环境", prune_images)
            self._step("催办", self.nudge)
            last["purge"] = now
        if now - last.get("repo", 0) >= self.repo_check_every:
            if self._step("检查项目仓库", lambda: self._mine("repos")):
                self._step("检查项目仓库", self.check_repos)
            last["repo"] = now

    def tick(self, now: float, last: dict[str, float]) -> None:
        self.lease_tick(now, last)
        self.chores_tick(now, last)

    def start(self) -> None:
        if self._threads:
            return
        self._stop.clear()
        self._threads = [
            threading.Thread(target=self._loop, args=(self.lease_tick, 5.0, {}), name="bitagent-lease", daemon=True),
            threading.Thread(
                target=self._loop,
                args=(
                    self.chores_tick,
                    5.0,
                    # 启动一分钟后先清理一次，半分钟后先查一次仓库（上次被强杀留下的损坏尽早修掉）
                    {
                        "purge": time.monotonic() - self.purge_every + 60,
                        "repo": time.monotonic() - self.repo_check_every + 30,
                    },
                ),
                name="bitagent-chores",
                daemon=True,
            ),
            threading.Thread(target=self._backup_loop, name="bitagent-backup", daemon=True),
        ]
        for t in self._threads:
            t.start()

    def _backup_loop(self) -> None:
        if not self._stop.wait(120):  # 刚启动先让位给正事
            self._loop(self.backup_tick, 300.0, {})

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=5)
        self._threads = []

    def _loop(self, tick: Any, every: float, last: dict[str, float]) -> None:
        while not self._stop.is_set():
            tick(time.monotonic(), last)
            self._stop.wait(every)
