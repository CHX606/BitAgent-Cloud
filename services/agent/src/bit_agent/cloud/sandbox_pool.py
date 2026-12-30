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
import logging
from pathlib import Path
import secrets
import subprocess
import tarfile
import time
from time import perf_counter
from typing import Any

from bit_agent.cloud.paths import load_cloud_env

load_cloud_env()

log = logging.getLogger(__name__)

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


def build_hardened_workspace_tar(workspace_dir: Path, *, skip: Any = None) -> bytes:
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
                if skip is not None and skip(rel_file.as_posix()):
                    continue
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


# 宽松模式下装依赖、跑命令、跑测试共用一个家目录：各语言的缓存和工具装一次就都看得到
FULL_HOME = "/sandbox/home"
FULL_PATH = f"{FULL_HOME}/.local/bin:{FULL_HOME}/.cargo/bin:/usr/local/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def _sandbox_env() -> dict[str, str]:
    """BITAGENT_SANDBOX_ENV="K=V;K=V"：带进沙箱的环境变量，比如国内的 pip / npm 镜像地址、代理。不要放密钥。"""
    out = {}
    for item in os.getenv("BITAGENT_SANDBOX_ENV", "").split(";"):
        k, eq, v = item.strip().partition("=")
        if eq and k.replace("_", "a").isalnum():
            out[k] = v
    return out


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
        full: bool = False,
        network: str = "none",
    ) -> None:
        """full：给真实项目用的宽松环境（可写、内存大、能装东西、默认联网），代码能不能进主干由审批把关；
        默认是严格模式：断网、只读、小内存。"""
        self.full = full
        self.network = network
        if full:
            cpus = os.getenv("BITAGENT_SANDBOX_CPUS", "").strip() or "2"
            memory = os.getenv("BITAGENT_SANDBOX_MEMORY", "").strip() or "2g"
            pids_limit = 1024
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
        self._mine: set[str] = set()  # 这个进程建的；别的后端建的可能正在跑验收
        # 别的后端的容器过期后再等这么久才清：领用时快到期、又跑满验收时限的，这时也该跑完了
        self.foreign_grace_s = float(os.getenv("BITAGENT_VERIFY_TIMEOUT_SECONDS", "600")) + 120.0
        self._replenish_tasks: set[asyncio.Task[None]] = set()
        self._reaper_task: asyncio.Task[None] | None = None
        self._closed = False
        self._total_warm_leases = 0
        self._total_destroyed = 0
        self._orphans_reaped = 0

    def _base_security_flags(self, container_name: str, *, ttl_label_epoch: int, network: str = "") -> list[str]:
        flags = [
            "--name",
            container_name,
            "--network",
            network or self.network,
            f"--cpus={self.cpus}",
            f"--memory={self.memory}",
            f"--memory-swap={self.memory}",
            f"--pids-limit={self.pids_limit}",
            "--security-opt=no-new-privileges",
            "--label",
            "bitagent.sandbox=true",
            "--label",
            f"bitagent.ns={self.pool_namespace}",
            "--label",
            f"bitagent.expires_at={ttl_label_epoch}",
        ]
        if not self.full:
            return [
                *flags, "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m,mode=1777",
                "--tmpfs", "/sandbox:rw,exec,nosuid,nodev,size=128m,mode=0755",
            ]
        extra = {"CI": "true", "HOME": FULL_HOME, "PATH": FULL_PATH, **_sandbox_env()}
        return [*flags, *(x for k, v in extra.items() for x in ("-e", f"{k}={v}"))]

    def spawn_container(self, *, prefix: str, network: str, life_s: float, image: str | None = None) -> str:
        """起一个指定镜像、指定联网方式的容器，返回名字；用完由调用方删，忘了删的到期由巡检清掉。"""
        cname = f"{prefix}-{self.pool_namespace}-{secrets.token_hex(4)}"
        args = ["run", "-d", "--rm", *self._base_security_flags(cname, ttl_label_epoch=int(time.time() + life_s), network=network),
                image or self.image, "sleep", str(int(life_s) + 600)]
        proc = _docker_cmd(args, timeout_s=60.0)
        if proc.returncode != 0:
            raise RuntimeError("启动容器失败：" + proc.stderr.decode("utf-8", errors="replace").strip()[-300:])
        self._mine.add(cname)
        self._busy_containers[cname] = time.monotonic()
        return cname

    def _spawn_warm_container_sync(self) -> WarmContainerSlot:
        cname = f"ba-warm-{self.pool_namespace}-{secrets.token_hex(4)}"
        exp_epoch = int(time.time() + self.max_idle_age_s)
        args = [
            "run",
            "-d",
            "--rm",  # 后端全被强杀、没人巡检时，sleep 到点容器自己消失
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
        self._mine.add(cname)
        return WarmContainerSlot(
            container_id=cid,
            container_name=cname,
            created_at_mono=time.monotonic(),
            image=self.image,
        )

    def _destroy_container_sync(self, name_or_id: str) -> None:
        _docker_cmd(["rm", "-f", "-v", name_or_id], timeout_s=15.0)
        self._mine.discard(name_or_id)
        self._busy_containers.pop(name_or_id, None)

    async def start(self) -> None:
        """并发预热常驻容器池并启动后台超时孤儿巡检器。"""
        self._closed = False
        # 巡检先起来：Docker 还没启动时预热会失败，之后由巡检把池子补满
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._reaper_loop())
        slots = await asyncio.gather(
            *(asyncio.to_thread(self._spawn_warm_container_sync) for _ in range(self.pool_size)), return_exceptions=True
        )
        failed = [s for s in slots if isinstance(s, BaseException)]
        for sl in slots:
            if isinstance(sl, WarmContainerSlot):
                await self._idle_queue.put(sl)
        if failed:
            log.warning("预热沙箱有 %d 个没建成，稍后自动重试：%s", len(failed), failed[0])

    def top_up(self) -> int:
        """池子不满就补：Docker 重启过、或补充时失败过，不会从此少一个。"""
        missing = self.pool_size - self._idle_queue.qsize() - len(self._replenish_tasks)
        for _ in range(max(0, missing)):
            self._trigger_async_replenish()
        return max(0, missing)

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
            except Exception as exc:  # noqa: BLE001
                log.warning("补充预热沙箱失败，稍后自动重试：%s", exc)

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
            # 只知道自己的容器忙不忙；别的后端的多等一会儿，免得把人家正在跑的验收杀掉
            due = exp_val if cname in self._mine else exp_val + self.foreign_grace_s
            if due <= now_epoch and cname not in self._busy_containers:
                await asyncio.to_thread(self._destroy_container_sync, cname)
                reaped += 1
        self._orphans_reaped += reaped
        return reaped

    def refresh_stale_idle(self) -> int:
        """把快到存活上限的空闲容器换成新的：没人用的时候（夜里、周末）池子也保持是热的。"""
        keep: list[WarmContainerSlot] = []
        stale = 0
        while not self._idle_queue.empty():
            slot = self._idle_queue.get_nowait()
            if time.monotonic() - slot.created_at_mono < self.max_idle_age_s * 0.8:
                keep.append(slot)
            else:
                stale += 1
                asyncio.create_task(asyncio.to_thread(self._destroy_container_sync, slot.container_name))
                self._total_destroyed += 1
        for slot in keep:
            self._idle_queue.put_nowait(slot)
        for _ in range(stale):
            self._trigger_async_replenish()
        return stale

    async def _reaper_loop(self) -> None:
        while not self._closed:
            try:
                await asyncio.sleep(30.0)
                await self.reap_expired_or_orphan_containers()
                self.refresh_stale_idle()
                self.top_up()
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
                "network": self.network,
                "cpus": self.cpus,
                "memory": self.memory,
                "pids_limit": self.pids_limit,
                "user": "10001:10001",
                "read_only_rootfs": not self.full,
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
                # 宽松模式：项目根目录能写（测试常要生成文件），加粘滞位，属于 root 的测试配置照样删不掉、换不掉
                "mkdir -p /sandbox/job /sandbox/home && chmod 1777 /sandbox/home && chown 0:0 /sandbox/job && chmod 0755 /sandbox /sandbox/job && tar -xf - -C /sandbox/job && chmod 1777 /sandbox/job"
                if self.full else
                "mkdir -p /sandbox/job && chown 0:0 /sandbox/job && chmod 0555 /sandbox && chmod 0755 /sandbox/job && tar -xf - -C /sandbox/job && chmod 0555 /sandbox/job",
            ],
            input_bytes=tar_bytes,
            timeout_s=120.0 if self.full else 20.0,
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
            f"HOME={FULL_HOME if self.full else '/tmp'}",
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

    async def _lease_fresh_slot(self) -> WarmContainerSlot:
        """从预热池领一个还没过期的容器。

        预热容器带有存活上限（max_idle_age_s），到期会被巡检删掉；空闲久了（夜里、周末）队列里的
        可能已经不在了。接近到期的直接丢掉换下一个；池里没有就临时拉起一个。
        """
        while True:
            try:
                slot = await asyncio.wait_for(self._idle_queue.get(), timeout=2.0)
            except TimeoutError:
                # 池瞬时耗尽时按需临时拉起一个受限容器兜底
                return await asyncio.to_thread(self._spawn_warm_container_sync)
            if time.monotonic() - slot.created_at_mono < self.max_idle_age_s * 0.9:
                return slot
            asyncio.create_task(asyncio.to_thread(self._destroy_container_sync, slot.container_name))
            self._total_destroyed += 1
            self._trigger_async_replenish()

    async def execute_in_warm_pool(
        self,
        workspace_dir: str | Path,
        command: list[str],
        *,
        timeout_s: float = 25.0,
        image: str | None = None,
        network: str | None = None,
    ) -> SandboxRunResult:
        """从预热池秒级领用热容器执行验证，结束后立即销毁容器并异步补池。"""
        overall_start = perf_counter()
        tar_bytes = await asyncio.to_thread(build_hardened_workspace_tar, Path(workspace_dir))

        t_lease0 = perf_counter()
        # 项目有自己的环境、或联网方式和预热的不一样：现起一个（约半秒），预热的容器用不上
        special = bool(image) or bool(network and network != self.network)
        if special:
            cname = await asyncio.to_thread(self.spawn_container, prefix="ba-run", network=network or self.network, life_s=timeout_s + 300, image=image)
            slot = WarmContainerSlot(container_id=cname, container_name=cname, created_at_mono=time.monotonic(), image=image or self.image)
        else:
            slot = await self._lease_fresh_slot()
        lease_ms = round((perf_counter() - t_lease0) * 1000.0, 2)

        self._busy_containers[slot.container_name] = time.monotonic()
        self._total_warm_leases += 1
        # 领用瞬间立即异步后台补充新热容器，隐藏冷启动开销
        if not special:
            self._trigger_async_replenish()

        try:
            try:
                rc, stdout, stderr, timed_out, oom, stage_ms, exec_ms = await asyncio.to_thread(
                    self._stage_and_exec_in_container_sync,
                    container_name=slot.container_name,
                    tar_bytes=tar_bytes,
                    command=command,
                    timeout_s=timeout_s,
                )
            except RuntimeError as exc:
                if special or "No such container" not in str(exc):
                    raise
                # 领到的容器已被清理（比如过期后被另一台后端的巡检删掉）：换一个新容器重试一次
                self._busy_containers.pop(slot.container_name, None)
                slot = await asyncio.to_thread(self._spawn_warm_container_sync)
                self._busy_containers[slot.container_name] = time.monotonic()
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
