"""项目的测试命令：项目设置里可以填；不填就按仓库里的文件自动判断。

以前写死成 pytest，只有 Python 项目能让 Agent 跑测试、能通过合并前的自动验收。
命令都在禁网、只读的沙箱容器里执行；项目依赖要提前装进沙箱镜像（BITAGENT_SANDBOX_IMAGE）。
"""

from __future__ import annotations

import json
from pathlib import Path
import shlex

PYTEST = ["python", "-m", "pytest"]
NPM_DEFAULT_TEST = 'echo "Error: no test specified"'


def parse_command(text: str) -> list[str]:
    """项目设置里填的命令拆成参数列表；不合法时抛 ValueError。"""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) > 300 or "\n" in text or "\r" in text:
        raise ValueError("测试命令要写在一行里，最多 300 个字符")
    try:
        parts = shlex.split(text, posix=True)
    except ValueError as exc:
        raise ValueError(f"测试命令的引号没有配对：{exc}") from exc
    if not parts:
        raise ValueError("测试命令不能为空")
    return parts


def _has_python_tests(repo: Path) -> bool:
    for name in ("pytest.ini", "conftest.py", "tox.ini"):
        if (repo / name).exists():
            return True
    pyproject = repo / "pyproject.toml"
    if pyproject.exists() and "pytest" in pyproject.read_text(encoding="utf-8", errors="ignore"):
        return True
    for pattern in ("test_*.py", "*_test.py"):
        for p in repo.rglob(pattern):
            if ".git" not in p.parts and "node_modules" not in p.parts:
                return True
    return False


def detect_test_command(repo: Path) -> list[str]:
    """按仓库里的文件猜测试命令；猜不出来就用 pytest。"""
    repo = Path(repo)
    if _has_python_tests(repo):
        return list(PYTEST)
    pkg = repo / "package.json"
    if pkg.exists():
        try:
            script = str((json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {}).get("test") or "")
        except (ValueError, OSError):
            script = ""
        if script and NPM_DEFAULT_TEST not in script:
            return ["npm", "test", "--silent"]
    if (repo / "go.mod").exists():
        return ["go", "test", "./..."]
    if (repo / "Cargo.toml").exists():
        return ["cargo", "test"]
    return list(PYTEST)


def resolve(configured: str, repo: Path | None) -> list[str]:
    """项目设置里填了就用填的，否则自动判断。"""
    parts = parse_command(configured)
    if parts:
        return parts
    return detect_test_command(repo) if repo is not None else list(PYTEST)


def is_pytest(cmd: list[str] | tuple[str, ...]) -> bool:
    joined = " ".join(cmd)
    return cmd[:1] == ["pytest"] or "-m pytest" in joined


def agent_command(cmd: list[str]) -> tuple[str, ...]:
    """Agent 自己跑测试时用的命令：pytest 输出简短、不写缓存。"""
    if is_pytest(cmd):
        return (*cmd, "-q", "-p", "no:cacheprovider")
    return tuple(cmd)


def verify_command(cmd: list[str]) -> list[str]:
    """合并前验收用的命令：pytest 加 -v，才能逐个用例对比修改前后的结果。"""
    if is_pytest(cmd):
        return [*cmd, "-v", "-p", "no:cacheprovider"]
    return list(cmd)
