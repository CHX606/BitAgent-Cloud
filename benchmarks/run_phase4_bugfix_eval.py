"""Phase 4：30 个修 bug 任务的端到端效果评测（真实模型 + PostgreSQL + git worktree + Docker 沙箱）。

评测方式参照 SWE-bench：
- 每个任务 = 一个小型 Python 项目 + 一个注入缺陷 + 一段用户视角的问题描述；
- Agent 只看得到仓库里的可见测试；评分时额外放入隐藏验收测试（FAIL_TO_PASS）；
- 判定“解决”：隐藏测试全部通过，且原有可见测试没有被改坏（PASS_TO_PASS 不回归）；
- 10 个项目中有 4 个带一条与缺陷无关、修复前就失败的历史用例，用来检验基线差分验收的价值。

流程：先在本机验证 30 个任务都有效，再按配置（开 / 关调查子 Agent）经有界槽位调度器并发运行：
Agent 循环 -> 待审批 -> 维护者批准 -> 沙箱基线差分验收 -> 隐藏测试评分。

用法：
    .venv\\Scripts\\python.exe -m benchmarks.run_phase4_bugfix_eval --configs no_subagents,optional_subagents,investigate_first --slots 4
输出：benchmarks/results/phase4_bugfix_eval.json
"""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shutil
from statistics import mean, median
import subprocess
import sys
import tempfile
from time import perf_counter
from typing import Any

from bit_agent.cloud.agent_loop import AgentLoopConfig
from bit_agent.cloud.baseline_diff import extract_pytest_nodes
from bit_agent.cloud.db import BudgetCircuitOpenError, CloudStore
from bit_agent.cloud.orchestrator import CloudAgentOrchestrator
from bit_agent.cloud.paths import PROJECT_ROOT, load_cloud_env
from bit_agent.cloud.sandbox_pool import SandboxPoolManager
from bit_agent.cloud.scheduler import TaskScheduler
from bit_agent.cloud.worktree import GitWorktreeManager, force_rmtree
from benchmarks.bugfix_eval.projects_a import PROJECTS_A
from benchmarks.bugfix_eval.projects_b import PROJECTS_B

load_cloud_env()

RESULTS_PATH = PROJECT_ROOT / "benchmarks" / "results" / "phase4_bugfix_eval.json"
PYTEST_V = ["pytest", "-v", "-p", "no:cacheprovider"]
CONFIGS = {
    "no_subagents": {"subagent_mode": "off"},
    "optional_subagents": {"subagent_mode": "optional"},
    "investigate_first": {"subagent_mode": "investigate_first"},
}


@dataclass
class BugTask:
    task_id: str
    project: str
    issue: str
    buggy_files: dict[str, str]
    correct_files: dict[str, str]
    hidden_path: str
    hidden_content: str
    has_legacy_failure: bool
    fail_to_pass: list[str] | None = None
    pass_to_pass: list[str] | None = None
    legacy_failing: list[str] | None = None


def build_tasks() -> list[BugTask]:
    tasks: list[BugTask] = []
    for project, (files, bugs) in {**PROJECTS_A, **PROJECTS_B}.items():
        for bug in bugs:
            buggy = dict(files)
            for path, old, new in bug["mutations"]:
                hits = buggy[path].count(old)
                if hits != 1:
                    raise ValueError(f"{bug['id']}: 注入点在 {path} 中出现 {hits} 次，应恰好 1 次")
                buggy[path] = buggy[path].replace(old, new)
            tasks.append(
                BugTask(
                    task_id=bug["id"],
                    project=project,
                    issue=bug["issue"],
                    buggy_files=buggy,
                    correct_files=dict(files),
                    hidden_path=f"tests/test_hidden_{bug['id'].replace('-', '_')}.py",
                    hidden_content=bug["hidden_tests"],
                    has_legacy_failure=any("/test_legacy_" in p for p in files),
                )
            )
    return tasks


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(text, encoding="utf-8")


def _host_pytest(files: dict[str, str]) -> tuple[set[str], set[str]]:
    with tempfile.TemporaryDirectory(prefix="bfe_") as tmp:
        root = Path(tmp)
        _write_tree(root, files)
        proc = subprocess.run(
            [sys.executable, "-m", *PYTEST_V],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"},
        )
    return extract_pytest_nodes(proc.stdout, proc.stderr)


