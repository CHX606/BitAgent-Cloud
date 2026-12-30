"""换行符原样保留：Windows 上写文件不能把 \\n 改成 \\r\\n（真实仓库评测发现会弄坏对换行敏感的测试数据）。"""

from __future__ import annotations

from pathlib import Path

from bit_agent.cloud.worktree import GitWorktreeManager


def test_seed_files_keep_exact_newlines(tmp_path: Path) -> None:
    wt = GitWorktreeManager(workspace_root=tmp_path / "ws")
    content = "lf\nline\r\ncrlf\rcr"
    repo, _ = wt.init_or_register_project_repo("nl_proj", seed_files={"data/newlines.txt": content})
    assert (repo / "data" / "newlines.txt").read_bytes() == content.encode("utf-8")


def test_task_worktree_checkout_keeps_lf(tmp_path: Path) -> None:
    # 即使 git 全局开了 autocrlf，任务工作区检出的文件也要和仓库里一致
    wt = GitWorktreeManager(workspace_root=tmp_path / "ws")
    wt.init_or_register_project_repo("nl_proj2", seed_files={"data.txt": "a\nb\n"})
    lease = wt.create_task_worktree("nl_proj2", "task_nl")
    assert (Path(lease.worktree_path) / "data.txt").read_bytes() == b"a\nb\n"


def test_merge_main_into_task_worktree_reports_conflicts(tmp_path: Path) -> None:
    # 合并冲突后“同步主干”：把主干合进任务分支，冲突文件留下标记并报告出来
    import subprocess

    wt = GitWorktreeManager(workspace_root=tmp_path / "ws")
    repo, _ = wt.init_or_register_project_repo("sync_proj", seed_files={"ctx.py": "a = 1\n", "other.py": "x\n"})
    lease = wt.create_task_worktree("sync_proj", "task_sync")
    task_dir = Path(lease.worktree_path)
    (task_dir / "ctx.py").write_text("a = 1\nb = 2\n", encoding="utf-8", newline="")
    wt.commit_all_in_worktree(task_dir, author_name="agent", message="task change")
    (repo / "ctx.py").write_text("a = 1\nc = 3\n", encoding="utf-8", newline="")
    (repo / "other.py").write_text("y\n", encoding="utf-8", newline="")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-am", "main change"],
                   check=True, capture_output=True)
    conflicts = wt.merge_target_into_worktree(task_dir, "main")
    assert conflicts == ["ctx.py"]
    assert "<<<<<<<" in (task_dir / "ctx.py").read_text(encoding="utf-8")
    assert (task_dir / "other.py").read_text(encoding="utf-8") == "y\n"  # 不冲突的主干改动已经合进来
