"""Phase 5：多人并发任务压测（PostgreSQL + git worktree + Docker 热池 + 有界槽位调度器）。

模型用 ScriptedToolModel（固定工具调用 + 随机延迟），测的是平台本身在并发下的正确性与资源调度：
1. N 个任务同时提交，经固定槽位调度器执行 Agent 循环，挂起待审批时归还槽位；
2. 每个补丁由两名维护者同时批准，乐观锁只放行一人，获胜者领槽位进沙箱做基线差分验收；
3. 校验：事件序号连续、状态跃迁合法、审批单赢家、Token 账本平衡、分支互不相同、无残留容器；
4. 对照实验：把旧版“先读后写”的计量与事件追加逻辑原样复制，在同样并发下统计丢失更新与序号冲突。

用法：.venv\\Scripts\\python.exe -m benchmarks.run_phase5_concurrency_stress --tasks 40 --slots 8
输出：benchmarks/results/phase5_concurrency_stress.json
"""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import json
from pathlib import Path
import random
import shutil
import subprocess
from time import perf_counter
from typing import Any

from bit_agent.cloud.agent_loop import AgentLoopConfig
from bit_agent.cloud.db import ALLOWED_STATE_TRANSITIONS, CloudStore, OptimisticLockConflictError
from bit_agent.cloud.orchestrator import CloudAgentOrchestrator
from bit_agent.cloud.paths import PROJECT_ROOT, load_cloud_env
from bit_agent.cloud.sandbox_pool import SandboxPoolManager
from bit_agent.cloud.scheduler import TaskScheduler
from bit_agent.cloud.scripted_model import ScriptedToolModel
from bit_agent.cloud.worktree import GitWorktreeManager, force_rmtree

load_cloud_env()

RESULTS_PATH = PROJECT_ROOT / "benchmarks" / "results" / "phase5_concurrency_stress.json"
PROJECT_ID = "stress_proj"
NS = "p5stress"
REPO = {
    "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n",
    "src/calc.py": "def clamp_non_negative(val: float) -> float:\n    return val\n",
    "tests/test_calc.py": (
        "from calc import clamp_non_negative\n\n\n"
        "def test_positive():\n    assert clamp_non_negative(5.0) == 5.0\n"
    ),
}
STEPS = [
    ("read_file", {"path": "src/calc.py"}),
    ("replace_in_file", {"path": "src/calc.py", "old_text": "    return val\n", "new_text": "    return max(0.0, val)\n"}),
    ("submit_patch", {"summary": "clamp", "lesson_title": "边界", "lesson_content": "覆盖负数"}),
]
TOKENS_PER_CALL = (800, 120)


def _reset(store: CloudStore, wt: GitWorktreeManager) -> None:
    with store.session() as db:
        db.execute("DELETE FROM security_audit_logs WHERE project_id = ?", (PROJECT_ID,))
        for tbl in ("trace_spans", "task_events"):
            db.execute(
                f"DELETE FROM {tbl} WHERE task_id IN (SELECT task_id FROM agent_tasks WHERE project_id = ?)",
                (PROJECT_ID,),
            )
        db.execute("DELETE FROM patch_approvals WHERE project_id = ?", (PROJECT_ID,))
        db.execute("DELETE FROM agent_tasks WHERE project_id = ?", (PROJECT_ID,))
        db.execute("DELETE FROM project_members WHERE project_id = ?", (PROJECT_ID,))
        db.execute("DELETE FROM projects WHERE project_id = ?", (PROJECT_ID,))
    for p in (wt.base_repo_path(PROJECT_ID), wt.worktrees_dir / PROJECT_ID):
        force_rmtree(p)
    # 清理上一次异常退出残留的本压测命名空间容器
    ids = subprocess.run(["docker", "ps", "-aq", "--filter", f"label=bitagent.ns={NS}"], capture_output=True, text=True).stdout.split()
    if ids:
        subprocess.run(["docker", "rm", "-f", *ids], capture_output=True)


def _check_integrity(store: CloudStore, task_ids: list[str]) -> dict[str, Any]:
    gaps, bad_transitions, statuses = [], [], {}
    for tid in task_ids:
        events = store.list_task_events(tid)
        seqs = [e["seq"] for e in events]
        if seqs != list(range(1, len(seqs) + 1)):
            gaps.append(tid)
        for e in events:
            if e["event_type"].startswith("STATE_"):
                frm, to = e["payload"].get("from"), e["payload"].get("to")
                if frm != to and to not in ALLOWED_STATE_TRANSITIONS.get(frm, set()):
                    bad_transitions.append((tid, frm, to))
        st = store.get_task(tid)["status"]
        statuses[st] = statuses.get(st, 0) + 1
    tasks = [store.get_task(t) for t in task_ids]
    proj = store.get_project(PROJECT_ID)
    return {
        "final_status_counts": statuses,
        "tasks_with_event_seq_gaps": len(gaps),
        "invalid_state_transitions": len(bad_transitions),
        "distinct_branches": len({t["branch_name"] for t in tasks}),
        "ledger_sum_of_tasks": sum(int(t["tokens_used"]) for t in tasks),
        "ledger_project_today": int(proj["tokens_used_today"]),
        "ledger_expected": len(task_ids) * len(STEPS) * sum(TOKENS_PER_CALL),
    }