def validate_task(t: BugTask) -> dict[str, Any]:
    """正确代码通过隐藏测试；缺陷代码让隐藏测试失败、可见测试不受影响。"""
    hidden = {t.hidden_path: t.hidden_content}
    ok_pass, ok_fail = _host_pytest({**t.correct_files, **hidden})
    bug_pass, bug_fail = _host_pytest({**t.buggy_files, **hidden})
    hidden_prefix = t.hidden_path + "::"
    legacy = sorted(n for n in ok_fail if "test_legacy_" in n)
    problems = []
    if any(not n.startswith("tests/test_legacy_") for n in ok_fail):
        problems.append(f"正确代码有非历史用例失败：{sorted(ok_fail)}")
    if not any(n.startswith(hidden_prefix) for n in ok_pass):
        problems.append("隐藏测试在正确代码上没有通过")
    f2p = sorted(n for n in bug_fail if n.startswith(hidden_prefix))
    if not f2p:
        problems.append("隐藏测试在缺陷代码上没有失败")
    visible_broken = sorted(n for n in bug_fail if not n.startswith(hidden_prefix) and n not in legacy)
    if visible_broken:
        problems.append(f"缺陷导致可见测试失败（应只由隐藏测试发现）：{visible_broken}")
    if t.has_legacy_failure and not legacy:
        problems.append("历史失败用例没有失败")
    t.fail_to_pass = f2p
    t.legacy_failing = legacy
    t.pass_to_pass = sorted(n for n in bug_pass if not n.startswith(hidden_prefix))
    return {"task_id": t.task_id, "valid": not problems, "problems": problems, "fail_to_pass": f2p}


async def score_hidden(pool: SandboxPoolManager, t: BugTask, patched_files: dict[str, str]) -> dict[str, Any]:
    """把补丁叠加到缺陷仓库并放入隐藏测试，在沙箱里跑全部测试评分。"""
    files = {**t.buggy_files, **patched_files, t.hidden_path: t.hidden_content}
    with tempfile.TemporaryDirectory(prefix="bfe_score_") as tmp:
        _write_tree(Path(tmp), files)
        run = await pool.execute_in_warm_pool(Path(tmp), PYTEST_V, timeout_s=90.0)
    passed, failed = extract_pytest_nodes(run.stdout, run.stderr)
    f2p_ok = all(n in passed for n in (t.fail_to_pass or []))
    p2p_broken = sorted(n for n in (t.pass_to_pass or []) if n not in passed)
    return {
        "fail_to_pass_passed": f2p_ok,
        "pass_to_pass_broken": p2p_broken,
        "resolved": f2p_ok and not p2p_broken,
        "sandbox_exit_code": run.exit_code,
        "timed_out": run.timed_out,
    }


def _setup_project(store: CloudStore, wt: GitWorktreeManager, project_id: str, files: dict[str, str]) -> None:
    force_rmtree(wt.base_repo_path(project_id))
    force_rmtree(wt.worktrees_dir / project_id)
    repo_path, _ = wt.init_or_register_project_repo(project_id, seed_files=files)
    store.upsert_project(
        project_id=project_id,
        name=project_id,
        repo_path=str(repo_path),
        daily_token_budget=5_000_000,
        max_steps_per_task=40,
    )
    store.set_project_member(project_id, "eval_dev", "developer")
    store.set_project_member(project_id, "eval_maintainer", "maintainer")


