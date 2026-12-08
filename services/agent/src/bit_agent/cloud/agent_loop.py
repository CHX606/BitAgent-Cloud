"""BitAgent Cloud 主 Agent 工具调用循环（OpenAI Agents SDK）。

一次任务的执行过程：
1. 主 Agent 在任务独立 worktree 上通过有状态 MCP 会话读代码、搜索、改文件；所有写操作只进入
   会话暂存区，审批通过前不落盘；测试配置与已有测试文件禁止改写。
2. 需要时调用 `delegate_investigation`，派出最多 3 个只读调查子 Agent 并发查代码（每个子 Agent
   都是真实的模型调用，只拿到只读工具），调查结论回传主 Agent。
3. 主 Agent 用 `run_tests` 在 Docker 禁网热池里跑“工作区 + 暂存改动”的测试，多轮修正。
4. 调用 `submit_patch` 结束循环，暂存改动转为待审批补丁。

成本与稳定性：
- 每次调用模型前按估算输入 + 预留输出做预算预检，余额不足直接熔断，不发请求；
- 每次调用后把真实用量原子记账（含子 Agent），超限立即熔断，异常不会被当成普通工具错误吞掉；
- 系统指令 = 静态契约 + 项目稳定结构，跨轮次保持不变，便于命中模型侧前缀缓存；
- 每次调用前经 ContextManager 做 75% -> 60% 水位线压缩与超长工具输出外置。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import re
import tempfile
from time import perf_counter
from typing import Any

from agents import (
    Agent,
    ModelSettings,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    StopAtTools,
    function_tool,
)
from agents.exceptions import MaxTurnsExceeded
from agents.models.interface import Model
from agents.run_config import CallModelData, ModelInputData

from bit_agent.cloud.db import BudgetCircuitOpenError, CloudStore
from bit_agent.cloud.mcp_gateway import RiskGateDeniedError, TaskStatefulMCPSession
from bit_agent.cloud.sandbox_pool import SandboxPoolManager
from bit_agent.context.manager import ContextManager
from bit_agent.context.serialization import estimate_context_tokens
from bit_agent.memory.models import WorkingMemory

MAIN_AGENT_STATIC_INSTRUCTIONS = """你是 BitAgent Cloud 的主控编程 Agent，负责在一个隔离的 git 分支工作区里修复缺陷。

工作方式：
1. 先弄清问题：阅读任务描述，用 list_files / search_code / read_file 定位相关代码；代码较多或线索分散时，
   可以调用 delegate_investigation 一次性派出最多 3 个只读调查子 Agent 并行查不同方向。
2. 先复现再修改：可以新增一个最小复现测试（放在 tests/ 下的新文件），用 run_tests 确认它失败。
3. 做最小修改：用 replace_in_file 精确替换，或用 write_file 写入完整文件。只改与缺陷相关的代码。
4. 验证：用 run_tests 跑全部测试。若有与本任务无关、修改前就失败的历史用例，不要去修它，在总结里说明即可。
5. 确认修复后调用 submit_patch 提交，附上根因总结和一条可复用的经验。

硬性约束（违反会被网关拒绝并记录审计）：
- 禁止修改 pyproject.toml、pytest.ini、setup.cfg、conftest.py 等测试配置，禁止改写或删除已有测试文件，
  不能靠改测试让测试通过；
