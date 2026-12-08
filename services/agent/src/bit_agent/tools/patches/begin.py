"""Convert Begin Patch operations to unified diffs."""

import difflib
import re
from dataclasses import dataclass
from pathlib import Path

from bit_agent.security.paths import resolve_workspace_path
from bit_agent.tools.context import ToolContext

from .errors import PatchFileLimitError, PatchParseError
from .paths import _quote_git_path


@dataclass(frozen=True, slots=True)
class _BeginPatchOperation:
    action: str
    path: str
    body: tuple[str, ...]


def _parse_begin_patch(patch: str) -> list[_BeginPatchOperation]:
    lines = patch.splitlines()
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    if not lines or lines[0] != "*** Begin Patch":
        raise PatchParseError("Begin Patch 补丁缺少起始标记")
    if lines[-1] != "*** End Patch":
        raise PatchParseError("Begin Patch 补丁缺少结束标记")
    operations: list[_BeginPatchOperation] = []
    seen: set[str] = set()
    header = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+)$")
    body: list[str] = []
    current = None
    for line in lines[1:-1]:
        match = header.match(line)
        if match:
            if current:
                operations.append(_BeginPatchOperation(*current, tuple(body)))
            action, path = match[1].lower(), match[2].strip()
            if not path:
                raise PatchParseError("Begin Patch 包含空文件路径")
            if path in seen:
                raise PatchParseError(f"Begin Patch 对同一路径定义了多次操作：{path}")
            seen.add(path)
            current, body = (action, path), []
        elif line.startswith("*** "):
            raise PatchParseError(f"Begin Patch 包含不支持的指令：{line}")
        elif current is None:
            raise PatchParseError("Begin Patch 的内容必须位于文件操作之后")
        else:
            body.append(line)
    if current is None:
        raise PatchParseError("Begin Patch 中没有文件操作")
    operations.append(_BeginPatchOperation(*current, tuple(body)))
    return operations


