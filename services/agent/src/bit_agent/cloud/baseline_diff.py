"""增量基线差分验收诊断器（迁移并升级自原桌面版 verification_support/comparison）。

解决痛点：
真实企业仓库主干往往存在历史存量失败单测或静态告警。
通过对比 `base_commit` 与当前任务补丁分支的真实沙箱运行结果，精准拆解：
- `pre_existing_failures` : 修改前基线就已失败、本轮未恶化的历史存量问题（不误拦当前任务）；
- `fixed_failures`        : 修改前失败、本轮补丁修复转绿的用例；
- `new_regressions`       : 修改前通过、本轮补丁新引入的回归破损（严格阻断合并！）。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import Any

from bit_agent.cloud._legacy_comparison import compare_with_baseline

PYTEST_NODE_STATUS_RE = re.compile(
    r"^(?P<node>\S+::\S+)\s+(?P<status>PASSED|FAILED|ERROR)\b",
    flags=re.MULTILINE,
)
PYTEST_SHORT_FAIL_RE = re.compile(
    r"^(?:FAILED|ERROR)\s+(?P<node>\S+::\S+)",
    flags=re.MULTILINE,
)


@dataclass(frozen=True)
class BaselineDiffReport:
    verdict: str  # "PASSED" | "PASSED_WITH_PRE_EXISTING" | "FAILED_NEW_REGRESSION" | "EXECUTION_ERROR"
    legacy_summary_verdict: str
    legacy_summary_note: str
    baseline_exit_code: int
    patched_exit_code: int
    baseline_passed_nodes: list[str] = field(default_factory=list)
    baseline_failed_nodes: list[str] = field(default_factory=list)
    patched_passed_nodes: list[str] = field(default_factory=list)
    patched_failed_nodes: list[str] = field(default_factory=list)
    fixed_failures: list[str] = field(default_factory=list)
    pre_existing_failures: list[str] = field(default_factory=list)
    new_regressions: list[str] = field(default_factory=list)
    baseline_duration_ms: float = 0.0
    patched_duration_ms: float = 0.0
    # 没通过时补丁分支的报错输出摘录（审批人和发起人要知道“为什么失败”，不只是失败用例名）
    failure_output: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def extract_pytest_nodes(stdout: str, stderr: str = "") -> tuple[set[str], set[str]]:
    """从 `pytest -v` 输出提取通过与失败的精确测试节点集合。"""
    combined = f"{stdout}\n{stderr}"
    passed: set[str] = set()
    failed: set[str] = set()
    for m in PYTEST_NODE_STATUS_RE.finditer(combined):
        node = m.group("node").strip()
        st = m.group("status")
        if st == "PASSED":
            passed.add(node)
        else:
            failed.add(node)
    for m in PYTEST_SHORT_FAIL_RE.finditer(combined):
        failed.add(m.group("node").strip())
    passed -= failed
    return passed, failed


_FAILURE_HEADERS = re.compile(r"^=+ (FAILURES|ERRORS) =+$", re.MULTILINE)


def failure_excerpt(stdout: str, stderr: str = "", *, limit: int = 6000) -> str:
    """测试失败时给人看的那一段输出：pytest 从 FAILURES / ERRORS 段开始，其他命令取末尾。"""
    text = f"{stdout}\n{stderr}".strip()
    if not text:
        return ""
    m = _FAILURE_HEADERS.search(text)
    if m:
        text = text[m.start():]
    if len(text) <= limit:
        return text
    head = int(limit * 0.7)
    return text[:head] + "\n…（中间省略）…\n" + text[-(limit - head):]


def diagnose_incremental_baseline(
    *,
    command: list[str],
    baseline_run: dict[str, Any],
    patched_run: dict[str, Any],
) -> BaselineDiffReport:
    """对比基线提交与补丁分支在沙箱内的执行结果，输出增量差分验收结论。"""
    if patched_run.get("timed_out") or patched_run.get("start_error"):
        return BaselineDiffReport(
            verdict="EXECUTION_ERROR",
            legacy_summary_verdict="FAILED",
            legacy_summary_note=str(
                patched_run.get("start_error") or "沙箱执行超时或被系统资源限制强杀"
            ),
            baseline_exit_code=int(baseline_run.get("exit_code", -1)),
            patched_exit_code=int(patched_run.get("exit_code", -1)),
            baseline_duration_ms=float(baseline_run.get("duration_ms", 0.0)),
            patched_duration_ms=float(patched_run.get("duration_ms", 0.0)),
            failure_output=failure_excerpt(str(patched_run.get("stdout", "")), str(patched_run.get("stderr", ""))),
        )

    base_pass, base_fail = extract_pytest_nodes(
        str(baseline_run.get("stdout", "")), str(baseline_run.get("stderr", ""))
    )
    patch_pass, patch_fail = extract_pytest_nodes(
        str(patched_run.get("stdout", "")), str(patched_run.get("stderr", ""))
    )

    fixed = sorted(base_fail - patch_fail)
    pre_existing = sorted(base_fail & patch_fail)
    new_reg = sorted(patch_fail - base_fail)

    legacy_curr = {
        "stdout": str(patched_run.get("stdout", "")),
        "stderr": str(patched_run.get("stderr", "")),
        "exit_code": int(patched_run.get("exit_code", 0)),
        "timed_out": bool(patched_run.get("timed_out", False)),
        "start_error": patched_run.get("start_error"),
    }
    legacy_base = {
        "stdout": str(baseline_run.get("stdout", "")),
        "stderr": str(baseline_run.get("stderr", "")),
        "exit_code": int(baseline_run.get("exit_code", 0)),
        "timed_out": bool(baseline_run.get("timed_out", False)),
        "start_error": baseline_run.get("start_error"),
    }
    if int(patched_run.get("exit_code", 0)) == 0 and not new_reg:
        legacy_verdict, legacy_note = "PASSED", "全部测试用例通过"
    else:
        legacy_verdict, legacy_note = compare_with_baseline(command, legacy_curr, legacy_base)

    if new_reg:
        verdict = "FAILED_NEW_REGRESSION"
    elif int(patched_run.get("exit_code", 0)) == 0 and not patch_fail:
        verdict = "PASSED"
    elif not new_reg and pre_existing and (len(patch_pass) > 0):
        verdict = "PASSED_WITH_PRE_EXISTING"
    elif int(patched_run.get("exit_code", 0)) != 0 and int(baseline_run.get("exit_code", 0)) == 0:
        verdict = "FAILED_NEW_REGRESSION"
    else:
        verdict = "EXECUTION_ERROR"

    return BaselineDiffReport(
        verdict=verdict,
        legacy_summary_verdict=legacy_verdict,
        legacy_summary_note=legacy_note,
        baseline_exit_code=int(baseline_run.get("exit_code", 0)),
        patched_exit_code=int(patched_run.get("exit_code", 0)),
        baseline_passed_nodes=sorted(base_pass),
        baseline_failed_nodes=sorted(base_fail),
        patched_passed_nodes=sorted(patch_pass),
        patched_failed_nodes=sorted(patch_fail),
        fixed_failures=fixed,
        pre_existing_failures=pre_existing,
        new_regressions=new_reg,
        baseline_duration_ms=float(baseline_run.get("duration_ms", 0.0)),
        patched_duration_ms=float(patched_run.get("duration_ms", 0.0)),
        failure_output=(
            "" if verdict == "PASSED"
            else failure_excerpt(str(patched_run.get("stdout", "")), str(patched_run.get("stderr", "")))
        ),
    )
