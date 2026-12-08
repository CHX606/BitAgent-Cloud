"""Run git apply and collect its bounded diagnostic output."""

import asyncio
import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from bit_agent.tools.common import truncate_text


@dataclass(frozen=True, slots=True)
class _ProcessOutcome:
    returncode: int | None
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False
    start_error: str | None = None


def _git_environment(workspace_root: str) -> dict[str, str]:
    environment = os.environ.copy()
    parent = str(Path(workspace_root).resolve().parent)
    existing = environment.get("GIT_CEILING_DIRECTORIES")
    environment["GIT_CEILING_DIRECTORIES"] = (
        os.pathsep.join((parent, existing)) if existing else parent
    )
    return environment


async def _run_git_apply(
    workspace_root: str,
    patch_bytes: bytes,
    *,
    check: bool,
    timeout: float,
) -> _ProcessOutcome:
    arguments = ["git", "apply", "--no-index", "--whitespace=nowarn"]
    if check:
        arguments.append("--check")
    arguments.append("-")

    try:
        process = await asyncio.create_subprocess_exec(
            *arguments,
            cwd=workspace_root,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_git_environment(workspace_root),
        )
    except OSError as exc:
        return _ProcessOutcome(returncode=None, start_error=str(exc))

    return await _collect(process, patch_bytes, timeout)


async def _collect(process, patch_bytes: bytes, timeout: float) -> _ProcessOutcome:
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(patch_bytes),
            timeout=max(0.001, timeout),
        )
    except TimeoutError:
        with suppress(ProcessLookupError):
            process.kill()
        stdout, stderr = await process.communicate()
        return _ProcessOutcome(
            returncode=process.returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=True,
        )
    except asyncio.CancelledError:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
        raise

    return _ProcessOutcome(process.returncode, stdout, stderr)


def _process_output(outcome: _ProcessOutcome, max_bytes: int) -> tuple[str, bool]:
    stdout = outcome.stdout.decode("utf-8", errors="replace").strip()
    stderr = outcome.stderr.decode("utf-8", errors="replace").strip()
    combined = "\n".join(part for part in (stdout, stderr) if part)
    return truncate_text(combined, max_bytes)
