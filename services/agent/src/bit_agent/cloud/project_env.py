"""项目的运行环境：自动认出依赖怎么装，装好后存成镜像，同样的依赖只装一次。

以前沙箱断网、依赖要人手工打进镜像，真实项目几乎都跑不了测试。现在：
- 按仓库里的清单文件判断怎么装（npm / pnpm / yarn、pip / uv、Go、Rust、Java）；判断不对就在项目设置里填安装命令；
- 装好的环境存成 `bitagent-env:<摘要>`，摘要由基础镜像、安装命令和清单文件的内容算出来：
  依赖没变就直接用，某个任务改了依赖，它自己用新环境，别的任务不受影响；
- 装的时候总是联网；Agent 跑命令和测试时联不联网看项目设置（默认联网）；
- 没装成不拦着：退回基础环境继续跑，并把原因附在输出里，Agent 和人都看得到。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import hashlib
import logging
import os
from pathlib import Path
import secrets
import time
from typing import Any

from bit_agent.cloud.disclosure import PrivateFiles
from bit_agent.cloud.sandbox_pool import SandboxPoolManager, SandboxRunResult, _docker_cmd, build_hardened_workspace_tar

log = logging.getLogger(__name__)

IMAGE = "bitagent-env"
KEEP_PER_PROJECT = 4
FAILED_FOR_S = 600.0
SKIP = {
    ".git", ".github", "node_modules", ".venv", "venv", "__pycache__", "vendor", "target", "dist", "build", "third_party",
    # 示例、文档、测试数据里的清单不是项目自己的依赖
    "example", "examples", "docs", "doc", "website", "benchmark", "benchmarks", "fixtures", "testdata", "templates", "test", "tests",
}
# 内容变了就要重装的文件
MANIFESTS = (
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", "yarn.lock", ".npmrc",
    "pyproject.toml", "uv.lock", "poetry.lock", "setup.py", "setup.cfg", "Pipfile.lock", "requirements*.txt", "requirements/*.txt",
    "go.mod", "go.sum", "Cargo.toml", "Cargo.lock", "pom.xml", "build.gradle", "build.gradle.kts",
)


def setup_timeout() -> float:
    try:
        return max(60.0, float(os.getenv("BITAGENT_SETUP_TIMEOUT_SECONDS", "") or 900))
    except ValueError:
        return 900.0


@dataclass(frozen=True)
class EnvSpec:
    command: str
    key: str


# Debian 自带的 Go、Rust 太旧，很多项目直接编译不了：装官方最新版（国内连不上时换官方的国内站点）
_GO = (
    "(for h in go.dev/dl golang.google.cn/dl; do v=$(curl -fsSL --max-time 20 \"https://${h%/dl}/VERSION?m=text\" | head -1) && "
    "curl -fsSL \"https://$h/$v.linux-$(dpkg --print-architecture).tar.gz\" | tar -xz -C /usr/local && break; done; command -v go)"
)
_RUST = "(curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal --component clippy,rustfmt; command -v cargo)"


def _node(d: Path) -> str:
    if (d / "pnpm-lock.yaml").is_file():
        return "corepack enable && pnpm install --frozen-lockfile"
    if (d / "yarn.lock").is_file():
        return "corepack enable && (yarn install --immutable || yarn install --frozen-lockfile)"
    if (d / "package-lock.json").is_file() or (d / "npm-shrinkwrap.json").is_file():
        return "npm ci --no-audit --no-fund || npm install --no-audit --no-fund"
    return "npm install --no-audit --no-fund"


def _python(d: Path) -> list[str]:
    reqs = [p for p in sorted(d.glob("requirements*.txt")) + sorted((d / "requirements").glob("*.txt")) if p.is_file()]
    cmds = []
    if reqs:
        cmds.append("pip install --no-cache-dir " + " ".join(f"-r '{p.relative_to(d).as_posix()}'" for p in reqs))
    text = (d / "pyproject.toml").read_text(encoding="utf-8", errors="replace") if (d / "pyproject.toml").is_file() else ""
    if "[project]" in text or "[tool.poetry]" in text or (d / "setup.py").is_file():
        # 没有的 extra 只会警告；开发依赖写在 dependency-groups 里的另外装
        cmds.append("pip install --no-cache-dir -e '.[dev,test,tests,testing]' || pip install --no-cache-dir -e .")
    if "[dependency-groups]" in text:
        cmds += [f"pip install --no-cache-dir --group {g} || true" for g in ("dev", "test", "tests") if f"\n{g} =" in text or f"\n{g}=" in text]
    return cmds


def detect_setup(root: Path) -> str:
    """认不出要装什么时返回空字符串。根目录没有清单时往下找两层（前后端分目录的仓库）。"""

    def here(d: Path) -> list[str]:
        cmds = []
        pkg = (d / "package.json").read_text(encoding="utf-8", errors="replace") if (d / "package.json").is_file() else ""
        if '"dependencies"' in pkg or '"devDependencies"' in pkg:
            cmds.append(_node(d))
        cmds += _python(d)
        if (d / "go.mod").is_file():
            cmds.append(f"(command -v go || {_GO}) && go mod download")
        if (d / "Cargo.toml").is_file():
            cmds.append(f"(command -v cargo || {_RUST}) && cargo fetch")
        if (d / "pom.xml").is_file():
            cmds.append("(command -v mvn || (apt-get update && apt-get install -y default-jdk-headless maven)) && mvn -q -B dependency:go-offline")
        elif (d / "build.gradle").is_file() or (d / "build.gradle.kts").is_file():
            cmds.append("(command -v java || (apt-get update && apt-get install -y default-jdk-headless)) && ([ ! -f gradlew ] || sh ./gradlew --no-daemon dependencies)")
        return cmds

    lines = here(root)
    subs = [d for d in sorted(root.glob("*")) + sorted(root.glob("*/*")) if d.is_dir() and not SKIP & set(d.relative_to(root).parts)]
    done: list[Path] = []
    for d in subs:
        # npm / pnpm 工作区由根目录统一装；上一级已经处理过的不再单独装
        if any(d.is_relative_to(x) for x in done) or (lines and not _own_lock(d)):
            continue
        if cmds := here(d):
            done.append(d)
            lines += [f"(cd '{d.relative_to(root).as_posix()}' && {c})" for c in cmds]
        if len(done) >= 6:
            break
    return "\n".join(lines)


def _own_lock(d: Path) -> bool:
    return any((d / n).is_file() for n in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "go.mod")) or bool(list(d.glob("requirements*.txt")))


def _manifest_digest(root: Path) -> str:
    h = hashlib.sha256()
    dirs = [root, *(d for d in sorted(root.glob("*")) + sorted(root.glob("*/*")) if d.is_dir() and not SKIP & set(d.relative_to(root).parts))]
    for d in dirs:
        for pat in MANIFESTS:
            for p in sorted(d.glob(pat)):
                if p.is_file():
                    h.update(p.relative_to(root).as_posix().encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


class EnvBuilder:
    """建环境镜像。同一份依赖同时只装一次，其他人等着用。"""

    def __init__(self, pool: SandboxPoolManager) -> None:
        self.pool = pool
        self._locks: dict[str, asyncio.Lock] = {}
        self._failed: dict[str, tuple[float, str]] = {}
        self._base_id = ""

    def spec(self, root: Path, configured: str, salt: str = "") -> EnvSpec | None:
        command = configured.strip() or detect_setup(root)
        if not command:
            return None
        if not self._base_id:
            r = _docker_cmd(["image", "inspect", "-f", "{{.Id}}", self.pool.image], timeout_s=20)
            self._base_id = r.stdout.decode("utf-8", "replace").strip() if r.returncode == 0 else ""
        raw = "\0".join((self._base_id, command, _manifest_digest(root), salt))
        return EnvSpec(command=command, key=hashlib.sha256(raw.encode()).hexdigest()[:20])

    async def ensure(self, project_id: str, root: Path, spec: EnvSpec, hide: Any = None) -> tuple[str | None, str]:
        """返回 (镜像, 说明)。没装成时镜像为 None，说明里是原因。"""
        tag = f"{IMAGE}:{spec.key}"
        lock = self._locks.setdefault(spec.key, asyncio.Lock())
        async with lock:
            if (await asyncio.to_thread(_docker_cmd, ["image", "inspect", "-f", "{{.Id}}", tag], timeout_s=20)).returncode == 0:
                return tag, ""
            at, why = self._failed.get(spec.key, (0.0, ""))
            if why and time.monotonic() - at < FAILED_FOR_S:
                return None, why
            began = time.monotonic()
            why = await asyncio.to_thread(self._build, project_id, root, spec.command, tag, *([hide] if hide else []))
            if why:
                self._failed[spec.key] = (time.monotonic(), why)
                log.warning("项目 %s 的依赖没装成：%s", project_id, why[-500:])
                return None, why
            self._failed.pop(spec.key, None)
            log.info("项目 %s 的依赖装好了，用时 %.0f 秒", project_id, time.monotonic() - began)
            return tag, ""

    def _build(self, project_id: str, root: Path, command: str, tag: str, hide: Any = None) -> str:
        """成功返回空字符串，失败返回给人看的原因。"""
        name = ""
        try:
            limit = setup_timeout()
            name = self.pool.spawn_container(prefix="ba-env", network="bridge", life_s=limit + 300)
            tar = build_hardened_workspace_tar(root, skip=hide)  # 不许发给 AI 的文件也不能随依赖装进环境，终端用的是同一份
            r = _docker_cmd(["exec", "-i", name, "sh", "-c", "mkdir -p /sandbox/home /sandbox/job && tar -xf - --no-same-owner -C /sandbox/job && chmod -R u+w /sandbox/job"], input_bytes=tar, timeout_s=300)
            if r.returncode != 0:
                return "放代码进容器失败：" + r.stderr.decode("utf-8", "replace")[-300:]
            script = "set -e\n" + command
            r = _docker_cmd(
                ["exec", "-w", "/sandbox/job", "-e", "DEBIAN_FRONTEND=noninteractive", name, "timeout", "-k", "5", str(int(limit)), "bash", "-c", script],
                timeout_s=limit + 30,
            )
            out = (r.stdout + b"\n" + r.stderr).decode("utf-8", "replace").strip()
            if r.returncode != 0:
                return (f"超过 {int(limit)} 秒还没装完" if r.returncode in (124, 137) else f"退出码 {r.returncode}") + f"\n{out[-2500:]}"
            # 镜像里只留装出来的东西，代码每次运行时现放：不然别的分支删掉的文件会在这里“复活”
            clean = (
                "import os,sys\n"
                "for p in sys.stdin.buffer.read().split(b'\\0'):\n"
                "    if p and os.path.isfile(p): os.remove(p)\n"
                "for d,ds,fs in os.walk('.',topdown=False):\n"
                "    if 'node_modules' not in d and '.venv' not in d and d!='.' and not os.listdir(d): os.rmdir(d)\n"
            )
            names = b"\0".join(p.relative_to(root).as_posix().encode() for p in root.rglob("*") if p.is_file() and not {"node_modules", ".venv"} & set(p.relative_to(root).parts))
            _docker_cmd(["exec", "-i", "-w", "/sandbox/job", name, "python", "-c", clean], input_bytes=names, timeout_s=120)
            r = _docker_cmd(["exec", name, "sh", "-c", "rm -rf /sandbox/home/.npm/_cacache /sandbox/home/.cache/pip /var/lib/apt/lists/* /tmp/*; chown -R 10001:10001 /sandbox/job /sandbox/home"], timeout_s=300)
            r = _docker_cmd(["commit", "-c", "LABEL bitagent.env=true", "-c", f"LABEL bitagent.project={project_id}", name, tag], timeout_s=600)
            return "" if r.returncode == 0 else "保存环境失败：" + r.stderr.decode("utf-8", "replace")[-300:]
        except Exception as exc:  # noqa: BLE001 - 装依赖失败不能让任务跟着失败
            return str(exc)[-500:] or type(exc).__name__
        finally:
            if name:
                self.pool._destroy_container_sync(name)

    def forget_failures(self) -> None:
        self._failed.clear()


def prune_images() -> int:
    """每个项目只留最近几份环境：依赖改一次就多一份，不清理磁盘会一直涨。正在用的 docker 不让删，下次再说。"""
    r = _docker_cmd(["images", "--filter", "label=bitagent.env=true", "--format", "{{.ID}}\t{{.Repository}}:{{.Tag}}"], timeout_s=30)
    seen: dict[str, int] = {}
    removed = 0
    for line in r.stdout.decode("utf-8", "replace").splitlines():  # docker 按新旧排好了
        _id, _, tag = line.partition("\t")
        if not tag.startswith(f"{IMAGE}:"):
            continue
        pid = _docker_cmd(["image", "inspect", "-f", '{{index .Config.Labels "bitagent.project"}}', tag], timeout_s=20).stdout.decode().strip()
        seen[pid] = seen.get(pid, 0) + 1
        if seen[pid] > KEEP_PER_PROJECT and _docker_cmd(["rmi", tag], timeout_s=60).returncode == 0:
            removed += 1
    return removed


class ProjectSandbox:
    """某个项目的沙箱：先备好依赖再跑。用法和 SandboxPoolManager.execute_in_warm_pool 一样。"""

    def __init__(self, pool: SandboxPoolManager, envs: EnvBuilder, project: dict[str, Any]) -> None:
        self.pool, self.envs = pool, envs
        self.project_id = str(project["project_id"])
        self.setup = str(project.get("setup_command") or "")
        self.private = PrivateFiles(str(project.get("private_paths") or ""), Path("."))
        self.online = bool(int(project.get("sandbox_network", 1) if project.get("sandbox_network") is not None else 1))

    @property
    def network(self) -> str:
        # 服务器上统一关了联网（BITAGENT_SANDBOX_NETWORK=off）时，项目设置不能打开
        return "bridge" if self.online and self.pool.network != "none" else "none"

    async def image_for(self, workspace_dir: str | Path) -> tuple[str | None, str]:
        root = Path(workspace_dir)
        spec = await asyncio.to_thread(self.envs.spec, root, self.setup, "\n".join(self.private.patterns))
        return await self.envs.ensure(self.project_id, root, spec, self.private.match if self.private else None) if spec else (None, "")

    async def execute_in_warm_pool(self, workspace_dir: str | Path, command: list[str], *, timeout_s: float = 25.0) -> SandboxRunResult:
        image, why = await self.image_for(workspace_dir)
        res = await self.pool.execute_in_warm_pool(workspace_dir, command, timeout_s=timeout_s, image=image, network=self.network)
        if why:
            res = replace(res, stderr=f"{res.stderr}\n\n【平台提示】项目依赖没装成，下面的结果可能只是缺依赖造成的：\n{why[-1500:]}")
        return res


def new_name(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(5)}"
