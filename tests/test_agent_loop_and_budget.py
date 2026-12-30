"""主 Agent 工具循环、子 Agent、预算熔断、并发账本与调度槽位测试。

模型用 ScriptedToolModel 固定输出，数据库用 SQLite，git worktree 与 MCP 网关都是真实实现；
最后一个用例需要 Docker，会真的在禁网热池里跑测试并走完审批验收。
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
from typing import Any

import pytest

from bit_agent.cloud.agent_loop import AgentLoopConfig
from bit_agent.cloud.db import BudgetCircuitOpenError, CloudStore, _budget_day
from bit_agent.cloud.orchestrator import CloudAgentOrchestrator
from bit_agent.cloud.sandbox_pool import SandboxPoolManager
from bit_agent.cloud.scheduler import TaskScheduler
from bit_agent.cloud.scripted_model import ScriptedToolModel
from bit_agent.cloud.worktree import GitWorktreeManager

REPO = {
    "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n",
    "src/calc.py": "def clamp_non_negative(val: float) -> float:\n    return val\n",
    "tests/test_calc.py": (
        "from calc import clamp_non_negative\n\n"
        "def test_positive():\n    assert clamp_non_negative(5.0) == 5.0\n\n"
        "def test_negative_clamped():\n    assert clamp_non_negative(-3.0) == 0.0\n"
    ),
}
FIX = (
    "replace_in_file",
    {"path": "src/calc.py", "old_text": "    return val\n", "new_text": "    return max(0.0, val)\n"},
)
SUBMIT = (
    "submit_patch",
    {"summary": "负数未被截断为 0", "lesson_title": "边界值截断", "lesson_content": "金额类函数要覆盖负数边界"},
)


def _docker_ok() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=10).returncode == 0
    except Exception:
        return False


def _setup(
    tmp_path: Path,
    *,
    daily_budget: int = 500_000,
    max_steps: int = 20,
    pool_size: int = 1,
) -> tuple[CloudStore, CloudAgentOrchestrator, SandboxPoolManager]:
    store = CloudStore(database_url=f"sqlite:///{(tmp_path / 'agent.db').as_posix()}")
    wt = GitWorktreeManager(workspace_root=tmp_path / "ws")
    repo_path, _head = wt.init_or_register_project_repo("proj_ag", seed_files=REPO)
    store.upsert_user("alice", "alice", "Alice Dev")
    store.upsert_user("bob", "bob", "Bob Maintainer")
    store.upsert_user("erin", "erin", "Erin Maintainer")
    store.upsert_project(
        project_id="proj_ag",
        name="Agent Loop",
        repo_path=str(repo_path),
        daily_token_budget=daily_budget,
        max_steps_per_task=max_steps,
    )
    store.set_project_member("proj_ag", "alice", "developer")
    store.set_project_member("proj_ag", "bob", "maintainer")
    store.set_project_member("proj_ag", "erin", "maintainer")
    pool = SandboxPoolManager(pool_size=pool_size, pool_namespace=f"ut{tmp_path.name[-6:]}")
    orch = CloudAgentOrchestrator(
        store=store, worktree_manager=wt, sandbox_pool=pool, artifacts_dir=tmp_path / "artifacts"
    )
    return store, orch, pool


def _cfg(main: ScriptedToolModel, sub_factory: Any = None, **kw: Any) -> AgentLoopConfig:
    def factory(role: str) -> Any:
        if role == "main":
            return main
        return sub_factory() if sub_factory else ScriptedToolModel([])

    kw.setdefault("check_before_submit", False)  # 提交前的自动测试要起容器，单独在 test_precheck.py 里测
    return AgentLoopConfig(model_factory=factory, **kw)


async def test_agent_loop_stages_patch_without_touching_disk(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")
    main = ScriptedToolModel(
        [
            ("list_files", {"directory": ".", "recursive": True}),
            ("read_file", {"path": "src/calc.py"}),
            FIX,
            SUBMIT,
        ]
    )
    res = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(main))

    assert res["task"]["status"] == "WAITING_APPROVAL"
    assert "max(0.0, val)" in res["approval"]["patched_files"]["src/calc.py"]
    # 审批前工作区磁盘上的文件保持原样
    on_disk = (Path(res["task"]["worktree_path"]) / "src/calc.py").read_text(encoding="utf-8")
    assert "return val\n" in on_disk
    # 每次模型调用都计入步数与 Token：公共 MCP 1 步 + 4 次模型调用
    assert res["task"]["steps_used"] == 5
    assert res["task"]["tokens_used"] == 4 * 920
    m = res["agent_metrics"]
    assert m["llm_calls"] == 4 and m["tool_calls"] == 4 and m["submitted"] is True
    events = [e["event_type"] for e in store.list_task_events(task["task_id"])]
    assert events.count("TOOL_CALL") == 4
    assert "AGENT_LOOP_FINISHED" in events
    spans = store.list_spans(task["task_id"])
    assert sum(1 for s in spans if s["span_kind"] == "LLM_CALL") == 4


async def test_agent_cannot_rewrite_existing_tests_or_config(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="改测试作弊", goal="修复截断")
    repro = "from calc import clamp_non_negative\n\n\ndef test_repro():\n    assert clamp_non_negative(-1.0) == 0.0\n"
    main = ScriptedToolModel(
        [
            ("write_file", {"path": "tests/test_calc.py", "content": "def test_x():\n    assert True\n"}),
            ("write_file", {"path": "pyproject.toml", "content": "[tool.pytest.ini_options]\naddopts = '-k nothing'\n"}),
            ("replace_in_file", {"path": "tests/test_calc.py", "old_text": "== 0.0", "new_text": "== -3.0"}),
            ("write_file", {"path": "tests/test_repro_clamp.py", "content": repro}),
            FIX,
            SUBMIT,
        ]
    )
    res = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(main))

    assert set(res["approval"]["patched_files"]) == {"src/calc.py", "tests/test_repro_clamp.py"}
    assert res["agent_metrics"]["denied_tool_calls"] == 3
    denied = [
        a for a in store.list_security_audits("proj_ag", limit=50) if a["decision"] == "DENIED_PROTECTED_FILE"
    ]
    assert len(denied) == 3


async def test_subagents_are_real_model_runs_capped_at_three(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="并行调查", goal="查清截断逻辑")
    main = ScriptedToolModel(
        [
            ("delegate_investigation", {"questions": ["calc 在哪", "测试怎么写", "有无配置", "多余的第四个问题"]}),
            FIX,
            SUBMIT,
        ]
    )

    def sub_factory() -> ScriptedToolModel:
        return ScriptedToolModel(
            [("read_file", {"path": "src/calc.py"})], latency_s=(0.15, 0.15), final_text="calc.py 第 2 行直接返回原值"
        )

    res = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(main, sub_factory))
    m = res["agent_metrics"]
    assert m["subagent_runs"] == 3  # 超出上限的问题被丢弃
    assert m["subagent_peak_concurrency"] == 3  # 三个子 Agent 确实并行
    spans = store.list_spans(task["task_id"])
    assert sum(1 for s in spans if s["span_kind"] == "SUBAGENT_LLM_CALL") == 6
    assert sum(1 for s in spans if s["span_kind"] == "SUBAGENT_READONLY") == 3
    # 子 Agent 的 Token 也计入任务账本：主 3 次 + 子 6 次
    assert res["task"]["tokens_used"] == 9 * 920
    # 子 Agent 不计步数：公共 MCP 1 步 + 主 Agent 3 步
    assert res["task"]["steps_used"] == 4


async def test_investigate_first_runs_three_subagents_before_main(tmp_path: Path) -> None:
    _store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="先调查", goal="负数应截断为 0")
    seen: dict[str, Any] = {}

    def first_main_turn(inp: Any) -> tuple[str, dict[str, Any]]:
        seen["input"] = json.dumps(inp, ensure_ascii=False)
        return FIX

    main = ScriptedToolModel([first_main_turn, SUBMIT])

    def sub_factory() -> ScriptedToolModel:
        return ScriptedToolModel([("read_file", {"path": "src/calc.py"})], final_text="FINDING: calc.py 第 2 行")

    res = await orch.execute_until_approval(
        task["task_id"], agent_config=_cfg(main, sub_factory, subagent_mode="investigate_first")
    )
    assert res["agent_metrics"]["subagent_runs"] == 3
    assert res["agent_metrics"]["subagent_peak_concurrency"] == 3
    # 子 Agent 结论在主 Agent 第一次调用模型前就已经放进输入
    assert seen["input"].count("FINDING: calc.py 第 2 行") == 3


def test_subagent_mode_off_hides_delegate_tool() -> None:
    assert AgentLoopConfig(enable_subagents=False).subagent_mode == "off"
    with pytest.raises(ValueError):
        AgentLoopConfig(subagent_mode="always")


async def test_subagent_has_no_write_tools(tmp_path: Path) -> None:
    _store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="子 Agent 越权", goal="调查")
    main = ScriptedToolModel([("delegate_investigation", {"questions": ["试图改文件"]}), FIX, SUBMIT])

    def sub_factory() -> ScriptedToolModel:
        return ScriptedToolModel([("write_file", {"path": "src/calc.py", "content": "boom = 1\n"})])

    res = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(main, sub_factory))
    patched = res["approval"]["patched_files"]
    assert "boom" not in patched["src/calc.py"]
    assert "max(0.0, val)" in patched["src/calc.py"]


async def test_budget_precheck_blocks_request_before_sending(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(
        project_id="proj_ag", creator_id="alice", title="预算预检", goal="x", token_budget=3_000
    )
    main = ScriptedToolModel([FIX, SUBMIT])
    with pytest.raises(BudgetCircuitOpenError, match="预算不足"):
        await orch.execute_until_approval(
            task["task_id"], agent_config=_cfg(main, reserved_output_tokens=4_000)
        )
    assert main.calls == 0  # 预检失败，请求根本没有发出
    t = store.get_task(task["task_id"])
    assert t["status"] == "FAILED" and t["tokens_used"] == 0


async def test_budget_overrun_is_recorded_then_trips(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(
        project_id="proj_ag", creator_id="alice", title="预算记账", goal="x", token_budget=5_000
    )
    main = ScriptedToolModel(
        [("read_file", {"path": "src/calc.py"}), ("read_file", {"path": "src/calc.py"}), FIX, SUBMIT],
        tokens_per_call=(2_500, 500),
    )
    with pytest.raises(BudgetCircuitOpenError, match="Token 预算熔断"):
        await orch.execute_until_approval(task["task_id"], agent_config=_cfg(main, reserved_output_tokens=50))
    assert main.calls == 2
    t = store.get_task(task["task_id"])
    # 超限那次调用的 Token 也如实入账，不会因熔断而回滚
    assert t["status"] == "FAILED" and t["tokens_used"] == 6_000
    assert store.get_project("proj_ag")["tokens_used_today"] == 6_000


async def test_step_limit_stops_agent_without_submit(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path, max_steps=3)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="步数上限", goal="x")
    main = ScriptedToolModel([("list_files", {"directory": "."})] * 10)
    res = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(main))
    assert res["task"]["status"] == "FAILED"
    assert "步数上限" in res["task"]["error_message"]
    assert res["approval"] is None


def test_concurrent_metering_loses_no_tokens(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path, daily_budget=10_000_000)
    tids = [
        orch.submit_task(
            project_id="proj_ag", creator_id="alice", title=f"t{i}", goal="x", token_budget=1_000_000, max_steps=1_000
        )["task_id"]
        for i in range(4)
    ]

    def worker(i: int) -> None:
        for _ in range(25):
            store.meter_step_and_tokens(tids[i % 4], step_increment=1, tokens_delta=10)

    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(worker, range(8)))
    assert store.get_project("proj_ag")["tokens_used_today"] == 8 * 25 * 10
    assert sum(store.get_task(t)["tokens_used"] for t in tids) == 8 * 25 * 10


def test_concurrent_events_keep_contiguous_sequence(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    tid = orch.submit_task(project_id="proj_ag", creator_id="alice", title="事件", goal="x")["task_id"]
    base = len(store.list_task_events(tid))

    def worker(i: int) -> None:
        for j in range(20):
            store.append_task_event(tid, event_type="TOOL_CALL", actor_id=f"w{i}", payload={"j": j})

    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(worker, range(8)))
    seqs = [e["seq"] for e in store.list_task_events(tid)]
    assert seqs == list(range(1, base + 160 + 1))


def test_daily_budget_resets_on_new_day(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path, daily_budget=1_000)
    with store.session() as db:
        db.execute(
            "UPDATE projects SET tokens_used_today = 1000, budget_day = '2000-01-01' WHERE project_id = 'proj_ag'"
        )
    tid = orch.submit_task(project_id="proj_ag", creator_id="alice", title="跨天", goal="x")["task_id"]
    store.meter_step_and_tokens(tid, step_increment=1, tokens_delta=10)
    proj = store.get_project("proj_ag")
    assert proj["tokens_used_today"] == 10
    assert proj["budget_day"] == _budget_day()


async def test_scheduler_releases_slot_while_waiting_for_approval(tmp_path: Path) -> None:
    _store, orch, _ = _setup(tmp_path)
    sched = TaskScheduler(orch, slots=1)
    t1 = orch.submit_task(project_id="proj_ag", creator_id="alice", title="A", goal="x")["task_id"]
    t2 = orch.submit_task(project_id="proj_ag", creator_id="alice", title="B", goal="x")["task_id"]

    def run(tid: str) -> Any:
        main = ScriptedToolModel([FIX, SUBMIT], latency_s=(0.1, 0.1))
        return sched.run_agent_phase(tid, agent_config=_cfg(main))

    r1, r2 = await asyncio.gather(run(t1), run(t2))
    # 只有 1 个槽位且无人审批：若挂起后不归还槽位，第二个任务会一直等下去
    assert r1["task"]["status"] == r2["task"]["status"] == "WAITING_APPROVAL"
    st = sched.stats()
    assert st["peak_busy_slots"] == 1
    assert st["agent_queue_wait_ms"]["max"] >= 150  # 第二个任务排队等到第一个挂起


@pytest.mark.skipif(not _docker_ok(), reason="需要 Docker")
async def test_end_to_end_sandbox_tests_approval_and_cas(tmp_path: Path) -> None:
    store, orch, pool = _setup(tmp_path, pool_size=2)
    await pool.start()
    try:
        task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="端到端", goal="负数应截断为 0")
        seen: dict[str, str] = {}

        def after_run_tests(inp: Any) -> tuple[str, dict[str, Any]]:
            outs = [i for i in inp if isinstance(i, dict) and i.get("type") == "function_call_output"]
            seen["run_tests"] = str(outs[-1]["output"])
            return SUBMIT

        main = ScriptedToolModel([("run_tests", {}), FIX, ("run_tests", {}), after_run_tests])
        res = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(main))
        assert "exit_code=0" in seen["run_tests"]  # 修复后在沙箱内测试通过
        assert res["agent_metrics"]["test_runs"] == 2

        approval = res["approval"]
        results = await asyncio.gather(
            orch.decide_approval_and_resume(
                approval["approval_id"], reviewer_id="bob", expected_version=approval["version"], decision="APPROVED"
            ),
            orch.decide_approval_and_resume(
                approval["approval_id"], reviewer_id="erin", expected_version=approval["version"], decision="APPROVED"
            ),
            return_exceptions=True,
        )
        winners = [r for r in results if isinstance(r, dict)]
        assert len(winners) == 1  # 两人同时批准，乐观锁只放行一个
        assert winners[0]["task"]["status"] == "SUCCEEDED"
        assert winners[0]["baseline_diff"]["verdict"] in {"PASSED", "PASSED_WITH_PRE_EXISTING"}
        assert store.get_task(task["task_id"])["status"] == "SUCCEEDED"
    finally:
        await pool.close()


def test_commit_refuses_directory_that_is_not_a_worktree(tmp_path: Path) -> None:
    """目录不是独立 worktree 时，git 会解析到外层仓库；提交必须被拒绝，不能落进错误的仓库。"""
    _store, orch, _ = _setup(tmp_path)
    base = orch.worktrees.base_repo_path("proj_ag")
    stray = base / "not_a_worktree"
    stray.mkdir()
    (stray / "x.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="不是独立 worktree"):
        orch.worktrees.commit_all_in_worktree(stray, author_name="alice", message="should not land")
    with pytest.raises(RuntimeError, match="worktree 创建异常"):
        orch.worktrees.assert_worktree_belongs_to(base, stray)


async def test_search_skips_unreadable_env_files(tmp_path: Path) -> None:
    """仓库里有 .env（flask 就有）时，搜索曾经整次被拦下，AI 搜不全代码；应该只跳过这个文件。"""
    import subprocess

    store, orch, _ = _setup(tmp_path)
    repo = orch.worktrees.base_repo_path("proj_ag")
    (repo / ".env").write_text("TOKEN=clamp_secret_value\n", encoding="utf-8")
    subprocess.run(["git", "add", "-f", ".env"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "env"], cwd=repo, check=True)
    seen: list[str] = []

    def after(model_input: Any) -> tuple[str, dict[str, Any]]:
        seen.append(str(model_input))
        return FIX

    t = orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")
    model = ScriptedToolModel([("search_code", {"pattern": "clamp"}), after, SUBMIT])
    res = await orch.execute_until_approval(t["task_id"], agent_config=_cfg(model))
    assert res["task"]["status"] == "WAITING_APPROVAL", res["task"]["error_message"]
    assert "src/calc.py:" in seen[0] and "clamp_secret_value" not in seen[0] and "DENIED" not in seen[0]


async def test_broken_tool_arguments_are_retried(tmp_path: Path) -> None:
    """模型偶尔把参数写坏（真机部署测试里遇到过）：以前整个任务直接失败，现在让它重发一次。"""
    store, orch, _ = _setup(tmp_path)
    inputs: list[Any] = []

    def keep(step: Any) -> Any:
        def run(model_input: Any) -> Any:
            inputs.append(model_input)
            return step
        return run

    broken = ("replace_in_file", '{"path": "src/calc.py", "old_text": "retu')
    t = orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")
    model = ScriptedToolModel([broken, keep(("replace_in_file", {"path": "src/calc.py"})), keep(FIX), SUBMIT])  # 第二次缺必填项
    res = await orch.execute_until_approval(t["task_id"], agent_config=_cfg(model))
    assert res["task"]["status"] == "WAITING_APPROVAL", res["task"]["error_message"]
    assert "参数无法解析" in str(inputs[0]) and "参数无法解析" in str(inputs[1])
    # 写坏的参数不能留在历史里，否则有的模型服务会拒绝后面每一次请求
    calls = [i for i in inputs[1] if isinstance(i, dict) and i.get("type") == "function_call"]
    assert len(calls) == 2 and all(isinstance(json.loads(c["arguments"]), dict) for c in calls)