def _leftover_containers() -> int:
    proc = subprocess.run(
        ["docker", "ps", "-a", "-q", "--filter", f"label=bitagent.ns={NS}"], capture_output=True, text=True
    )
    return len([x for x in proc.stdout.split() if x.strip()])


# ---------- 对照实验：旧版逻辑原样复制（仅用于证明问题存在，生产代码已替换） ----------


def _legacy_meter(store: CloudStore, task_id: str, tokens: int) -> None:
    """旧版 meter_step_and_tokens 的核心：读出当前值，在应用层加完再写回。"""
    with store.session() as db:
        t = db.fetchone("SELECT * FROM agent_tasks WHERE task_id = ?", (task_id,))
        proj = db.fetchone("SELECT * FROM projects WHERE project_id = ?", (t["project_id"],))
        db.execute(
            "UPDATE agent_tasks SET tokens_used = ? WHERE task_id = ?",
            (int(t["tokens_used"]) + tokens, task_id),
        )
        db.execute(
            "UPDATE projects SET tokens_used_today = ? WHERE project_id = ?",
            (int(proj["tokens_used_today"]) + tokens, t["project_id"]),
        )


def _legacy_append(store: CloudStore, task_id: str) -> None:
    """旧版 append_task_event：先查 MAX(seq) 再插入 MAX+1。"""
    with store.session() as db:
        row = db.fetchone("SELECT COALESCE(MAX(seq), 0) AS m FROM task_events WHERE task_id = ?", (task_id,))
        db.execute(
            "INSERT INTO task_events(task_id, seq, event_type, actor_id, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, int(row["m"]) + 1, "TOOL_CALL", "legacy", "{}", datetime.now(UTC).isoformat()),
        )


def _race(store: CloudStore, fn: Any, task_id: str, threads: int, per_thread: int) -> int:
    errors = 0

    def worker(_: int) -> int:
        e = 0
        for _i in range(per_thread):
            try:
                fn(store, task_id)
            except Exception:
                e += 1
        return e

    with ThreadPoolExecutor(max_workers=threads) as ex:
        errors = sum(ex.map(worker, range(threads)))
    return errors


def legacy_vs_atomic(store: CloudStore, orch: CloudAgentOrchestrator, threads: int = 16, per_thread: int = 50) -> dict[str, Any]:
    total = threads * per_thread
    out: dict[str, Any] = {"threads": threads, "operations": total, "tokens_per_op": 10}

    def fresh_task(title: str) -> str:
        with store.session() as db:
            db.execute("UPDATE projects SET tokens_used_today = 0 WHERE project_id = ?", (PROJECT_ID,))
        return orch.submit_task(
            project_id=PROJECT_ID, creator_id="dev_0", title=title, goal="x",
            token_budget=10_000_000, max_steps=1_000_000,
        )["task_id"]

    tid = fresh_task("legacy-meter")
    errs = _race(store, lambda s, t: _legacy_meter(s, t, 10), tid, threads, per_thread)
    got = int(store.get_task(tid)["tokens_used"])
    out["legacy_read_modify_write_meter"] = {
        "expected_tokens": total * 10,
        "recorded_tokens": got,
        "lost_updates": (total * 10 - got) // 10,
        "errors": errs,
    }

    tid = fresh_task("atomic-meter")
    errs = _race(store, lambda s, t: s.meter_step_and_tokens(t, step_increment=0, tokens_delta=10), tid, threads, per_thread)
    got = int(store.get_task(tid)["tokens_used"])
    out["atomic_meter"] = {
        "expected_tokens": total * 10,
        "recorded_tokens": got,
        "lost_updates": (total * 10 - got) // 10,
        "errors": errs,
    }

    tid = fresh_task("legacy-append")
    base = len(store.list_task_events(tid))
    errs = _race(store, _legacy_append, tid, threads, per_thread)
    out["legacy_max_plus_one_append"] = {
        "attempted": total,
        "inserted": len(store.list_task_events(tid)) - base,
        "primary_key_conflicts": errs,
    }

    tid = fresh_task("locked-append")
    base = len(store.list_task_events(tid))
    errs = _race(
        store,
        lambda s, t: s.append_task_event(t, event_type="TOOL_CALL", actor_id="new", payload={}),
        tid,
        threads,
        per_thread,
    )
    seqs = [e["seq"] for e in store.list_task_events(tid)]
    out["locked_append"] = {
        "attempted": total,
        "inserted": len(seqs) - base,
        "errors": errs,
        "contiguous": seqs == list(range(1, len(seqs) + 1)),
    }
    with store.session() as db:
        db.execute("UPDATE projects SET tokens_used_today = 0 WHERE project_id = ?", (PROJECT_ID,))
    return out


