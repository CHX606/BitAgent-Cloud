"""基于 `git worktree` 的多人同仓并发工作区隔离与合并前冲突预检管理器。

核心机制：
1. 每个注册项目维护主仓库基准目录（base repo）；
2. 多名开发者并发发起任务时，调用 `git worktree add -b agent/<task_id> <worktree_dir> <base_commit>`，
   毫秒级派生独立物理工作树，底层共享 `.git/objects` 避免磁盘翻倍拷贝，且彻底消除 `.git/index.lock` 并发冲突；
3. 补丁审批与验收通过后，合并至目标分支前先在临时隔离工作树做三方合并预检，精准输出结构化冲突文件报告。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import functools
import os
import time
import threading
from pathlib import Path
import re
import shutil
import subprocess
from time import perf_counter
from typing import Any

from bit_agent.cloud.paths import resolve_cloud_path

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,64}$")


@dataclass(frozen=True)
class WorktreeLease:
    project_id: str
    task_id: str
    branch_name: str
    base_commit: str
    worktree_path: str
    created_ms: float


@dataclass(frozen=True)
class MergeResultReport:
    merged: bool
    fast_forward: bool
    has_conflicts: bool
    target_branch: str
    source_branch: str
    base_commit: str
    target_head_before: str
    merged_commit: str | None = None
    conflicting_files: list[str] = field(default_factory=list)
    conflict_details: dict[str, str] = field(default_factory=dict)
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TargetMovedError(RuntimeError):
    """真正合并时主干已经不是刚才测过的那个提交了：要重新测，不能拿旧结论合新主干。"""


@dataclass(frozen=True)
class MergeTrial:
    """试合并（主干没动）。commit 是两边合起来的临时提交；快进、没有新提交或有文本冲突时为 None，按正常流程合。"""

    head: str
    commit: str | None = None


@dataclass(frozen=True)
class RevertTrial:
    """试着撤回一次合并的结果（主干没动）。commit 是还没进主干的撤回提交；没有净改动可撤时为 None。"""

    head: str
    commit: str | None = None
    conflicting_files: list[str] = field(default_factory=list)


def force_rmtree(path: str | Path) -> None:
    """删除目录树；Windows 上 git 对象文件是只读的，先去掉只读属性再删，失败直接抛错。"""
    import os
    import shutil
    import stat

    def _onexc(func, p, _exc):  # noqa: ANN001
        os.chmod(p, stat.S_IWRITE)
        func(p)

    if Path(path).exists():
        shutil.rmtree(path, onexc=_onexc)


GIT_TIMEOUT_S = 120.0


def with_token(url: str, token: str) -> str:
    """https 地址带上访问令牌（只用于这一次 git 调用，不写进仓库配置）。"""
    if not token or not url.startswith("https://"):
        return url
    from urllib.parse import quote

    return "https://x-access-token:" + quote(token, safe="") + "@" + url[len("https://"):]


def _run_git(
    cwd: Path, args: list[str], *, check: bool = True, timeout: float = GIT_TIMEOUT_S
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C.UTF-8",
        # 只认 cwd 自己这一层：项目仓库坏了（比如 .git 残缺）时直接报错，
        # 绝不往上找到外层仓库（例如工作目录恰好放在别的代码仓库里），在别人的仓库里建分支、合并
        "GIT_CEILING_DIRECTORIES": str(Path(cwd).resolve().parent),
    }
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Git 命令超时（{timeout:.0f} 秒）`git {' '.join(args)}` (cwd={cwd})") from exc
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"Git 命令失败 `git {' '.join(args)}` (cwd={cwd}, code={proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    return proc


def merge_three_way(base: str, ours: str, theirs: str) -> tuple[str, bool]:
    """文本三方合并（git merge-file）：返回 (合并结果, 是否干净)。

    ours 是磁盘上的现状，theirs 是要叠加上去的改动；两边做了同样的改动不算冲突。
    """
    import tempfile

    with tempfile.TemporaryDirectory(prefix="ba_merge_") as tmp:
        paths = []
        for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
            fp = Path(tmp) / name
            fp.write_text(text, encoding="utf-8", newline="")
            paths.append(str(fp))
        proc = subprocess.run(
            ["git", "merge-file", "-p", "-L", "current", "-L", "base", "-L", "change", *paths],
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT_S,
        )
    # 退出码 = 冲突块数（最多 127），出错时为负数（Windows 上表现为 255）
    if proc.returncode < 0 or proc.returncode > 127:
        raise RuntimeError(f"git merge-file 失败：{proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout.decode("utf-8", "replace"), proc.returncode == 0


_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


def _is_corrupt(fp: Path) -> bool:
    """服务被强杀时 git 正在写的小文件可能变成空文件或全 0 字节（团队模拟里 HEAD 就这样坏过）。"""
    try:
        data = fp.read_bytes()
    except OSError:
        return False
    return not data.strip(b"\x00 \r\n\t")


def _sha_from_reflog(git_dir: Path, ref: str) -> str:
    """从 reflog 最后一条取回某个引用最近一次指向的提交。"""
    log_fp = git_dir / "logs" / ref
    try:
        lines = [ln for ln in log_fp.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except OSError:
        return ""
    for ln in reversed(lines):
        parts = ln.split()
        if len(parts) >= 2 and _HEX_SHA_RE.match(parts[1]) and set(parts[1]) != {"0"}:
            return parts[1]
    return ""


def repair_git_dir(git_dir: Path, *, head_ref: str, work_dir: Path) -> list[str]:
    """检查一个 git 目录（主仓库的 .git 或 .git/worktrees/<任务>），能修的自动修，返回做了什么 / 修不了什么。

    - HEAD 坏了：指回它应该在的分支（主仓库是默认分支，任务工作区是 agent/<任务>）；
    - 分支引用坏了：按 reflog 恢复到最近一次指向的提交；
    - ORIG_HEAD / FETCH_HEAD / AUTO_MERGE 坏了：删掉（都是临时记录）；
    - MERGE_HEAD 坏了：清掉合并状态，任务需要重新同步主干；
    - index 坏了：删掉后按 HEAD 重建（工作区文件不动）。
    """
    notes: list[str] = []
    if not git_dir.is_dir():
        return notes
    head = git_dir / "HEAD"
    if _is_corrupt(head):
        head.write_text(f"ref: {head_ref}\n", encoding="utf-8", newline="")
        notes.append(f"HEAD 损坏，已指回 {head_ref}")
    common = git_dir
    commondir = git_dir / "commondir"
    if commondir.is_file():
        common = (git_dir / commondir.read_text(encoding="utf-8").strip()).resolve()
    heads = common / "refs" / "heads"
    if heads.is_dir():
        for fp in heads.rglob("*"):
            if fp.is_file() and _is_corrupt(fp):
                ref = fp.relative_to(common).as_posix()
                sha = _sha_from_reflog(common, ref)
                if sha:
                    fp.write_text(sha + "\n", encoding="utf-8", newline="")
                    notes.append(f"分支 {ref} 损坏，已按操作记录恢复到 {sha[:8]}")
                else:
                    notes.append(f"！分支 {ref} 损坏，操作记录里也找不到，需要管理员处理")
    for name in ("ORIG_HEAD", "FETCH_HEAD", "AUTO_MERGE"):
        fp = git_dir / name
        if fp.is_file() and _is_corrupt(fp):
            fp.unlink()
            notes.append(f"{name} 损坏，已删除")
    merge_head = git_dir / "MERGE_HEAD"
    if merge_head.is_file() and _is_corrupt(merge_head):
        for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"):
            (git_dir / name).unlink(missing_ok=True)
        notes.append("合并状态损坏，已清除；这个任务需要重新同步主干")
    index = git_dir / "index"
    if index.is_file() and _is_corrupt(index):
        index.unlink()
        _run_git(work_dir, ["reset", "-q"], check=False)
        notes.append("暂存区索引损坏，已按 HEAD 重建（工作区文件没动）")
    if notes:
        ok = _run_git(work_dir, ["rev-parse", "--verify", "-q", "HEAD"], check=False)
        if ok.returncode != 0:
            notes.append("！修复后仓库仍然读不出 HEAD，需要管理员处理")
    return notes


def measure_directory_bytes(root: Path) -> int:
    total = 0
    if not root.exists():
        return 0
    for dirpath, _, filenames in os.walk(root):
        for fname in filenames:
            fp = Path(dirpath) / fname
            try:
                if not fp.is_symlink():
                    total += fp.stat().st_size
            except OSError:
                continue
    return total



class _ProjectRepoLock:
    """同一个项目主仓库上会改动仓库的 git 操作（建工作区、合并、删工作区）排队执行。

    进程内用线程锁；同一台机器上的多个后端进程再用一个文件锁互相等待。
    """

    _guard = threading.Lock()
    _thread_locks: dict[str, threading.RLock] = {}

    def __init__(self, lock_dir: Path, project_id: str, timeout_s: float = 120.0) -> None:
        self.path = lock_dir / f"{project_id}.lock"
        self.key = str(self.path.resolve()) if self.path.parent.exists() else str(self.path)
        self.timeout_s = timeout_s
        self._fh: Any = None
        self._depth_owner = False

    def _thread_lock(self) -> threading.RLock:
        with self._guard:
            return self._thread_locks.setdefault(self.key, threading.RLock())

    def __enter__(self) -> "_ProjectRepoLock":
        lock = self._thread_lock()
        if not lock.acquire(timeout=self.timeout_s):
            raise RuntimeError("项目仓库正忙，请稍后再试")
        self._lock = lock
        held = getattr(_REPO_LOCAL, "held", set())
        if self.key in held:  # 同一线程里嵌套调用：外层已经拿到文件锁
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+b")  # noqa: SIM115
        deadline = time.monotonic() + self.timeout_s
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    self._fh.close()
                    self._fh = None
                    lock.release()
                    raise RuntimeError("项目仓库正忙，请稍后再试") from None
                time.sleep(0.05)
        held.add(self.key)
        _REPO_LOCAL.held = held
        self._depth_owner = True
        return self

    def __exit__(self, *exc: Any) -> None:
        try:
            if self._depth_owner and self._fh is not None:
                try:
                    if os.name == "nt":
                        import msvcrt

                        self._fh.seek(0)
                        msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                finally:
                    self._fh.close()
                    _REPO_LOCAL.held.discard(self.key)
        finally:
            self._lock.release()


_REPO_LOCAL = threading.local()


def _locked_repo(method: Any) -> Any:
    """装饰 GitWorktreeManager 的方法：第一个参数是 project_id，按项目排队。"""

    @functools.wraps(method)
    def wrapper(self: "GitWorktreeManager", project_id: str, *args: Any, **kwargs: Any) -> Any:
        pid = self._validate_id(project_id, "project_id")
        with _ProjectRepoLock(self.root / "locks", pid):
            return method(self, project_id, *args, **kwargs)

    return wrapper


class GitWorktreeManager:
    """管理项目基础仓库缓存与多任务并发 git worktree 生命周期。"""

    def __init__(self, workspace_root: str | Path | None = None) -> None:
        raw = workspace_root or os.getenv("BITAGENT_WORKSPACES_ROOT") or "workspaces_runtime"
        self.root = resolve_cloud_path(raw)
        self.repos_dir = self.root / "repos"
        self.worktrees_dir = self.root / "worktrees"
        self.repos_dir.mkdir(parents=True, exist_ok=True)
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        self._wt_cache: dict[str, tuple[float, list[dict[str, str]]]] = {}

    @staticmethod
    def _validate_id(val: str, label: str) -> str:
        cleaned = val.strip()
        if not SAFE_ID_RE.match(cleaned):
            raise ValueError(f"非法 {label} 标识符：{val}")
        return cleaned

    def base_repo_path(self, project_id: str) -> Path:
        pid = self._validate_id(project_id, "project_id")
        return self.repos_dir / pid

    @_locked_repo
    def check_and_repair(self, project_id: str, *, default_branch: str = "main") -> dict[str, list[str]]:
        """检查项目主仓库和各任务工作区的 git 元数据，能修的自动修。返回 {位置: [说明]}，没问题返回空。"""
        repo_path = self.base_repo_path(project_id)
        git_dir = repo_path / ".git"
        out: dict[str, list[str]] = {}
        if not git_dir.is_dir():
            return out
        notes = repair_git_dir(git_dir, head_ref=f"refs/heads/{default_branch}", work_dir=repo_path)
        if notes:
            out["主仓库"] = notes
        wts = git_dir / "worktrees"
        if wts.is_dir():
            for wt_git in sorted(p for p in wts.iterdir() if p.is_dir()):
                gitdir_file = wt_git / "gitdir"
                try:
                    work_dir = Path(gitdir_file.read_text(encoding="utf-8").strip()).parent
                except OSError:
                    continue
                if not work_dir.is_dir():
                    continue
                notes = repair_git_dir(wt_git, head_ref=f"refs/heads/agent/{wt_git.name}", work_dir=work_dir)
                if notes:
                    out[f"任务 {wt_git.name}"] = notes
        return out

    @_locked_repo
    def init_or_register_project_repo(
        self,
        project_id: str,
        *,
        seed_files: dict[str, str] | None = None,
        source_repo_to_clone: str | Path | None = None,
        default_branch: str = "main",
        access_token: str = "",
    ) -> tuple[Path, str]:
        """初始化或克隆项目主仓库，返回 (base_repo_path, head_commit)。

        access_token：私有仓库的访问令牌（https 地址用）。只在这次克隆时用，不写进仓库配置。"""
        repo_path = self.base_repo_path(project_id)
        if (repo_path / ".git").exists():
            top = _run_git(repo_path, ["rev-parse", "--show-toplevel"], check=False)
            if top.returncode != 0 or Path(top.stdout.strip()).resolve() != repo_path.resolve():
                raise RuntimeError(f"项目仓库已损坏，请管理员检查：{repo_path}")
            head = self.get_branch_head(project_id, default_branch)
            return repo_path, head

        if repo_path.exists():
            shutil.rmtree(repo_path)

        if source_repo_to_clone is not None:
            src = str(source_repo_to_clone).strip()
            if src.startswith("-"):
                raise ValueError("仓库地址不合法")
            remote = bool(re.match(r"^(https?://|ssh://|git@)", src))
            # 远程地址原样交给 git；本地路径转成绝对路径
            if not remote:
                src = str(Path(src).resolve())
            repo_path.parent.mkdir(parents=True, exist_ok=True)
            # 远程仓库只拉最近 50 个提交：大仓库导入快很多，Agent 改代码、推回新分支都够用
            args = ["clone", "--depth", "50", "--no-single-branch"] if remote else ["clone"]
            # 换行符原样检出：Windows 版 git 默认 autocrlf=true 会把 LF 改成 CRLF，弄坏对换行敏感的文件和测试数据
            args += ["-c", "core.autocrlf=false"]
            try:
                _run_git(repo_path.parent, [*args, "--", with_token(src, access_token), str(repo_path)])
            except Exception as exc:  # noqa: BLE001
                shutil.rmtree(repo_path, ignore_errors=True)
                msg = str(exc).replace(access_token, "***") if access_token else str(exc)
                raise ValueError(f"克隆仓库失败，请检查地址和访问权限：{msg[-200:]}") from exc
            if access_token:
                # 令牌别留在 .git/config 里
                _run_git(repo_path, ["remote", "set-url", "origin", src])
            _run_git(repo_path, ["config", "user.name", "BitAgent Cloud Bot"])
            _run_git(repo_path, ["config", "user.email", "bot@bitagent.local"])
            # 平台按默认分支名管理任务分支；原仓库默认分支叫 master 等别的名字时，在它的位置建一个同名分支
            _run_git(repo_path, ["checkout", "-B", default_branch])
            head = _run_git(repo_path, ["rev-parse", "HEAD"]).stdout.strip()
            return repo_path, head

        repo_path.mkdir(parents=True, exist_ok=True)
        _run_git(repo_path, ["init", "-b", default_branch])
        _run_git(repo_path, ["config", "core.autocrlf", "false"])
        _run_git(repo_path, ["config", "user.name", "BitAgent Cloud Bot"])
        _run_git(repo_path, ["config", "user.email", "bot@bitagent.local"])

        files = seed_files or {
            "README.md": f"# Project {project_id}\n",
        }
        for rel_path, content in files.items():
            full = (repo_path / rel_path).resolve()
            if not full.is_relative_to(repo_path.resolve()):
                raise ValueError(f"种子文件路径越界：{rel_path}")
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(content, encoding="utf-8", newline="")

        _run_git(repo_path, ["add", "-A"])
        _run_git(repo_path, ["commit", "-m", "chore: initial project repository baseline"])
        head = _run_git(repo_path, ["rev-parse", "HEAD"]).stdout.strip()
        return repo_path, head

    def get_branch_head(self, project_id: str, branch: str = "main") -> str:
        repo_path = self.base_repo_path(project_id)
        return _run_git(repo_path, ["rev-parse", branch]).stdout.strip()

    @_locked_repo
    def create_task_worktree(
        self,
        project_id: str,
        task_id: str,
        *,
        base_ref: str = "main",
    ) -> WorktreeLease:
        """为单个任务秒级派生独立分支 `agent/<task_id>` 与独立工作树。"""
        pid = self._validate_id(project_id, "project_id")
        tid = self._validate_id(task_id, "task_id")
        repo_path = self.base_repo_path(pid)
        if not (repo_path / ".git").exists():
            raise FileNotFoundError(f"项目主仓库尚未初始化：{repo_path}")

        started = perf_counter()
        base_commit = _run_git(repo_path, ["rev-parse", base_ref]).stdout.strip()
        branch_name = f"agent/{tid}"
        wt_path = self.worktrees_dir / pid / tid
        if wt_path.exists():
            self.remove_task_worktree(pid, tid, delete_branch=True)
        wt_path.parent.mkdir(parents=True, exist_ok=True)

        # 若同名旧分支残留则先清理（仅当未被其他 worktree 占用）
        _run_git(repo_path, ["worktree", "prune"], check=False)
        _run_git(repo_path, ["branch", "-D", branch_name], check=False)

        _run_git(
            repo_path,
            ["worktree", "add", "-b", branch_name, str(wt_path), base_commit],
        )
        self.assert_worktree_belongs_to(repo_path, wt_path)
        elapsed_ms = round((perf_counter() - started) * 1000.0, 2)
        return WorktreeLease(
            project_id=pid,
            task_id=tid,
            branch_name=branch_name,
            base_commit=base_commit,
            worktree_path=str(wt_path),
            created_ms=elapsed_ms,
        )

    @staticmethod
    def assert_worktree_belongs_to(repo_path: Path, wt_path: Path) -> None:
        """校验新建的 worktree 确实挂在该项目主仓库上，而不是被 git 解析到外层仓库。"""
        probe = _run_git(wt_path, ["rev-parse", "--show-toplevel"], check=False)
        if probe.returncode != 0:
            raise RuntimeError(f"worktree 创建异常：{wt_path} 不是 git 工作区，不属于 {repo_path}")
        top = Path(probe.stdout.strip()).resolve()
        common = Path(
            _run_git(wt_path, ["rev-parse", "--path-format=absolute", "--git-common-dir"]).stdout.strip()
        ).resolve()
        if top != Path(wt_path).resolve() or common != (Path(repo_path) / ".git").resolve():
            raise RuntimeError(
                f"worktree 创建异常：{wt_path} 解析到仓库 {top}（公共目录 {common}），不属于 {repo_path}"
            )

    def merge_target_into_worktree(self, worktree_path: str | Path, target_branch: str) -> list[str]:
        """把目标分支（主干）合进任务工作区但不提交，返回有冲突的文件；冲突文件里留下 git 冲突标记。"""
        wt = Path(worktree_path)
        _run_git(wt, ["merge", "--abort"], check=False)
        _run_git(
            wt,
            ["-c", "user.name=BitAgent", "-c", "user.email=bot@bitagent.local", "merge", "--no-ff", "--no-commit", target_branch],
            check=False,
        )
        out = _run_git(wt, ["diff", "--name-only", "--diff-filter=U"], check=False).stdout
        return sorted(line.strip() for line in out.splitlines() if line.strip())

    def unresolved_files(self, worktree_path: str | Path) -> list[str]:
        """同步主干时有冲突、到现在还留着冲突标记的文件。

        直接看工作区和 git 索引，不靠内存里的清单：Agent 中断、服务重启后照样查得出来。"""
        wt = Path(worktree_path)
        out = _run_git(wt, ["diff", "--name-only", "-z", "--diff-filter=U"], check=False).stdout
        left = []
        for rel in sorted({f for f in out.split("\0") if f}):
            try:
                lines = (wt / rel).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            if any(ln.startswith("<<<<<<<") for ln in lines) and any(ln.startswith(">>>>>>>") for ln in lines):
                left.append(rel)
        return left

    def branch_landed(self, project_id: str, *, task_id: str, target_branch: str) -> bool:
        """任务分支的提交是不是已经全在目标分支上了。"""
        repo = self.base_repo_path(project_id)
        return _run_git(repo, ["merge-base", "--is-ancestor", f"agent/{task_id}", target_branch], check=False).returncode == 0

    def commit_all_in_worktree(
        self,
        worktree_path: str | Path,
        *,
        author_name: str,
        message: str,
    ) -> str:
        """将已获审批并写入任务 worktree 的改动提交到该任务独立分支。"""
        wt = Path(worktree_path)
        # 目录若不是独立 worktree，git 会一路向上找到外层仓库，提交就会落进错误的仓库
        probe = _run_git(wt, ["rev-parse", "--show-toplevel"], check=False)
        if probe.returncode != 0:
            raise RuntimeError(f"拒绝提交：{wt} 不是独立 worktree（git 找不到仓库）")
        top = Path(probe.stdout.strip()).resolve()
        if top != wt.resolve():
            raise RuntimeError(f"拒绝提交：{wt} 不是独立 worktree（git 解析到 {top}）")
        _run_git(wt, ["add", "-A"])
        status = _run_git(wt, ["status", "--porcelain"]).stdout.strip()
        if status:
            _run_git(
                wt,
                [
                    "-c",
                    f"user.name={author_name}",
                    "-c",
                    f"user.email={author_name}@bitagent.local",
                    "commit",
                    "-m",
                    message,
                ],
            )
        return _run_git(wt, ["rev-parse", "HEAD"]).stdout.strip()

    def export_commit_snapshot(self, project_id: str, commit_ref: str, dest_dir: Path) -> Path:
        """导出指定提交（如 base_commit）的纯净源码树，供增量基线差分验收对比。"""
        repo_path = self.base_repo_path(project_id)
        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)

        archive_proc = subprocess.Popen(
            ["git", "archive", "--format=tar", commit_ref],
            cwd=str(repo_path),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        extract_proc = subprocess.Popen(
            ["tar", "-xf", "-"],
            cwd=str(dest_dir),
            stdin=archive_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if archive_proc.stdout:
            archive_proc.stdout.close()
        _, ext_err = extract_proc.communicate(timeout=20)
        arc_rc = archive_proc.wait(timeout=10)
        if arc_rc != 0 or extract_proc.returncode != 0:
            raise RuntimeError(f"导出基线快照失败：{ext_err.decode('utf-8', errors='replace')}")
        return dest_dir

    @_locked_repo
    def push_to_source(
        self, project_id: str, *, source: str, branch: str, commit: str, access_token: str = ""
    ) -> str:
        """把合并后的提交推到原仓库的一个新分支，用户在 GitHub / GitLab 或本地直接合并。

        不推原仓库的主分支：要不要并进主干，仍然由用户自己在原仓库里决定。"""
        if not re.match(r"^bitagent/[A-Za-z0-9_.-]+$", branch):
            raise ValueError("分支名不合法")
        if not re.fullmatch(r"[0-9a-f]{7,40}", commit or ""):
            raise ValueError("提交号不合法")
        repo_path = self.base_repo_path(project_id)
        remote = bool(re.match(r"^(https?://|ssh://|git@)", source))
        target = with_token(source, access_token) if remote else str(Path(source).resolve())
        try:
            _run_git(repo_path, ["push", "--", target, f"{commit}:refs/heads/{branch}"])
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).replace(access_token, "***") if access_token else str(exc)
            raise ValueError(f"推送失败，请检查原仓库地址和写权限：{msg[-200:]}") from exc
        return branch

    @_locked_repo
    def merge_task_branch_to_target(
        self,
        project_id: str,
        *,
        task_id: str,
        target_branch: str = "main",
        merger_id: str = "maintainer",
        expected_head: str | None = None,
    ) -> MergeResultReport:
        """执行三方合并预检与入主干合并；若目标分支并发推进引发冲突，无损中止并返回结构化冲突报告。"""
        pid = self._validate_id(project_id, "project_id")
        tid = self._validate_id(task_id, "task_id")
        repo_path = self.base_repo_path(pid)
        source_branch = f"agent/{tid}"

        target_head = _run_git(repo_path, ["rev-parse", target_branch]).stdout.strip()
        source_head = _run_git(repo_path, ["rev-parse", source_branch]).stdout.strip()
        merge_base = _run_git(repo_path, ["merge-base", target_branch, source_branch]).stdout.strip()
        if expected_head and target_head != expected_head:
            raise TargetMovedError(f"{target_branch} 刚刚有了新的合并")

        if merge_base == source_head:
            return MergeResultReport(
                merged=True,
                fast_forward=True,
                has_conflicts=False,
                target_branch=target_branch,
                source_branch=source_branch,
                base_commit=merge_base,
                target_head_before=target_head,
                merged_commit=target_head,
                message="源分支无新增提交，已在目标分支中",
            )

        # 使用临时隔离检出工作树执行三方合并验证，绝不污染其他并发运行任务
        merge_probe_dir = self.worktrees_dir / pid / f"_merge_probe_{tid}"
        if merge_probe_dir.exists():
            _run_git(repo_path, ["worktree", "remove", "--force", str(merge_probe_dir)], check=False)
            shutil.rmtree(merge_probe_dir, ignore_errors=True)

        try:
            # 将主仓切到 detached HEAD 以便隔离 worktree 可检出或直接在主仓快进/三方合并
            _run_git(repo_path, ["checkout", target_branch])
            is_ff = merge_base == target_head
            if is_ff:
                _run_git(repo_path, ["merge", "--ff-only", source_branch])
                merged_sha = _run_git(repo_path, ["rev-parse", target_branch]).stdout.strip()
                return MergeResultReport(
                    merged=True,
                    fast_forward=True,
                    has_conflicts=False,
                    target_branch=target_branch,
                    source_branch=source_branch,
                    base_commit=merge_base,
                    target_head_before=target_head,
                    merged_commit=merged_sha,
                    message=f"快进合并成功（Fast-Forward -> {merged_sha[:8]}）",
                )

            merge_proc = _run_git(
                repo_path,
                [
                    "-c",
                    f"user.name={merger_id}",
                    "-c",
                    f"user.email={merger_id}@bitagent.local",
                    "merge",
                    "--no-ff",
                    "-m",
                    f"Merge {source_branch} into {target_branch} by {merger_id}",
                    source_branch,
                ],
                check=False,
            )
            if merge_proc.returncode == 0:
                merged_sha = _run_git(repo_path, ["rev-parse", target_branch]).stdout.strip()
                return MergeResultReport(
                    merged=True,
                    fast_forward=False,
                    has_conflicts=False,
                    target_branch=target_branch,
                    source_branch=source_branch,
                    base_commit=merge_base,
                    target_head_before=target_head,
                    merged_commit=merged_sha,
                    message=f"三方自动合并成功（Merge Commit {merged_sha[:8]}）",
                )

            # 发生真实三方冲突：采集冲突文件列表与冲突标记片段后立即回滚 merge 现场
            unmerged_raw = _run_git(
                repo_path, ["diff", "--name-only", "--diff-filter=U"], check=False
            ).stdout
            conflicting_files = [ln.strip() for ln in unmerged_raw.splitlines() if ln.strip()]
            conflict_details: dict[str, str] = {}
            for cfile in conflicting_files[:10]:
                fp = repo_path / cfile
                if fp.exists():
                    conflict_details[cfile] = fp.read_text(encoding="utf-8", errors="replace")[:1200]

            _run_git(repo_path, ["merge", "--abort"], check=False)
            return MergeResultReport(
                merged=False,
                fast_forward=False,
                has_conflicts=True,
                target_branch=target_branch,
                source_branch=source_branch,
                base_commit=merge_base,
                target_head_before=target_head,
                merged_commit=None,
                conflicting_files=conflicting_files,
                conflict_details=conflict_details,
                message=(
                    f"目标分支 {target_branch} 已推进至 {target_head[:8]}，检测到 {len(conflicting_files)} 个冲突文件："
                    + ", ".join(conflicting_files)
                ),
            )
        finally:
            if merge_probe_dir.exists():
                shutil.rmtree(merge_probe_dir, ignore_errors=True)

    def project_lock(self, project_id: str) -> _ProjectRepoLock:
        """项目仓库锁：几步 git 操作要连着做、中间不许别人合并时用；里面可以再调用本类的方法。"""
        return _ProjectRepoLock(self.root / "locks", self._validate_id(project_id, "project_id"))

    @_locked_repo
    def trial_merge(self, project_id: str, *, task_id: str, target_branch: str, merger_id: str) -> MergeTrial:
        """在临时工作区里把任务分支和当前主干合起来，供合并前跑测试；主干和任务分支都不动。"""
        pid, tid = self._validate_id(project_id, "project_id"), self._validate_id(task_id, "task_id")
        repo = self.base_repo_path(pid)
        head = _run_git(repo, ["rev-parse", target_branch]).stdout.strip()
        source = _run_git(repo, ["rev-parse", f"agent/{tid}"]).stdout.strip()
        if _run_git(repo, ["merge-base", head, source]).stdout.strip() in {head, source}:
            return MergeTrial(head=head)
        ident = ["-c", f"user.name={merger_id}", "-c", f"user.email={merger_id}@bitagent.local"]
        wt = self.worktrees_dir / pid / f"_merge_{tid}"

        def cleanup() -> None:
            _run_git(repo, ["worktree", "remove", "--force", str(wt)], check=False)
            shutil.rmtree(wt, ignore_errors=True)
            _run_git(repo, ["worktree", "prune"], check=False)

        cleanup()
        try:
            _run_git(repo, ["worktree", "add", "--detach", str(wt), head])
            self.assert_worktree_belongs_to(repo, wt)
            if _run_git(wt, [*ident, "merge", "--no-ff", "-m", "trial", source], check=False).returncode != 0:
                return MergeTrial(head=head)  # 有文本冲突：真正合并时会给出冲突文件
            return MergeTrial(head=head, commit=_run_git(wt, ["rev-parse", "HEAD"]).stdout.strip())
        finally:
            cleanup()

    @_locked_repo
    def prepare_revert(
        self, project_id: str, *, task_id: str, target_branch: str, before: str, after: str, author: str, message: str
    ) -> RevertTrial:
        """在临时工作区里把 before -> after 的净改动从当前主干上去掉，做成一个撤回提交，但不移动主干。

        任务合并可能是快进（一串提交，里面可能有同步主干的合并提交）也可能是三方合并，逐个 revert 很难都对；
        所以先把净改动压成一个只有一个父提交的临时提交，再用 git revert 撤它，冲突判断也交给 git。"""
        pid = self._validate_id(project_id, "project_id")
        repo = self.base_repo_path(pid)
        ident = ["-c", f"user.name={author}", "-c", f"user.email={author}@bitagent.local"]
        head = _run_git(repo, ["rev-parse", target_branch]).stdout.strip()
        tree = _run_git(repo, ["rev-parse", f"{after}^{{tree}}"]).stdout.strip()
        if tree == _run_git(repo, ["rev-parse", f"{before}^{{tree}}"]).stdout.strip():
            return RevertTrial(head=head)
        squashed = _run_git(repo, [*ident, "commit-tree", tree, "-p", before, "-m", "squash"]).stdout.strip()

        wt = self.worktrees_dir / pid / f"_revert_{self._validate_id(task_id, 'task_id')}"
        wt.parent.mkdir(parents=True, exist_ok=True)

        def cleanup() -> None:
            _run_git(repo, ["worktree", "remove", "--force", str(wt)], check=False)
            shutil.rmtree(wt, ignore_errors=True)
            _run_git(repo, ["worktree", "prune"], check=False)

        cleanup()  # 上次中途被杀可能留下残余
        try:
            _run_git(repo, ["worktree", "add", "--detach", str(wt), head])
            self.assert_worktree_belongs_to(repo, wt)
            proc = _run_git(wt, [*ident, "revert", "--no-commit", squashed], check=False)
            if proc.returncode != 0:
                raw = _run_git(wt, ["diff", "--name-only", "-z", "--diff-filter=U"], check=False).stdout
                files = sorted({f for f in raw.split("\0") if f})
                if not files:
                    raise RuntimeError(f"撤回失败：{(proc.stderr or proc.stdout).strip()[-300:]}")
                return RevertTrial(head=head, conflicting_files=files)
            result = _run_git(wt, ["write-tree"]).stdout.strip()
            if result == _run_git(wt, ["rev-parse", "HEAD^{tree}"]).stdout.strip():
                return RevertTrial(head=head)
            commit = _run_git(wt, [*ident, "commit-tree", result, "-p", head, "-m", message]).stdout.strip()
            return RevertTrial(head=head, commit=commit)
        finally:
            cleanup()

    @_locked_repo
    def advance_branch(self, project_id: str, *, branch: str, commit: str) -> None:
        """把分支快进到已经做好的提交；分支上有别人的新提交时 git 会拒绝并抛错，不会覆盖。"""
        repo = self.base_repo_path(project_id)
        _run_git(repo, ["checkout", branch])
        _run_git(repo, ["merge", "--ff-only", commit])

    def find_commit(self, project_id: str, *, branch: str, since: str, line: str) -> str | None:
        """分支上 since 之后、提交说明里带有这一行的最近一个提交。"""
        out = _run_git(
            self.base_repo_path(project_id),
            ["log", "-1", "--format=%H", "--fixed-strings", f"--grep={line}", f"{since}..{branch}"],
        ).stdout.strip()
        return out or None

    def list_active_worktrees(self, project_id: str, *, max_age_s: float = 30.0) -> list[dict[str, str]]:
        """项目当前的工作区列表。要启动 git 子进程，概览里频繁调用，所以缓存 max_age_s 秒。"""
        hit = self._wt_cache.get(project_id)
        if hit and time.monotonic() - hit[0] < max_age_s:
            return hit[1]
        items = self._list_active_worktrees(project_id)
        self._wt_cache[project_id] = (time.monotonic(), items)
        return items

    def _list_active_worktrees(self, project_id: str) -> list[dict[str, str]]:
        repo_path = self.base_repo_path(project_id)
        if not (repo_path / ".git").exists():
            return []
        raw = _run_git(repo_path, ["worktree", "list", "--porcelain"]).stdout
        items: list[dict[str, str]] = []
        current: dict[str, str] = {}
        for line in raw.splitlines():
            if not line.strip():
                if current:
                    items.append(current)
                    current = {}
                continue
            key, _, val = line.partition(" ")
            current[key] = val.strip()
        if current:
            items.append(current)
        return items

    @_locked_repo
    def remove_task_worktree(
        self,
        project_id: str,
        task_id: str,
        *,
        delete_branch: bool = False,
    ) -> None:
        pid = self._validate_id(project_id, "project_id")
        tid = self._validate_id(task_id, "task_id")
        repo_path = self.base_repo_path(pid)
        wt_path = self.worktrees_dir / pid / tid
        if (repo_path / ".git").exists():
            _run_git(repo_path, ["worktree", "remove", "--force", str(wt_path)], check=False)
            _run_git(repo_path, ["worktree", "prune"], check=False)
            if delete_branch:
                _run_git(repo_path, ["branch", "-D", f"agent/{tid}"], check=False)
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
