"""预热沙箱：空闲久了被清掉的容器不能让验收失败；被强杀的后端留下的容器会被回收。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from bit_agent.cloud.sandbox_pool import SandboxPoolManager
from tests.test_agent_loop_and_budget import _docker_ok


@pytest.mark.skipif(not _docker_ok(), reason="需要 Docker")
def test_expired_warm_container_is_replaced_not_failed(tmp_path: Path) -> None:
    (tmp_path / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    async def scenario() -> None:
        pool = SandboxPoolManager(pool_size=1, pool_namespace="stale_test", max_idle_age_s=1)
        await pool.start()
        try:
            await asyncio.sleep(2.5)
            # 巡检把过期的空闲容器删掉了，但它还在本进程的可用队列里（夜里没人用就是这样）
            assert await pool.reap_expired_or_orphan_containers() == 1
            r = await pool.execute_in_warm_pool(tmp_path, ["python", "-c", "print('hi')"], timeout_s=30)
            assert r.exit_code == 0 and "hi" in r.stdout
        finally:
            await pool.close()

    asyncio.run(scenario())


@pytest.mark.skipif(not _docker_ok(), reason="需要 Docker")
def test_leased_container_deleted_by_peer_is_retried(tmp_path: Path) -> None:
    """领到的容器恰好被另一台后端的巡检删掉：换一个新容器重试，不让验收失败。"""

    async def scenario() -> None:
        pool = SandboxPoolManager(pool_size=1, pool_namespace="peer_test", max_idle_age_s=600)
        await pool.start()
        try:
            slot = pool._idle_queue.get_nowait()  # noqa: SLF001
            await asyncio.to_thread(pool._destroy_container_sync, slot.container_name)  # noqa: SLF001
            pool._idle_queue.put_nowait(slot)  # noqa: SLF001
            r = await pool.execute_in_warm_pool(tmp_path, ["python", "-c", "print('ok')"], timeout_s=30)
            assert r.exit_code == 0 and "ok" in r.stdout
        finally:
            await pool.close()

    asyncio.run(scenario())