def _read_patch_text_file(target: Path, path: str) -> list[str]:
    """读取待修改文本，并为确定性转换保留其逻辑行。"""
    if not target.exists():
        raise PatchParseError(f"Begin Patch 的目标文件不存在：{path}")
    if not target.is_file():
        raise PatchParseError(f"Begin Patch 的目标不是普通文件：{path}")

    try:
        data = target.read_bytes()
    except OSError as exc:
        raise PatchParseError(f"无法读取 Begin Patch 的目标文件：{path}") from exc
    if b"\x00" in data:
        raise PatchParseError(f"Begin Patch 不支持二进制文件：{path}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PatchParseError(f"Begin Patch 的目标文件不是有效 UTF-8：{path}") from exc
    if text and not text.endswith(("\n", "\r")):
        raise PatchParseError(f"Begin Patch 暂不支持修改末尾没有换行符的文件：{path}")
    return text.splitlines()


def _parse_begin_patch_hunks(path: str, body: tuple[str, ...]) -> list[list[str]]:
    hunks: list[list[str]] = []
    current: list[str] | None = None

    for line in body:
        if line.startswith("@@"):
            if current == []:
                raise PatchParseError(f"Begin Patch 包含空修改区块：{path}")
            if current is not None:
                hunks.append(current)
            current = []
            continue

        if current is None:
            raise PatchParseError(f"Update File 缺少 @@ 修改区块：{path}")
        if not line or line[0] not in {" ", "+", "-"}:
            raise PatchParseError(f"Begin Patch 修改行缺少空格、+ 或 - 标记：{path}")
        current.append(line)

    if current is None:
        raise PatchParseError(f"Update File 缺少 @@ 修改区块：{path}")
    if not current:
        raise PatchParseError(f"Begin Patch 包含空修改区块：{path}")
    hunks.append(current)
    return hunks


def _apply_begin_patch_hunks(
    path: str,
    original_lines: list[str],
    body: tuple[str, ...],
) -> list[str]:
    """通过唯一精确上下文匹配，将 Begin Patch 区块应用到内存。"""
    lines = list(original_lines)
    search_from = 0
    hunks = _parse_begin_patch_hunks(path, body)

    for hunk in hunks:
        old_lines = [line[1:] for line in hunk if line[0] in {" ", "-"}]
        new_lines = [line[1:] for line in hunk if line[0] in {" ", "+"}]

        if not old_lines:
            if lines or len(hunks) != 1:
                raise PatchParseError(f"Begin Patch 的纯插入区块必须提供唯一上下文：{path}")
            position = 0
        else:
            final_start = len(lines) - len(old_lines)
            matches = [
                index
                for index in range(search_from, final_start + 1)
                if lines[index : index + len(old_lines)] == old_lines
            ]
            if not matches:
                raise PatchParseError(f"Begin Patch 的修改上下文与文件不匹配：{path}")
            if len(matches) > 1:
                raise PatchParseError(f"Begin Patch 的修改上下文匹配到多处：{path}")
            position = matches[0]

        lines[position : position + len(old_lines)] = new_lines
        search_from = position + len(new_lines)

    if lines == original_lines:
        raise PatchParseError(f"Begin Patch 没有产生实际修改：{path}")
    return lines


def _build_git_diff(
    path: str,
    old_lines: list[str],
    new_lines: list[str],
    *,
    action: str,
) -> str:
    old_path = "/dev/null" if action == "add" else _quote_git_path(f"a/{path}")
    new_path = "/dev/null" if action == "delete" else _quote_git_path(f"b/{path}")
    diff_old_path = _quote_git_path(f"a/{path}")
    diff_new_path = _quote_git_path(f"b/{path}")
    unified_lines = difflib.unified_diff(
        old_lines,
        new_lines,
        fromfile=old_path,
        tofile=new_path,
        n=3,
        lineterm="",
    )
    mode_header = ""
    if action == "add":
        mode_header = "new file mode 100644\n"
    elif action == "delete":
        mode_header = "deleted file mode 100644\n"
    return (
        f"diff --git {diff_old_path} {diff_new_path}\n"
        + mode_header
        + "\n".join(unified_lines)
        + "\n"
    )


def _convert_operation(operation: _BeginPatchOperation, target: Path, relative_path: str) -> str:
    path, body = operation.path, operation.body
    if operation.action == "add":
        if target.exists():
            raise PatchParseError(f"Add File 的目标已经存在：{path}")
        if not body or any(not line.startswith("+") for line in body):
            raise PatchParseError(f"Add File 的每一行都必须以 + 开头且内容不能为空：{path}")
        return _build_git_diff(relative_path, [], [line[1:] for line in body], action="add")
    old = _read_patch_text_file(target, path)
    if operation.action == "update":
        new = _apply_begin_patch_hunks(path, old, body)
    else:
        if body:
            raise PatchParseError(f"Delete File 操作不能包含补丁内容：{path}")
        if not old:
            raise PatchParseError(f"Begin Patch 暂不支持删除空文件：{path}")
        new = []
    return _build_git_diff(relative_path, old, new, action=operation.action)


def normalize_patch(context: ToolContext, patch: str) -> str:
    first = next((line for line in patch.splitlines() if line), "")
    if first != "*** Begin Patch":
        return patch
    operations = _parse_begin_patch(patch)
    if len(operations) > context.max_patch_files:
        raise PatchFileLimitError(len(operations), context.max_patch_files)
    converted: dict[str, str] = {}
    for operation in operations:
        target = resolve_workspace_path(context.workspace_root, operation.path)
        relative = target.relative_to(context.workspace_root).as_posix()
        if relative in converted:
            raise PatchParseError(f"Begin Patch 对同一路径定义了多次操作：{relative}")
        converted[relative] = _convert_operation(operation, target, relative)
    return "".join(converted.values())
