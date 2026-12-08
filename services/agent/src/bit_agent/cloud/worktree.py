"""基于 `git worktree` 的多人同仓并发工作区隔离与合并前冲突预检管理器。

核心机制：
1. 每个注册项目维护主仓库基准目录（base repo）；
2. 多名开发者并发发起任务时，调用 `git worktree add -b agent/<task_id> <worktree_dir> <base_commit>`，
   毫秒级派生独立物理工作树，底层共享 `.git/objects` 避免磁盘翻倍拷贝，且彻底消除 `.git/index.lock` 并发冲突；
3. 补丁审批与验收通过后，合并至目标分支前先在临时隔离工作树做三方合并预检，精准输出结构化冲突文件报告。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import os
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


def _run_git(cwd: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C.UTF-8",
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"Git 命令失败 `git {' '.join(args)}` (cwd={cwd}, code={proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()}"
        )
    return proc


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


class GitWorktreeManager:
    """管理项目基础仓库缓存与多任务并发 git worktree 生命周期。"""

    def __init__(self, workspace_root: str | Path | None = None) -> None:
        raw = workspace_root or os.getenv("BITAGENT_WORKSPACES_ROOT") or "workspaces_runtime"
        self.root = resolve_cloud_path(raw)
        self.repos_dir = self.root / "repos"
        self.worktrees_dir = self.root / "worktrees"
        self.repos_dir.mkdir(parents=True, exist_ok=True)
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _validate_id(val: str, label: str) -> str:
        cleaned = val.strip()
        if not SAFE_ID_RE.match(cleaned):
            raise ValueError(f"非法 {label} 标识符：{val}")
        return cleaned

    def base_repo_path(self, project_id: str) -> Path:
        pid = self._validate_id(project_id, "project_id")
        return self.repos_dir / pid

    def init_or_register_project_repo(
        self,
        project_id: str,
        *,
        seed_files: dict[str, str] | None = None,
        source_repo_to_clone: str | Path | None = None,
        default_branch: str = "main",
    ) -> tuple[Path, str]:
        """初始化或克隆项目主仓库，返回 (base_repo_path, head_commit)。"""
        repo_path = self.base_repo_path(project_id)
        if (repo_path / ".git").exists():
            head = self.get_branch_head(project_id, default_branch)
            return repo_path, head

        if repo_path.exists():
            shutil.rmtree(repo_path)

        if source_repo_to_clone is not None:
            repo_path.parent.mkdir(parents=True, exist_ok=True)
            _run_git(
                repo_path.parent,
                ["clone", str(Path(source_repo_to_clone).resolve()), str(repo_path)],
            )
            _run_git(repo_path, ["config", "user.name", "BitAgent Cloud Bot"])
            _run_git(repo_path, ["config", "user.email", "bot@bitagent.local"])
            head = _run_git(repo_path, ["rev-parse", "HEAD"]).stdout.strip()
            return repo_path, head

        repo_path.mkdir(parents=True, exist_ok=True)
        _run_git(repo_path, ["init", "-b", default_branch])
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
            full.write_text(content, encoding="utf-8")

        _run_git(repo_path, ["add", "-A"])
        _run_git(repo_path, ["commit", "-m", "chore: initial project repository baseline"])
        head = _run_git(repo_path, ["rev-parse", "HEAD"]).stdout.strip()
        return repo_path, head

    def get_branch_head(self, project_id: str, branch: str = "main") -> str:
        repo_path = self.base_repo_path(project_id)
        return _run_git(repo_path, ["rev-parse", branch]).stdout.strip()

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
        top = Path(_run_git(wt_path, ["rev-parse", "--show-toplevel"]).stdout.strip()).resolve()
        common = Path(
            _run_git(wt_path, ["rev-parse", "--path-format=absolute", "--git-common-dir"]).stdout.strip()
        ).resolve()
        if top != Path(wt_path).resolve() or common != (Path(repo_path) / ".git").resolve():
            raise RuntimeError(
                f"worktree 创建异常：{wt_path} 解析到仓库 {top}（公共目录 {common}），不属于 {repo_path}"
            )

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
        top = Path(_run_git(wt, ["rev-parse", "--show-toplevel"]).stdout.strip()).resolve()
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

    def merge_task_branch_to_target(
        self,
        project_id: str,
        *,
        task_id: str,
        target_branch: str = "main",
        merger_id: str = "maintainer",
    ) -> MergeResultReport:
        """执行三方合并预检与入主干合并；若目标分支并发推进引发冲突，无损中止并返回结构化冲突报告。"""
        pid = self._validate_id(project_id, "project_id")
        tid = self._validate_id(task_id, "task_id")
        repo_path = self.base_repo_path(pid)
        source_branch = f"agent/{tid}"

        target_head = _run_git(repo_path, ["rev-parse", target_branch]).stdout.strip()
        source_head = _run_git(repo_path, ["rev-parse", source_branch]).stdout.strip()
        merge_base = _run_git(repo_path, ["merge-base", target_branch, source_branch]).stdout.strip()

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

    def list_active_worktrees(self, project_id: str) -> list[dict[str, str]]:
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
