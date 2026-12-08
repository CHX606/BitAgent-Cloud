"""Validate and apply the supported text patch formats."""

import asyncio
from time import perf_counter

from bit_agent.security.paths import PathSecurityError
from bit_agent.tools.common import path_error_result, result, safe_path
from bit_agent.tools.context import ToolContext
from bit_agent.tools.models import ToolResult, ToolStatus
from bit_agent.tools.patches.begin import normalize_patch
from bit_agent.tools.patches.errors import PatchFileLimitError, PatchParseError
from bit_agent.tools.patches.process import _process_output, _run_git_apply
from bit_agent.tools.patches.unified import affected_paths, patch_changed_lines, patch_deletes_files

__all__ = ["apply_patch", "patch_changed_lines", "patch_deletes_files"]


class _InvalidPatch(ValueError):
    pass


class _OversizedPatch(ValueError):
    pass


def _encode(patch: str, limit: int, label: str) -> bytes:
    if not isinstance(patch, str) or not patch.strip() or "\x00" in patch:
        raise _InvalidPatch("patch 必须是非空且不含空字节的字符串")
    try:
        data = patch.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _InvalidPatch("patch 必须是有效的 UTF-8 文本") from exc
    if len(data) > limit:
        raise _OversizedPatch(f"{label}超过 {limit} 字节")
    return data


def _prepare(context: ToolContext, patch: str) -> tuple[bytes, list[str]]:
    data = _encode(patch, context.max_patch_bytes, "补丁")
    normalized = normalize_patch(context, patch)
    if normalized != patch:
        data = _encode(normalized, context.max_patch_bytes, "转换后的补丁")
    paths = affected_paths(normalized)
    if len(paths) > context.max_patch_files:
        raise PatchFileLimitError(len(paths), context.max_patch_files)
    return data, list(dict.fromkeys(safe_path(context, path)[1] for path in paths))


def _outcome(context, started, paths, outcome, check) -> ToolResult | None:
    if outcome.start_error is not None:
        return result(
            context,
            "apply_patch",
            started,
            status=ToolStatus.ERROR,
            code="INTERNAL_ERROR",
            message=f"无法启动 git：{outcome.start_error}",
            paths=None if check else paths,
        )
    if not outcome.timed_out and outcome.returncode == 0:
        return None
    output, truncated = _process_output(outcome, context.max_output_bytes)
    if outcome.timed_out:
        action = "补丁预检" if check else "应用补丁"
        message = f"{action}超过 {context.timeout_seconds} 秒"
        status, code = ToolStatus.TIMEOUT, "PROCESS_TIMEOUT"
    else:
        message = output or (
            "git apply --check 拒绝了补丁" if check else "补丁预检通过，但应用失败"
        )
        status, code = ToolStatus.ERROR, "PATCH_REJECTED"
    return result(
        context,
        "apply_patch",
        started,
        status=status,
        output=output or None,
        code=code,
        message=message,
        retryable=True,
        truncated=truncated,
        paths=paths,
    )


async def apply_patch(context: ToolContext, patch: str) -> ToolResult:
    started = perf_counter()
    try:
        data, paths = _prepare(context, patch)
    except PathSecurityError as exc:
        return path_error_result(context, "apply_patch", started, exc)
    except (_InvalidPatch, _OversizedPatch, PatchParseError) as exc:
        code, status = {
            _InvalidPatch: ("INVALID_ARGUMENT", ToolStatus.ERROR),
            _OversizedPatch: ("PATCH_TOO_LARGE", ToolStatus.REJECTED),
            PatchFileLimitError: ("TOO_MANY_FILES", ToolStatus.REJECTED),
            PatchParseError: ("PATCH_REJECTED", ToolStatus.ERROR),
        }[type(exc)]
        return result(
            context,
            "apply_patch",
            started,
            status=status,
            code=code,
            message=str(exc),
            retryable=status is ToolStatus.ERROR,
        )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + context.timeout_seconds
    for check in (True, False):
        outcome = await _run_git_apply(
            str(context.workspace_root), data, check=check, timeout=deadline - loop.time()
        )
        problem = _outcome(context, started, paths, outcome, check)
        if problem is not None:
            return problem
    return result(
        context,
        "apply_patch",
        started,
        status=ToolStatus.SUCCESS,
        output="Patch applied",
        paths=paths,
    )