async def run_one(
    *,
    config_name: str,
    t: BugTask,
    store: CloudStore,
    wt: GitWorktreeManager,
    orch: CloudAgentOrchestrator,
    sched: TaskScheduler,
    pool: SandboxPoolManager,
) -> dict[str, Any]:
    project_id = f"ev_{config_name[:4]}_{t.task_id}".replace("-", "_")[:60]
    await asyncio.to_thread(_setup_project, store, wt, project_id, t.buggy_files)
    task = orch.submit_task(
        project_id=project_id,
        creator_id="eval_dev",
        title=t.task_id,
        goal=t.issue,
        max_steps=40,
        token_budget=200_000,
    )
    rec: dict[str, Any] = {
        "task_id": t.task_id,
        "project": t.project,
        "has_legacy_failure": t.has_legacy_failure,
        "config": config_name,
    }
    t0 = perf_counter()
    try:
        res = await sched.run_agent_phase(
            task["task_id"], agent_config=AgentLoopConfig(**CONFIGS[config_name])
        )
    except BudgetCircuitOpenError as exc:
        rec.update(status="BUDGET_TRIPPED", error=str(exc), resolved=False, agent_phase_ms=(perf_counter() - t0) * 1000)
        return rec
    except Exception as exc:  # 记录失败原因，评测继续
        rec.update(status="ERROR", error=f"{type(exc).__name__}: {exc}", resolved=False, agent_phase_ms=(perf_counter() - t0) * 1000)
        return rec
    rec["agent_phase_ms"] = round((perf_counter() - t0) * 1000, 1)
    rec["agent_metrics"] = res.get("agent_metrics") or {}
    approval = res.get("approval")
    if not approval:
        rec.update(status=res["task"]["status"], error=res["task"].get("error_message", ""), resolved=False)
        return rec

    patched_files = dict(approval["patched_files"])
    rec["changed_files"] = sorted(patched_files)
    rec["diff_lines"] = sum(d["added_lines"] + d["removed_lines"] for d in approval["file_diffs"])

    t1 = perf_counter()
    ver = await sched.run_verify_phase(
        approval["approval_id"],
        reviewer_id="eval_maintainer",
        expected_version=approval["version"],
        decision="APPROVED",
        verification_command=PYTEST_V,
    )
    rec["verify_phase_ms"] = round((perf_counter() - t1) * 1000, 1)
    diff = ver.get("baseline_diff") or {}
    patched_run = (ver.get("sandbox_metrics") or {}).get("patched_warm_run") or {}
    rec["verdict"] = diff.get("verdict")
    rec["new_regressions"] = diff.get("new_regressions", [])
    rec["pre_existing_failures"] = diff.get("pre_existing_failures", [])
    rec["gate_baseline_diff_accept"] = diff.get("verdict") in {"PASSED", "PASSED_WITH_PRE_EXISTING"}
    rec["gate_all_green_accept"] = int(patched_run.get("exit_code", 1)) == 0
    rec["status"] = ver["task"]["status"]

    score = await score_hidden(pool, t, patched_files)
    rec.update(score)
    return rec


def _gate_confusion(records: list[dict[str, Any]], key: str) -> dict[str, int]:
    out = {"accept_resolved": 0, "accept_unresolved": 0, "reject_resolved": 0, "reject_unresolved": 0}
    for r in records:
        if key not in r:
            continue
        acc = "accept" if r[key] else "reject"
        res = "resolved" if r.get("resolved") else "unresolved"
        out[f"{acc}_{res}"] += 1
    return out


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(records)
    ms = [r.get("agent_metrics") or {} for r in records]
    ran = [m for m in ms if m]
    tok = [m.get("total_tokens", 0) for m in ran]
    inp = sum(m.get("input_tokens", 0) for m in ran)
    cached = sum(m.get("cached_tokens", 0) for m in ran)
    agent_ms = [r["agent_phase_ms"] for r in records if "agent_phase_ms" in r]
    resolved = sum(1 for r in records if r.get("resolved"))
    legacy = [r for r in records if r["has_legacy_failure"]]
    return {
        "tasks": n,
        "resolved": resolved,
        "resolve_rate": round(resolved / n, 4) if n else 0.0,
        "submitted": sum(1 for m in ran if m.get("submitted")),
        "resolved_in_legacy_projects": f"{sum(1 for r in legacy if r.get('resolved'))}/{len(legacy)}",
        "status_counts": {s: sum(1 for r in records if r.get("status") == s) for s in sorted({str(r.get("status")) for r in records})},
        "tokens_total": sum(tok),
        "tokens_mean": round(mean(tok), 1) if tok else 0,
        "tokens_median": round(median(tok), 1) if tok else 0,
        "prompt_cache_hit_ratio": round(cached / inp, 4) if inp else 0.0,
        "agent_phase_ms_mean": round(mean(agent_ms), 1) if agent_ms else 0,
        "agent_phase_ms_median": round(median(agent_ms), 1) if agent_ms else 0,
        "main_llm_calls_mean": round(mean(m.get("main_llm_calls", 0) for m in ran), 2) if ran else 0,
        "tool_calls_mean": round(mean(m.get("tool_calls", 0) for m in ran), 2) if ran else 0,
        "test_runs_mean": round(mean(m.get("test_runs", 0) for m in ran), 2) if ran else 0,
        "tasks_using_subagents": sum(1 for m in ran if m.get("subagent_runs", 0) > 0),
        "subagent_runs_total": sum(m.get("subagent_runs", 0) for m in ran),
        "denied_tool_calls_total": sum(m.get("denied_tool_calls", 0) for m in ran),
        "gate_baseline_diff": _gate_confusion(records, "gate_baseline_diff_accept"),
        "gate_all_green": _gate_confusion(records, "gate_all_green_accept"),
    }