async def run(args: argparse.Namespace) -> dict[str, Any]:
    store = CloudStore()
    wt = GitWorktreeManager(workspace_root=PROJECT_ROOT / "workspaces_runtime" / "phase5_stress")
    _reset(store, wt)
    repo_path, _ = wt.init_or_register_project_repo(PROJECT_ID, seed_files=REPO)
    store.upsert_project(
        project_id=PROJECT_ID, name="并发压测", repo_path=str(repo_path),
        daily_token_budget=50_000_000, max_steps_per_task=20,
    )
    devs = [f"dev_{i}" for i in range(4)]
    for u in devs:
        store.upsert_user(u, u, u)
        store.set_project_member(PROJECT_ID, u, "developer")
    for u in ("bob_maintainer", "erin_maintainer"):
        store.upsert_user(u, u, u)
        store.set_project_member(PROJECT_ID, u, "maintainer")

    pool = SandboxPoolManager(pool_size=args.pool, pool_namespace=NS)
    await pool.start()
    orch = CloudAgentOrchestrator(store=store, worktree_manager=wt, sandbox_pool=pool, artifacts_dir="artifacts/phase5_stress")
    sched = TaskScheduler(orch, slots=args.slots)
    rng = random.Random(42)

    t_submit = perf_counter()
    task_ids = [
        orch.submit_task(project_id=PROJECT_ID, creator_id=devs[i % 4], title=f"t{i}", goal="负数截断为 0")["task_id"]
        for i in range(args.tasks)
    ]
    submit_ms = (perf_counter() - t_submit) * 1000

    def cfg() -> AgentLoopConfig:
        main = ScriptedToolModel(STEPS, latency_s=(0.3, 1.2), tokens_per_call=TOKENS_PER_CALL, rng=random.Random(rng.random()))
        return AgentLoopConfig(subagent_mode="off", model_factory=lambda role: main)

    t0 = perf_counter()
    phase1 = await asyncio.gather(*(sched.run_agent_phase(t, agent_config=cfg()) for t in task_ids))
    phase1_s = perf_counter() - t0

    async def approve(res: dict[str, Any]) -> tuple[int, int]:
        ap = res.get("approval")
        if not ap:
            return 0, 0
        outs = await asyncio.gather(
            *(
                sched.run_verify_phase(ap["approval_id"], reviewer_id=r, expected_version=ap["version"], decision="APPROVED")
                for r in ("bob_maintainer", "erin_maintainer")
            ),
            return_exceptions=True,
        )
        wins = sum(1 for o in outs if isinstance(o, dict))
        conflicts = sum(1 for o in outs if isinstance(o, OptimisticLockConflictError))
        return wins, conflicts

    t1 = perf_counter()
    approvals = await asyncio.gather(*(approve(r) for r in phase1))
    phase2_s = perf_counter() - t1
    total_s = perf_counter() - t0

    integrity = _check_integrity(store, task_ids)
    integrity["phase1_failures"] = [
        {"task_id": r["task"]["task_id"], "error": r["task"].get("error_message", "")[:300]}
        for r in phase1
        if not r.get("approval")
    ]
    pool_stats = {"total_warm_leases": pool._total_warm_leases, "destroyed": pool._total_destroyed}
    await pool.close()
    await asyncio.sleep(3)
    integrity["leftover_sandbox_containers"] = _leftover_containers()
    integrity["approvals_single_winner"] = sum(1 for w, _c in approvals if w == 1)
    integrity["approval_conflicts_409"] = sum(c for _w, c in approvals)

    comparison = legacy_vs_atomic(store, orch)
    store.close()
    return {
        "benchmark": "phase5_concurrency_stress",
        "measured_at": datetime.now(UTC).isoformat(),
        "database_engine": "postgresql" if store.is_postgres else "sqlite",
        "model": "ScriptedToolModel（固定 3 次工具调用，每次 0.3~1.2s 随机延迟，模拟真实模型耗时）",
        "parameters": {"tasks": args.tasks, "slots": args.slots, "warm_pool": args.pool, "developers": 4, "maintainers": 2},
        "timing": {
            "submit_all_ms": round(submit_ms, 1),
            "submit_per_task_ms": round(submit_ms / args.tasks, 1),
            "agent_phase_s": round(phase1_s, 2),
            "approve_and_verify_phase_s": round(phase2_s, 2),
            "total_s": round(total_s, 2),
            "throughput_tasks_per_min": round(args.tasks / total_s * 60, 1),
        },
        "scheduler": sched.stats(),
        "sandbox_pool": pool_stats,
        "integrity": integrity,
        "legacy_vs_new_under_contention": comparison,
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--tasks", type=int, default=40)
    p.add_argument("--slots", type=int, default=8)
    p.add_argument("--pool", type=int, default=4)
    p.add_argument("--output", default=str(RESULTS_PATH))
    args = p.parse_args()
    result = asyncio.run(run(args))
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("timing", "scheduler", "integrity", "legacy_vs_new_under_contention")}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
