"""有界执行槽位调度器。

Agent 运行（第一阶段）与沙箱验收（第二阶段）都要占用执行槽位；任务进入
`WAITING_APPROVAL` 后槽位立即归还，等人审批的这段时间不占资源，审批通过后
验收阶段重新排队领槽位。槽位数同时限定了并发 Agent 数与并发沙箱数，避免
任务洪峰时无限拉起容器。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from statistics import median
from time import perf_counter
from typing import Any, TypeVar

from bit_agent.cloud.db import OptimisticLockConflictError
from bit_agent.cloud.orchestrator import CloudAgentOrchestrator

T = TypeVar("T")


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return round(ordered[k], 2)


class TaskScheduler:
    """固定槽位数的任务调度器，记录排队等待与槽位占用，用于压测统计。"""

    def __init__(self, orchestrator: CloudAgentOrchestrator, *, slots: int) -> None:
        if slots < 1:
            raise ValueError("slots 至少为 1")
        self.orchestrator = orchestrator
        self.slots = slots
        self._sem = asyncio.Semaphore(slots)
        self._busy = 0
        self.peak_busy = 0
        self._busy_area_s = 0.0
        self._last_change: float | None = None
        self._first_start: float | None = None
        self.queue_waits_ms: dict[str, list[float]] = {"agent": [], "verify": []}

    def _mark(self, delta: int) -> None:
        now = perf_counter()
        if self._first_start is None:
            self._first_start = now
        if self._last_change is not None:
            self._busy_area_s += self._busy * (now - self._last_change)
        self._last_change = now
        self._busy += delta
        self.peak_busy = max(self.peak_busy, self._busy)

    async def _with_slot(self, kind: str, fn: Callable[[], Awaitable[T]]) -> T:
        enqueued = perf_counter()
        async with self._sem:
            self.queue_waits_ms[kind].append((perf_counter() - enqueued) * 1000.0)
            self._mark(+1)
            try:
                return await fn()
            finally:
                self._mark(-1)

    async def run_agent_phase(self, task_id: str, **kwargs: Any) -> dict[str, Any]:
        """领取槽位运行 Agent，任务挂起到 WAITING_APPROVAL 时归还槽位。"""
        return await self._with_slot(
            "agent", lambda: self.orchestrator.execute_until_approval(task_id, **kwargs)
        )

    async def run_verify_phase(self, approval_id: str, **kwargs: Any) -> dict[str, Any]:
        """审批通过后重新领取槽位，在沙箱热池做基线差分验收。

        领槽位前先做一次廉价的版本预检：审批单已被别人处理时直接返回冲突，不占用槽位；
        预检之后仍可能并发，最终以数据库里的 version CAS 为准。
        """
        ap = await asyncio.to_thread(self.orchestrator.store.get_patch_approval, approval_id)
        expected = kwargs.get("expected_version")
        if ap is not None and (ap["status"] != "PENDING" or (expected is not None and ap["version"] != expected)):
            raise OptimisticLockConflictError(f"补丁提案 {approval_id} 已被其他成员处理或版本不匹配")
        return await self._with_slot(
            "verify", lambda: self.orchestrator.decide_approval_and_resume(approval_id, **kwargs)
        )

    def stats(self) -> dict[str, Any]:
        # 统计区间 = 第一次领槽位到最后一次归还槽位，不包含调用 stats() 之前的空闲时间
        wall_s = (
            (self._last_change - self._first_start)
            if (self._first_start is not None and self._last_change is not None)
            else 0.0
        )
        out: dict[str, Any] = {
            "slots": self.slots,
            "peak_busy_slots": self.peak_busy,
            "busy_slot_seconds": round(self._busy_area_s, 2),
            "wall_seconds": round(wall_s, 2),
            "slot_utilization": round(self._busy_area_s / (self.slots * wall_s), 4) if wall_s > 0 else 0.0,
        }
        for kind, waits in self.queue_waits_ms.items():
            out[f"{kind}_queue_wait_ms"] = {
                "count": len(waits),
                "p50": round(median(waits), 2) if waits else 0.0,
                "p95": _pct(waits, 0.95),
                "max": round(max(waits), 2) if waits else 0.0,
            }
        return out