- 只能访问工作区内的相对路径，禁止读取 .git、.env 或宿主机路径；
- 你的修改在维护者审批前不会写入仓库；必须调用 submit_patch 才算完成。
- read_file 输出每行开头的“行号<TAB>”只是展示用，不属于文件内容，replace_in_file 的 old_text 不要带行号。"""

SUBAGENT_INSTRUCTIONS = """你是只读代码调查子 Agent。你只能使用 list_files、search_code、read_file 查看代码，不能修改任何文件。
针对给定的调查问题查清事实，最后用不超过 12 行的中文给出结论：涉及的文件与行号、关键逻辑、可疑点。
不要猜测没有看过的代码；查不到就直接说明。"""

_SAFE_SELECTOR_TOKEN = re.compile(r"^[A-Za-z0-9_./:\[\]\-]+$")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class AgentLoopConfig:
    """一次 Agent 运行的开关与限额。"""

    # 子 Agent 模式："off" 不提供；"optional" 由主 Agent 自行决定是否调用 delegate_investigation；
    # "investigate_first" 由编排器先固定派出 3 个只读子 Agent 并行调查，再把结论交给主 Agent。
    subagent_mode: str = "optional"
    max_subagents: int = 3
    subagent_max_turns: int = 8
    run_tests_timeout_s: float = 90.0
    test_command: tuple[str, ...] = ("pytest", "-q", "-p", "no:cacheprovider")
    reserved_output_tokens: int = 4_000
    max_output_tokens: int = 8_000
    temperature: float = 0.0
    # 注入模型：参数为角色 "main" / "sub"；测试与压测可注入脚本化模型
    model_factory: Callable[[str], Model] | None = None
    enable_subagents: bool | None = None  # 兼容旧参数：False 等价于 subagent_mode="off"

    def __post_init__(self) -> None:
        if self.enable_subagents is False:
            self.subagent_mode = "off"
        if self.subagent_mode not in {"off", "optional", "investigate_first"}:
            raise ValueError(f"未知 subagent_mode：{self.subagent_mode}")


@dataclass
class AgentRunState:
    """SDK 运行上下文：主 Agent 与子 Agent 共享同一个 MCP 会话、账本与计数器。"""

    task_id: str
    project_id: str
    trace_id: str
    parent_span_id: str
    store: CloudStore
    mcp: TaskStatefulMCPSession
    sandbox_pool: SandboxPoolManager | None
    config: AgentLoopConfig
    working_memory: WorkingMemory
    ctx_mgr: ContextManager
    prefix_hash: str = ""
    submitted: dict[str, str] | None = None
    llm_calls: int = 0
    main_llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    tool_calls: int = 0
    test_runs: int = 0
    subagent_runs: int = 0
    subagent_peak_concurrency: int = 0
    compactions: int = 0
    denied_tool_calls: int = 0
    _active_subagents: int = 0
    _subagent_sem: asyncio.Semaphore | None = None
    _llm_t0: dict[str, float] = field(default_factory=dict)

    @property
    def subagent_sem(self) -> asyncio.Semaphore:
        if self._subagent_sem is None:
            self._subagent_sem = asyncio.Semaphore(self.config.max_subagents)
        return self._subagent_sem


@dataclass
class AgentLoopResult:
    submitted: bool
    summary: str
    lesson_title: str
    lesson_content: str
    staged_files: dict[str, str]
    stop_reason: str
    duration_ms: float
    llm_calls: int
    main_llm_calls: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    tool_calls: int
    test_runs: int
    subagent_runs: int
    subagent_peak_concurrency: int
    compactions: int
    denied_tool_calls: int
    prefix_hash: str

    def metrics(self) -> dict[str, Any]:
        return {
            "submitted": self.submitted,
            "stop_reason": self.stop_reason,
            "duration_ms": round(self.duration_ms, 1),
            "llm_calls": self.llm_calls,
            "main_llm_calls": self.main_llm_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.input_tokens + self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "tool_calls": self.tool_calls,
            "test_runs": self.test_runs,
            "subagent_runs": self.subagent_runs,
            "subagent_peak_concurrency": self.subagent_peak_concurrency,
            "compactions": self.compactions,
            "denied_tool_calls": self.denied_tool_calls,
            "changed_files": sorted(self.staged_files),
        }


def find_budget_error(exc: BaseException | None) -> BudgetCircuitOpenError | None:
    """SDK 可能把工具或钩子里抛出的异常包一层，这里沿异常链找回预算熔断异常。"""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, BudgetCircuitOpenError):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return None


def _cached_tokens_of(response: Any) -> int:
    usage = getattr(response, "usage", None)
    cached = 0
    details = getattr(usage, "input_tokens_details", None)
    if details is not None:
        cached = int(getattr(details, "cached_tokens", 0) or 0)
    raw = getattr(response, "raw_usage", None)
    if not cached and raw is not None:
        # DeepSeek 兼容接口用 prompt_cache_hit_tokens 报告前缀缓存命中
        raw_dict = raw if isinstance(raw, dict) else getattr(raw, "__dict__", {})
        cached = int(raw_dict.get("prompt_cache_hit_tokens", 0) or 0)
    return cached


class BudgetAndTraceHooks(RunHooks[AgentRunState]):
    """模型调用前预检预算、调用后原子记账，并把每次调用与工具执行写入 Span / 事件流。"""

    def __init__(self, role: str) -> None:
        super().__init__()
        self.role = role  # "main" | "sub"

    async def on_llm_start(self, context, agent, system_prompt, input_items) -> None:  # type: ignore[override]
        st: AgentRunState = context.context
        est = (
            estimate_context_tokens(list(input_items), [])
            + len(system_prompt or "") // 3
            + st.config.reserved_output_tokens
        )
        await asyncio.to_thread(
            st.store.check_budget_before_call,
            st.task_id,
            estimated_tokens=est,
            step_increment=1 if self.role == "main" else 0,
        )
        st._llm_t0[agent.name] = perf_counter()

    async def on_llm_end(self, context, agent, response) -> None:  # type: ignore[override]
        st: AgentRunState = context.context
        usage = response.usage
        in_tok = int(getattr(usage, "input_tokens", 0) or 0)
        out_tok = int(getattr(usage, "output_tokens", 0) or 0)
        total = int(getattr(usage, "total_tokens", 0) or 0) or (in_tok + out_tok)
        cached = _cached_tokens_of(response)
        st.llm_calls += 1
        st.input_tokens += in_tok
        st.output_tokens += out_tok
        st.cached_tokens += cached
        if self.role == "main":
            st.main_llm_calls += 1
        t0 = st._llm_t0.pop(agent.name, perf_counter())
        await asyncio.to_thread(
            st.store.record_span,
            {
                "trace_id": st.trace_id,
                "task_id": st.task_id,
                "parent_span_id": st.parent_span_id,
                "span_kind": "LLM_CALL" if self.role == "main" else "SUBAGENT_LLM_CALL",
                "name": agent.name,
                "started_at": _now_iso(),
                "ended_at": _now_iso(),
                "duration_ms": (perf_counter() - t0) * 1000.0,
                "tokens_used": total,
                "attributes": {"input_tokens": in_tok, "output_tokens": out_tok, "cached_tokens": cached},
            },
        )
        # 先记账再判断熔断：这次调用的 Token 已经真实消耗
        await asyncio.to_thread(
            st.store.meter_step_and_tokens,
            st.task_id,
            step_increment=1 if self.role == "main" else 0,
            tokens_delta=total,
            prefix_hash=st.prefix_hash if self.role == "main" else None,
        )

    async def on_tool_start(self, context, agent, tool) -> None:  # type: ignore[override]
        st: AgentRunState = context.context
        st.tool_calls += 1
        await asyncio.to_thread(
            st.store.append_task_event,
            st.task_id,
            event_type="TOOL_CALL",
            actor_id=agent.name,
            payload={"tool": getattr(tool, "name", str(tool)), "role": self.role},
        )


def _numbered(content: str, start_line: int) -> str:
    base = max(start_line, 1)
    return "\n".join(f"{base + i}\t{line}" for i, line in enumerate(content.splitlines()))


def _tool_error(st: AgentRunState, exc: Exception) -> str:
    if isinstance(exc, RiskGateDeniedError):
        st.denied_tool_calls += 1
        return f"DENIED: {exc}"
    return f"ERROR: {exc}"


# ===== 只读工具（主 Agent 与子 Agent 共用）=====


@function_tool(strict_mode=False, failure_error_function=None)
async def list_files(ctx: RunContextWrapper[AgentRunState], directory: str = ".", recursive: bool = False) -> str:
    """列出工作区目录（相对路径）。recursive=true 时列出该目录下全部文件。

    Args:
        directory: 相对目录，默认根目录 "."。
        recursive: 是否递归列出。
    """
    st = ctx.context
    try:
        res = await asyncio.to_thread(
            st.mcp.invoke_read_tool, "list_files", {"directory": directory, "recursive": recursive}
        )
    except (RiskGateDeniedError, ValueError, OSError) as exc:
        return _tool_error(st, exc)
    entries = res["output"]["entries"]
    return "\n".join(f"{e['path']}{'/' if e['is_dir'] else ''}" for e in entries) or "(空目录)"


@function_tool(strict_mode=False, failure_error_function=None)
async def read_file(
    ctx: RunContextWrapper[AgentRunState], path: str, start_line: int = 0, end_line: int = 0
) -> str:
    """读取文件内容（包含你已暂存但未提交的修改）。每行前缀“行号<TAB>”不属于文件内容。

    Args:
        path: 工作区内相对路径。
        start_line: 起始行（从 1 开始，0 表示从头）。
        end_line: 结束行（含，0 表示到文件末尾）。
    """
    st = ctx.context
    try:
        res = await asyncio.to_thread(
            st.mcp.invoke_read_tool,
            "read_file",
            {"path": path, "start_line": start_line, "end_line": end_line},
        )
    except (RiskGateDeniedError, ValueError, OSError, KeyError) as exc:
        return _tool_error(st, exc)
    out = res["output"]
    if out["path"] not in st.working_memory.files_read:
        st.working_memory.files_read.append(out["path"])
    return _numbered(out["content"], start_line) or "(空文件)"


@function_tool(strict_mode=False, failure_error_function=None)
async def search_code(ctx: RunContextWrapper[AgentRunState], pattern: str) -> str:
    """在工作区（含暂存修改）里按字面子串搜索代码，返回 文件:行号: 内容。

    Args:
        pattern: 要搜索的字面字符串（不是正则）。
    """
    st = ctx.context
    try:
        res = await asyncio.to_thread(st.mcp.invoke_read_tool, "search_code", {"pattern": pattern})
    except (RiskGateDeniedError, ValueError, OSError) as exc:
        return _tool_error(st, exc)
    matches = res["output"]["matches"]
    if not matches:
        return "没有匹配结果"
    return "\n".join(f"{m['path']}:{m['line']}: {m['snippet']}" for m in matches)


# ===== 写入与验证工具（仅主 Agent）=====


@function_tool(strict_mode=False, failure_error_function=None)
async def write_file(ctx: RunContextWrapper[AgentRunState], path: str, content: str) -> str:
    """写入完整文件内容（进入待审批暂存区，不直接改仓库）。可用于新增复现测试文件。

    Args:
        path: 工作区内相对路径。
        content: 完整的新文件内容。
    """
    st = ctx.context
    try:
        res = await asyncio.to_thread(st.mcp.stage_file_write, path, content)
    except (RiskGateDeniedError, ValueError, OSError) as exc:
        return _tool_error(st, exc)
    if res["path"] not in st.working_memory.changed_files:
        st.working_memory.changed_files.append(res["path"])
    return f"已暂存 {res['path']}（{res['bytes']} 字节），当前共暂存 {res['staged_files']} 个文件"


@function_tool(strict_mode=False, failure_error_function=None)
async def replace_in_file(
    ctx: RunContextWrapper[AgentRunState], path: str, old_text: str, new_text: str
) -> str:
    """把文件中唯一出现的一段原文替换为新文本（进入待审批暂存区）。

    Args:
        path: 工作区内相对路径。
        old_text: 需要被替换的原文，必须在文件中恰好出现一次，不要带行号前缀。
        new_text: 替换后的文本。
    """
    st = ctx.context
    try:
        res = await asyncio.to_thread(st.mcp.stage_replace_in_file, path, old_text, new_text)
    except (RiskGateDeniedError, ValueError, OSError) as exc:
        return _tool_error(st, exc)
    if res["path"] not in st.working_memory.changed_files:
        st.working_memory.changed_files.append(res["path"])
    return f"已替换并暂存 {res['path']}"


@function_tool(strict_mode=False, failure_error_function=None)
async def run_tests(ctx: RunContextWrapper[AgentRunState], test_selector: str = "") -> str:
    """在 Docker 禁网沙箱里对“工作区 + 你的暂存修改”运行 pytest，返回退出码与输出末尾。

    Args:
        test_selector: 可选，pytest 节点或文件，如 "tests/test_cart.py::test_x"；留空运行全部测试。
    """
    st = ctx.context
    if st.sandbox_pool is None:
        return "ERROR: 当前环境未配置沙箱，无法运行测试"
    tokens = test_selector.split() if test_selector.strip() else []
    if any(t.startswith("-") or not _SAFE_SELECTOR_TOKEN.match(t) for t in tokens):
        return "ERROR: test_selector 只能是测试文件或节点 ID，不能带命令行参数"
    try:
        st.mcp.risk_gate.evaluate_and_audit(
            project_id=st.project_id,
            task_id=st.task_id,
            actor_id=st.mcp.actor_id,
            tool_name="sandbox_verify",
            arguments={"target": test_selector or "all"},
        )
    except RiskGateDeniedError as exc:
        return _tool_error(st, exc)
    st.test_runs += 1
    with tempfile.TemporaryDirectory(prefix="ba_rt_") as tmp:
        ws = await asyncio.to_thread(st.mcp.materialize_overlay, Path(tmp) / "ws")
        res = await st.sandbox_pool.execute_in_warm_pool(
            ws, [*st.config.test_command, *tokens], timeout_s=st.config.run_tests_timeout_s
        )
    output = (res.stdout + "\n" + res.stderr).strip()
    lines = output.splitlines()
    tail = "\n".join(lines[-80:])[-6000:]
    flag = "（超时被强制终止）" if res.timed_out else ""
    return f"exit_code={res.exit_code}{flag}\n{tail}"


async def investigate(st: AgentRunState, questions: list[str]) -> str:
    """并行运行最多 max_subagents 个只读调查子 Agent（每个都是真实模型调用），返回各自结论。"""
    qs = [q.strip() for q in questions if q and q.strip()][: st.config.max_subagents]
    if not qs:
        return "ERROR: 至少提供一个调查问题"

    async def _one(idx: int, question: str) -> str:
        async with st.subagent_sem:
            st._active_subagents += 1
            st.subagent_peak_concurrency = max(st.subagent_peak_concurrency, st._active_subagents)
            st.subagent_runs += 1
            t0 = perf_counter()
            started = _now_iso()
            try:
                agent = Agent[AgentRunState](
                    name=f"Investigator-{idx}",
                    instructions=SUBAGENT_INSTRUCTIONS,
                    tools=[list_files, search_code, read_file],
                    model=_model_for(st, "sub"),
                    model_settings=ModelSettings(
                        temperature=st.config.temperature, max_tokens=2_000
                    ),
                )
                try:
                    result = await Runner.run(
                        agent,
                        question,
                        context=st,
                        max_turns=st.config.subagent_max_turns,
                        hooks=BudgetAndTraceHooks("sub"),
                        run_config=RunConfig(tracing_disabled=True),
                    )
                    answer = str(result.final_output or "").strip() or "（子 Agent 没有给出结论）"
                except MaxTurnsExceeded:
                    answer = "（调查达到轮数上限，未得出完整结论）"
            finally:
                st._active_subagents -= 1
            await asyncio.to_thread(
                st.store.record_span,
                {
                    "trace_id": st.trace_id,
                    "task_id": st.task_id,
                    "parent_span_id": st.parent_span_id,
                    "span_kind": "SUBAGENT_READONLY",
                    "name": f"Investigator-{idx}",
                    "started_at": started,
                    "ended_at": _now_iso(),
                    "duration_ms": (perf_counter() - t0) * 1000.0,
                    "attributes": {"question": question[:300], "read_only_enforced": True},
                },
            )
            return f"### 调查 {idx}：{question}\n{answer}"

    results = await asyncio.gather(*(_one(i + 1, q) for i, q in enumerate(qs)), return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException) and find_budget_error(r):
            raise r
    parts = [r if isinstance(r, str) else f"### 调查失败：{r}" for r in results]
    return "\n\n".join(parts)


def investigate_first_questions(goal: str) -> list[str]:
    """“先调查”模式下编排器固定派出的三个调查方向。"""
    return [
        f"根据问题描述，定位最可能出错的源码位置（文件、函数、行号），说明可疑逻辑。问题描述：{goal}",
        f"阅读 tests/ 下与该问题相关的测试，说明现有测试覆盖了什么、没有覆盖问题描述里的哪种情况。问题描述：{goal}",
        f"梳理与该问题相关的调用链和数据模型（谁调用了可疑函数、相关常量与默认值），指出修改时必须保持的约束。问题描述：{goal}",
    ]


@function_tool(strict_mode=False, failure_error_function=None)
async def delegate_investigation(ctx: RunContextWrapper[AgentRunState], questions: list[str]) -> str:
    """派出最多 3 个只读调查子 Agent 并行调查，返回各自结论。适合代码多、线索分散时使用。

    Args:
        questions: 每个子 Agent 的调查问题（一条一个方向，最多 3 条，写清要查什么）。
    """
    return await investigate(ctx.context, questions)


@function_tool(strict_mode=False, failure_error_function=None)
async def submit_patch(
    ctx: RunContextWrapper[AgentRunState], summary: str, lesson_title: str, lesson_content: str
) -> str:
    """提交暂存的修改等待维护者审批，调用后本次任务结束。

    Args:
        summary: 根因与修改点总结（2-4 句）。
        lesson_title: 一条可复用经验的标题。
        lesson_content: 经验内容（一两句话：根因与以后如何避免）。
    """
    st = ctx.context
    st.submitted = {
        "summary": summary.strip(),
        "lesson_title": lesson_title.strip(),
        "lesson_content": lesson_content.strip(),
    }
    return f"已提交 {len(st.mcp.staged_files)} 个文件的修改，等待审批"


def _model_for(st: AgentRunState, role: str) -> Model | str:
    if st.config.model_factory is not None:
        return st.config.model_factory(role)
    return default_model_factory(role)


def default_model_factory(role: str) -> Model:
    """按 .env 中的 BASE_URL / API_KEY / MODEL 构造 Chat Completions 兼容模型（经 AegisGate 等网关）。"""
    import os

    from agents import OpenAIChatCompletionsModel
    from openai import AsyncOpenAI

    client = AsyncOpenAI(
        api_key=os.environ["API_KEY"].strip(),
        base_url=os.environ["BASE_URL"].strip(),
        timeout=float(os.getenv("MODEL_TIMEOUT_SECONDS", "120")),
        max_retries=2,
        default_headers={"X-Project-Id": os.getenv("AEGISGATE_PROJECT_ID", "bitagent-cloud")},
    )
    return OpenAIChatCompletionsModel(model=os.getenv("MODEL", "deepseek-flash").strip(), openai_client=client)


def build_stable_instructions(
    *, project_id: str, repo_files: list[str], shared_guidelines: list[dict[str, str]]
) -> tuple[str, str]:
    """系统指令 = 静态契约 + 项目稳定结构（文件清单、已审批团队规范），跨轮次不变以命中前缀缓存。"""
    stable = json.dumps(
        {
            "project_id": project_id,
            "repository_files": sorted(repo_files),
            "approved_shared_memories": shared_guidelines,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    text = f"{MAIN_AGENT_STATIC_INSTRUCTIONS}\n\n[项目稳定结构与已审批团队规范]\n{stable}"
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


async def run_main_agent(
    st: AgentRunState,
    *,
    goal: str,
    issues: list[dict[str, Any]],
    shared_guidelines: list[dict[str, str]],
    repo_files: list[str],
    max_turns: int,
) -> AgentLoopResult:
    """运行主 Agent 直到 submit_patch、步数上限或预算熔断。预算熔断异常向上抛给编排器。"""
    instructions, st.prefix_hash = build_stable_instructions(
        project_id=st.project_id, repo_files=repo_files, shared_guidelines=shared_guidelines
    )
    tools = [list_files, read_file, search_code, write_file, replace_in_file, run_tests]
    if st.config.subagent_mode != "off":
        tools.append(delegate_investigation)
    tools.append(submit_patch)

    agent = Agent[AgentRunState](
        name="MainAgent",
        instructions=instructions,
        tools=tools,
        model=_model_for(st, "main"),
        model_settings=ModelSettings(
            temperature=st.config.temperature,
            max_tokens=st.config.max_output_tokens,
            tool_choice="required",
        ),
        tool_use_behavior=StopAtTools(stop_at_tool_names=["submit_patch"]),
        reset_tool_choice=False,
    )

    async def _context_filter(data: CallModelData[AgentRunState]) -> ModelInputData:
        items = list(data.model_data.input)
        prepared = await st.ctx_mgr.prepare(items, working_memory=st.working_memory, tools=[])
        if prepared.compacted:
            st.compactions += 1
        fixed: list[Any] = []
        for item in prepared.items:
            # Chat Completions 兼容服务不一定认识 developer 角色，统一降为 system
            if isinstance(item, dict) and item.get("role") == "developer":
                item = {**item, "role": "system"}
            fixed.append(item)
        return ModelInputData(input=fixed, instructions=data.model_data.instructions)

    t0 = perf_counter()
    user_input = (
        f"【任务目标】\n{goal}\n\n"
        f"【项目公共 MCP 提供的相关 Issue】\n{json.dumps(issues, ensure_ascii=False)}"
    )
    if st.config.subagent_mode == "investigate_first":
        try:
            findings = await investigate(st, investigate_first_questions(goal))
        except Exception as exc:
            budget_exc = find_budget_error(exc)
            if budget_exc is not None:
                raise budget_exc from exc
            raise
        user_input += f"\n\n【只读调查子 Agent 的并行调查结论（仅供参考，以实际代码为准）】\n{findings}"
    stop_reason = "submitted"
    try:
        await Runner.run(
            agent,
            user_input,
            context=st,
            max_turns=max_turns,
            hooks=BudgetAndTraceHooks("main"),
            run_config=RunConfig(tracing_disabled=True, call_model_input_filter=_context_filter),
        )
    except MaxTurnsExceeded:
        stop_reason = "max_turns"
    except Exception as exc:
        budget_exc = find_budget_error(exc)
        if budget_exc is not None:
            raise budget_exc from exc
        raise
    if st.submitted is None and stop_reason == "submitted":
        stop_reason = "ended_without_submit"

    sub = st.submitted or {}
    return AgentLoopResult(
        submitted=st.submitted is not None,
        summary=sub.get("summary", ""),
        lesson_title=sub.get("lesson_title", ""),
        lesson_content=sub.get("lesson_content", ""),
        staged_files=dict(st.mcp.staged_files),
        stop_reason=stop_reason,
        duration_ms=(perf_counter() - t0) * 1000.0,
        llm_calls=st.llm_calls,
        main_llm_calls=st.main_llm_calls,
        input_tokens=st.input_tokens,
        output_tokens=st.output_tokens,
        cached_tokens=st.cached_tokens,
        tool_calls=st.tool_calls,
        test_runs=st.test_runs,
        subagent_runs=st.subagent_runs,
        subagent_peak_concurrency=st.subagent_peak_concurrency,
        compactions=st.compactions,
        denied_tool_calls=st.denied_tool_calls,
        prefix_hash=st.prefix_hash,
    )