async def main_async(args: argparse.Namespace) -> dict[str, Any]:
    tasks = build_tasks()
    if args.only:
        wanted = set(args.only.split(","))
        tasks = [t for t in tasks if t.task_id in wanted]
    if args.limit:
        tasks = tasks[: args.limit]

    t_val = perf_counter()
    with ThreadPoolExecutor(max_workers=8) as ex:
        validation = list(ex.map(validate_task, tasks))
    bad = [v for v in validation if not v["valid"]]
    print(f"[validate] {len(tasks) - len(bad)}/{len(tasks)} 个任务有效（{perf_counter() - t_val:.1f}s）", flush=True)
    if bad:
        print(json.dumps(bad, ensure_ascii=False, indent=1), flush=True)
        raise SystemExit("评测任务无效，先修正任务定义")
    if args.validate_only:
        return {"validation": validation}

    store = CloudStore()
    store.upsert_user("eval_dev", "eval_dev", "Eval Developer")
    store.upsert_user("eval_maintainer", "eval_maintainer", "Eval Maintainer")
    wt = GitWorktreeManager(workspace_root=PROJECT_ROOT / "workspaces_runtime" / "phase4_eval")
    pool = SandboxPoolManager(pool_size=args.slots + 1, pool_namespace="p4eval")
    await pool.start()
    orch = CloudAgentOrchestrator(
        store=store, worktree_manager=wt, sandbox_pool=pool, artifacts_dir="artifacts/phase4_eval"
    )
    out: dict[str, Any] = {
        "benchmark": "phase4_bugfix_eval_30_tasks",
        "measured_at": datetime.now(UTC).isoformat(),
        "llm_model": os.getenv("MODEL", "deepseek-flash"),
        "database_engine": "postgresql" if store.is_postgres else "sqlite",
        "task_count": len(tasks),
        "projects": sorted({t.project for t in tasks}),
        "tasks_with_pre_existing_failure": sum(1 for t in tasks if t.has_legacy_failure),
        "scheduler_slots": args.slots,
        "method": (
            "每个任务：小型 Python 项目 + 注入缺陷 + 问题描述；Agent 只能看到可见测试；"
            "评分放入隐藏 FAIL_TO_PASS 测试，resolved = 隐藏测试全过且原有可见测试不回归。"
        ),
        "configs": {},
    }
    try:
        for cfg_name in args.configs.split(","):
            sched = TaskScheduler(orch, slots=args.slots)
            t_cfg = perf_counter()
            print(f"[run] {cfg_name}: {len(tasks)} 个任务，{args.slots} 个槽位", flush=True)

            async def _wrapped(t: BugTask) -> dict[str, Any]:
                r = await run_one(config_name=cfg_name, t=t, store=store, wt=wt, orch=orch, sched=sched, pool=pool)
                tok = (r.get("agent_metrics") or {}).get("total_tokens", 0)
                print(f"  {cfg_name:15s} {t.task_id:42s} {str(r.get('status')):17s} resolved={r.get('resolved')} tokens={tok}", flush=True)
                return r

            records = await asyncio.gather(*(_wrapped(t) for t in tasks))
            out["configs"][cfg_name] = {
                "summary": summarize(records),
                "scheduler": sched.stats(),
                "wall_seconds": round(perf_counter() - t_cfg, 1),
                "records": records,
            }
            print(json.dumps(out["configs"][cfg_name]["summary"], ensure_ascii=False), flush=True)
    finally:
        await pool.close()
        store.close()
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--configs", default="no_subagents,optional_subagents,investigate_first")
    p.add_argument("--slots", type=int, default=4)
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--only", default="")
    p.add_argument("--validate-only", action="store_true")
    p.add_argument("--output", default=str(RESULTS_PATH))
    args = p.parse_args()
    result = asyncio.run(main_async(args))
    if args.validate_only:
        return
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[done] 结果写入 {args.output}")


if __name__ == "__main__":
    main()
