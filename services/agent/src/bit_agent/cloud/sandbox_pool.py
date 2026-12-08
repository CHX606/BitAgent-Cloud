"""Docker 禁网容器沙箱预热池调度器（SandboxPoolManager）。

硬性安全边界：
1. `--network none`：彻底切断容器外网与宿主机回环网络访问；
2. `--cpus=1.0 --memory=512m --memory-swap=512m --pids-limit=64`：限制 CPU、OOM 内存与 Fork 炸弹；
3. `--read-only` 根文件系统 + `--security-opt=no-new-privileges`；
4. 非 root 低权限执行：测试与验证命令强制以 `10001:10001` (sandbox 用户) 执行；
5. 防篡改配置锁定：向沙箱投递工作区时，`.git` 目录与 `pyproject.toml` / `pytest.ini` / `ruff.toml` / `setup.cfg` / `.flake8`
   强制设为 `0:0`（root 所有）且只读权限（文件 0444 / 目录 0555），杜绝恶意代码或失控脚本篡改测试配置作弊；
6. 用完即毁 + 异步补池 + 孤儿巡检：每次领用热容器执行完毕后立即 `docker rm -f` 销毁并异步补充新热容器，后台协程定期清理超时孤儿容器。
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import io
import os
from pathlib import Path
import secrets
import subprocess
import tarfile
import time
from time import perf_counter
from typing import Any

from bit_agent.cloud.paths import load_cloud_env

load_cloud_env()

PROTECTED_CONFIG_FILENAMES = frozenset(
    {
        "pyproject.toml",
        "pytest.ini",
        "setup.cfg",
        "tox.ini",
        "ruff.toml",
        ".ruff.toml",
        ".flake8",
        ".importlinter",
    }
)


@dataclass(frozen=True)
class WarmContainerSlot:
    container_id: str
    container_name: str
    created_at_mono: float
    image: str


@dataclass(frozen=True)
class SandboxRunResult:
    mode: str  # "warm_pool" | "cold_run"
    container_name: str
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    oom_killed: bool
    duration_ms: float
    lease_acquire_ms: float = 0.0
    stage_workspace_ms: float = 0.0
    exec_command_ms: float = 0.0
    start_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_hardened_workspace_tar(workspace_dir: Path) -> bytes:
    """将工作区打包为内存 tar 流：对 .git 与测试/检查配置文件强制写入 root(0:0) 只读权限，普通源码赋予 sandbox(10001:10001)。"""
    buf = io.BytesIO()
    ws_root = workspace_dir.resolve()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for dirpath, dirnames, filenames in os.walk(ws_root):
            # 跳过庞大且与沙箱内 Linux Python 无关的宿主机缓存目录
            dirnames[:] = [
                d
                for d in dirnames
                if d not in {".venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
            ]
            rel_dir = Path(dirpath).relative_to(ws_root)
            rel_parts = rel_dir.parts

            if rel_parts:
                is_git_dir = rel_parts[0] == ".git"
                dir_info = tarfile.TarInfo(name=rel_dir.as_posix())
                dir_info.type = tarfile.DIRTYPE
                dir_info.mtime = int(time.time())
                if is_git_dir:
                    dir_info.uid = 0
                    dir_info.gid = 0
                    dir_info.mode = 0o555
                else:
                    dir_info.uid = 10001
                    dir_info.gid = 10001
                    dir_info.mode = 0o755
                tf.addfile(dir_info)

            for fname in filenames:
                fpath = Path(dirpath) / fname
                if fpath.is_symlink():
                    continue
                rel_file = fpath.relative_to(ws_root)
                fparts = rel_file.parts
                is_protected = (
                    (len(fparts) > 0 and fparts[0] == ".git")
                    or fname.lower() in PROTECTED_CONFIG_FILENAMES
                )
                raw_bytes = fpath.read_bytes()
                finfo = tarfile.TarInfo(name=rel_file.as_posix())
                finfo.size = len(raw_bytes)
                finfo.mtime = int(time.time())
                if is_protected:
                    finfo.uid = 0
                    finfo.gid = 0
                    finfo.mode = 0o444
                else:
                    finfo.uid = 10001
                    finfo.gid = 10001
                    finfo.mode = 0o644
                tf.addfile(finfo, io.BytesIO(raw_bytes))
    return buf.getvalue()


def _docker_cmd(args: list[str], *, input_bytes: bytes | None = None, timeout_s: float = 30.0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["docker", *args],
        input=input_bytes,
        capture_output=True,
        timeout=timeout_s,
        check=False,
    )


def _inspect_oom_killed(container_name_or_id: str) -> bool:
    proc = _docker_cmd(
        ["inspect", "-f", "{{.State.OOMKilled}}", container_name_or_id],
        timeout_s=5.0,
    )
    return proc.stdout.decode("utf-8", errors="replace").strip().lower() == "true"


class SandboxPoolManager:
    """常驻维护受限 Docker 预热容器池，提供百毫秒级领用执行、用后即毁与孤儿容器自动清道夫。"""

    def __init__(
        self,
        *,
        image: str | None = None,
        pool_size: int | None = None,
        cpus: str = "1.0",
        memory: str = "512m",
        pids_limit: int = 64,
        max_idle_age_s: float = 600.0,
        pool_namespace: str = "default",
    ) -> None:
        self.image = (image or os.getenv("BITAGENT_SANDBOX_IMAGE") or "bitagent-sandbox:py-node").strip()
        self.pool_size = int(
            pool_size if pool_size is not None else os.getenv("BITAGENT_WARM_POOL_SIZE", "3")
        )
        self.cpus = cpus
        self.memory = memory
        self.pids_limit = pids_limit
        self.max_idle_age_s = max_idle_age_s
        self.pool_namespace = pool_namespace

        self._idle_queue: asyncio.Queue[WarmContainerSlot] = asyncio.Queue()
        self._busy_containers: dict[str, float] = {}
        self._replenish_tasks: set[asyncio.Task[None]] = set()
        self._reaper_task: asyncio.Task[None] | None = None
        self._closed = False
        self._total_warm_leases = 0
        self._total_destroyed = 0
        self._orphans_reaped = 0

    def _base_security_flags(self, container_name: str, *, ttl_label_epoch: int) -> list[str]:
        return [
            "--name",
            container_name,
            "--network",
            "none",
            f"--cpus={self.cpus}",
            f"--memory={self.memory}",
            f"--memory-swap={self.memory}",
            f"--pids-limit={self.pids_limit}",
            "--security-opt=no-new-privileges",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=64m,mode=1777",
            "--tmpfs",
            "/sandbox:rw,exec,nosuid,nodev,size=128m,mode=0755",
            "--label",
            "bitagent.sandbox=true",
            "--label",
            f"bitagent.ns={self.pool_namespace}",
            "--label",
            f"bitagent.expires_at={ttl_label_epoch}",
        ]

    def _spawn_warm_container_sync(self) -> WarmContainerSlot:
        cname = f"ba-warm-{self.pool_namespace}-{secrets.token_hex(4)}"
        exp_epoch = int(time.time() + self.max_idle_age_s)
        args = [
            "run",
            "-d",
            *self._base_security_flags(cname, ttl_label_epoch=exp_epoch),
            self.image,
            "sleep",
            "3600",
        ]
        proc = _docker_cmd(args, timeout_s=25.0)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"启动预热沙箱容器失败：{err}")
        cid = proc.stdout.decode("utf-8", errors="replace").strip()
        return WarmContainerSlot(
            container_id=cid,
            container_name=cname,
            created_at_mono=time.monotonic(),
            image=self.image,
        )

    def _destroy_container_sync(self, name_or_id: str) -> None:
        _docker_cmd(["rm", "-f", "-v", name_or_id], timeout_s=15.0)

    async def start(self) -> None:
        """并发预热常驻容器池并启动后台超时孤儿巡检器。"""
        self._closed = False
        slots = await asyncio.gather(
            *(asyncio.to_thread(self._spawn_warm_container_sync) for _ in range(self.pool_size))
        )
        for sl in slots:
            await self._idle_queue.put(sl)
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._reaper_loop())

    async def close(self) -> None:
        self._closed = True
        if self._reaper_task:
            self._reaper_task.cancel()
            await asyncio.gather(self._reaper_task, return_exceptions=True)
        for t in list(self._replenish_tasks):
            t.cancel()
        if self._replenish_tasks:
            await asyncio.gather(*self._replenish_tasks, return_exceptions=True)

        to_destroy: list[str] = list(self._busy_containers.keys())
        while not self._idle_queue.empty():
            sl = self._idle_queue.get_nowait()
            to_destroy.append(sl.container_name)
        if to_destroy:
            await asyncio.gather(
                *(asyncio.to_thread(self._destroy_container_sync, c) for c in to_destroy),
                return_exceptions=True,
            )
            self._total_destroyed += len(to_destroy)
        self._busy_containers.clear()

    def _trigger_async_replenish(self) -> None:
        if self._closed:
            return

        async def _replenish() -> None:
            try:
                slot = await asyncio.to_thread(self._spawn_warm_container_sync)
                if self._closed:
                    await asyncio.to_thread(self._destroy_container_sync, slot.container_name)
                else:
                    await self._idle_queue.put(slot)
            except Exception:
                pass

        task = asyncio.create_task(_replenish())
        self._replenish_tasks.add(task)
        task.add_done_callback(self._replenish_tasks.discard)

    async def reap_expired_or_orphan_containers(self) -> int:
        """扫描 Docker 中带有当前池命名空间标签但已超过存活上限的孤儿容器并强制清理。"""
        proc = await asyncio.to_thread(
            _docker_cmd,
            [
                "ps",
                "-a",
                "--filter",
                "label=bitagent.sandbox=true",
                "--filter",
                f"label=bitagent.ns={self.pool_namespace}",
                "--format",
                "{{.Names}}\t{{.Label \"bitagent.expires_at\"}}",
            ],
            timeout_s=10.0,
        )
        if proc.returncode != 0:
            return 0
        now_epoch = int(time.time())
        reaped = 0
        for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            cname, _, exp_str = line.partition("\t")
            try:
                exp_val = int(exp_str.strip())
            except ValueError:
                continue
            if exp_val <= now_epoch and cname not in self._busy_containers:
                await asyncio.to_thread(self._destroy_container_sync, cname)
                reaped += 1
        self._orphans_reaped += reaped
        return reaped

    async def _reaper_loop(self) -> None:
        while not self._closed:
            try:
                await asyncio.sleep(30.0)
                await self.reap_expired_or_orphan_containers()
            except asyncio.CancelledError:
                break
            except Exception:
                continue

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "image": self.image,
            "target_pool_size": self.pool_size,
            "warm_idle_count": self._idle_queue.qsize(),
            "busy_count": len(self._busy_containers),
            "replenishing_count": len(self._replenish_tasks),
            "total_warm_leases": self._total_warm_leases,
            "total_destroyed": self._total_destroyed,
            "orphans_reaped": self._orphans_reaped,
            "limits": {
                "network": "none",
                "cpus": self.cpus,
                "memory": self.memory,
                "pids_limit": self.pids_limit,
                "user": "10001:10001",
                "read_only_rootfs": True,
            },
        }

    def _stage_and_exec_in_container_sync(
        self,
        *,
        container_name: str,
        tar_bytes: bytes,
        command: list[str],
        timeout_s: float,
    ) -> tuple[int, str, str, bool, bool, float, float]:
        # Step 1: 以 root 在 /sandbox/job 创建目录并解包带权限锁的 tar（普通文件属 10001，.git 与配置文件属 0:0 0444）
        t_stage0 = perf_counter()
        stage_proc = _docker_cmd(
            [
                "exec",
                "-i",
                "-u",
                "0:0",
                container_name,
                "sh",
                "-c",
                "mkdir -p /sandbox/job && chown 0:0 /sandbox/job && chmod 0555 /sandbox && chmod 0755 /sandbox/job && tar -xf - -C /sandbox/job && chmod 0555 /sandbox/job",
            ],
            input_bytes=tar_bytes,
            timeout_s=20.0,
        )
        if stage_proc.returncode != 0:
            err = stage_proc.stderr.decode("utf-8", errors="replace")
            raise RuntimeError(f"向沙箱投递只读保护工作区失败：{err}")
        stage_ms = round((perf_counter() - t_stage0) * 1000.0, 2)

        # Step 2: 降权至非 root 10001:10001 且丢弃特权执行受控验证命令
        t_exec0 = perf_counter()
        exec_args = [
            "exec",
            "-u",
            "10001:10001",
            "-w",
            "/sandbox/job",
            "-e",
            "HOME=/tmp",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            "PYTEST_ADDOPTS=-o cache_dir=/tmp/pytest_cache",
            "-e",
            "RUFF_CACHE_DIR=/tmp/ruff_cache",
            container_name,
            *command,
        ]
        try:
            proc = _docker_cmd(exec_args, timeout_s=timeout_s)
            exec_ms = round((perf_counter() - t_exec0) * 1000.0, 2)
            rc = int(proc.returncode)
            stdout = proc.stdout.decode("utf-8", errors="replace")
            stderr = proc.stderr.decode("utf-8", errors="replace")
            oom = rc == 137 or _inspect_oom_killed(container_name)
            return rc, stdout, stderr, False, oom, stage_ms, exec_ms
        except subprocess.TimeoutExpired:
            exec_ms = round((perf_counter() - t_exec0) * 1000.0, 2)
            return 124, "", f"[SANDBOX_TIMEOUT] 命令超过 {timeout_s}s 限制已被销毁强杀", True, False, stage_ms, exec_ms

    async def execute_in_warm_pool(
        self,
        workspace_dir: str | Path,
        command: list[str],
        *,
        timeout_s: float = 25.0,
    ) -> SandboxRunResult:
        """从预热池秒级领用热容器执行验证，结束后立即销毁容器并异步补池。"""
        overall_start = perf_counter()
        tar_bytes = await asyncio.to_thread(build_hardened_workspace_tar, Path(workspace_dir))

        t_lease0 = perf_counter()
        try:
            slot = await asyncio.wait_for(self._idle_queue.get(), timeout=2.0)
        except TimeoutError:
            # 池瞬时耗尽时按需临时拉起一个受限容器兜底
            slot = await asyncio.to_thread(self._spawn_warm_container_sync)
        lease_ms = round((perf_counter() - t_lease0) * 1000.0, 2)

        self._busy_containers[slot.container_name] = time.monotonic()
        self._total_warm_leases += 1
        # 领用瞬间立即异步后台补充新热容器，隐藏冷启动开销
        self._trigger_async_replenish()

        try:
            rc, stdout, stderr, timed_out, oom, stage_ms, exec_ms = await asyncio.to_thread(
                self._stage_and_exec_in_container_sync,
                container_name=slot.container_name,
                tar_bytes=tar_bytes,
                command=command,
                timeout_s=timeout_s,
            )
            total_ms = round((perf_counter() - overall_start) * 1000.0, 2)
            return SandboxRunResult(
                mode="warm_pool",
                container_name=slot.container_name,
                exit_code=rc,
                stdout=stdout,
                stderr=stderr,
                timed_out=timed_out,
                oom_killed=oom,
                duration_ms=total_ms,
                lease_acquire_ms=lease_ms,
                stage_workspace_ms=stage_ms,
                exec_command_ms=exec_ms,
            )
        finally:
            self._busy_containers.pop(slot.container_name, None)
            self._total_destroyed += 1
            # 用完即毁（异步回收以缩短调用方尾延迟，但确保容器彻底销毁）
            asyncio.create_task(asyncio.to_thread(self._destroy_container_sync, slot.container_name))

    async def execute_cold_docker_run(
        self,
        workspace_dir: str | Path,
        command: list[str],
        *,
        timeout_s: float = 35.0,
    ) -> SandboxRunResult:
        """对照基准：每次执行全新冷启动一个容器（docker create + start + exec + rm），用于实测预热池加速比。"""
        overall_start = perf_counter()
        tar_bytes = await asyncio.to_thread(build_hardened_workspace_tar, Path(workspace_dir))
        t_boot0 = perf_counter()
        slot = await asyncio.to_thread(self._spawn_warm_container_sync)
        boot_ms = round((perf_counter() - t_boot0) * 1000.0, 2)
        try:
            rc, stdout, stderr, timed_out, oom, stage_ms, exec_ms = await asyncio.to_thread(
                self._stage_and_exec_in_container_sync,
                container_name=slot.container_name,
                tar_bytes=tar_bytes,
                command=command,
                timeout_s=timeout_s,
            )
            await asyncio.to_thread(self._destroy_container_sync, slot.container_name)
            total_ms = round((perf_counter() - overall_start) * 1000.0, 2)
            return SandboxRunResult(
                mode="cold_run",
                container_name=slot.container_name,
                exit_code=rc,
                stdout=stdout,
                stderr=stderr,
                timed_out=timed_out,
                oom_killed=oom,
                duration_ms=total_ms,
                lease_acquire_ms=boot_ms,
                stage_workspace_ms=stage_ms,
                exec_command_ms=exec_ms,
            )
        except Exception as exc:
            await asyncio.to_thread(self._destroy_container_sync, slot.container_name)
            return SandboxRunResult(
                mode="cold_run",
                container_name=slot.container_name,
                exit_code=-1,
                stdout="",
                stderr=str(exc),
                timed_out=False,
                oom_killed=False,
                duration_ms=round((perf_counter() - overall_start) * 1000.0, 2),
                start_error=str(exc),
            )
