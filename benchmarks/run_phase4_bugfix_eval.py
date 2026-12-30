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
from benchmarks.bugfix_eval.projects_hard import PROJECTS_HARD

load_cloud_env()

RESULTS_PATH = PROJECT_ROOT / "benchmarks" / "results" / "phase4_bugfix_eval.json"
HARD_RESULTS_PATH = PROJECT_ROOT / "benchmarks" / "results" / "phase6_hard_eval.json"
REAL_RESULTS_PATH = PROJECT_ROOT / "benchmarks" / "results" / "phase7_real_repo_eval.json"
REAL_TASKS_PATH = PROJECT_ROOT / "benchmarks" / "bugfix_eval" / "real_tasks.json"
SUITES = {"classic": {**PROJECTS_A, **PROJECTS_B}, "hard": PROJECTS_HARD, "real": {}}
PYTEST_V = ["pytest", "-v", "-p", "no:cacheprovider"]
# 真实仓库：忽略仓库自带的 addopts（覆盖率等插件沙箱里没有），与挑题时一致
PYTEST_V_REAL = ["python", "-m", "pytest", "-v", "-p", "no:cacheprovider", "-o", "addopts="]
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
    # 真实仓库题：隐藏测试可能是多个文件（覆盖同路径的可见测试），F2P/P2P 在挑题时已在沙箱里算好
    hidden_files: dict[str, str] | None = None
    precomputed: bool = False

    @property
    def hidden(self) -> dict[str, str]:
        return self.hidden_files if self.hidden_files is not None else {self.hidden_path: self.hidden_content}

    @property
    def pytest_cmd(self) -> list[str]:
        return PYTEST_V_REAL if self.precomputed else PYTEST_V


def build_real_tasks() -> list[BugTask]:
    """从 real_tasks.json 还原题目：父版本整棵树是有 bug 的代码，修复提交里的测试文件是隐藏测试。"""
    from benchmarks.bugfix_eval import real_curation
    from benchmarks.bugfix_eval.mine_real import ensure_clone, tree_files

    tasks: list[BugTask] = []
    for d in real_curation.apply(json.loads(REAL_TASKS_PATH.read_text(encoding="utf-8"))):
        repo = ensure_clone(d["project"], d["repo_url"])
        buggy = tree_files(repo, d["base_commit"])
        fixed = tree_files(repo, d["fix_commit"])
        hidden = {p: fixed[p] for p in d["hidden_tests"]}
        correct = {**buggy, **{p: fixed[p] for p in d["changed_source"] if p in fixed}}
        tasks.append(
            BugTask(
                task_id=d["id"],
                project=d["project"],
                issue=d["issue"],
                buggy_files=buggy,
                correct_files=correct,
                hidden_path=d["hidden_tests"][0],
                hidden_content="",
                has_legacy_failure=bool(d.get("pre_existing_failures")),
                fail_to_pass=list(d["fail_to_pass"]),
                pass_to_pass=list(d["pass_to_pass"]),
                legacy_failing=list(d.get("pre_existing_failures") or []),
                hidden_files=hidden,
                precomputed=True,
            )
        )
    return tasks


def build_tasks(suite: str = "classic") -> list[BugTask]:
    if suite == "real":
        return build_real_tasks()
    tasks: list[BugTask] = []
    for project, (files, bugs) in SUITES[suite].items():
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
        fp.write_text(text, encoding="utf-8", newline="")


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
    if t.precomputed:  # 真实仓库题在挑题时已经在沙箱里验证过
        return {"task_id": t.task_id, "valid": bool(t.fail_to_pass), "problems": [], "fail_to_pass": t.fail_to_pass}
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
    files = {**t.buggy_files, **patched_files, **t.hidden}
    timeout = 240.0 if t.precomputed else 90.0
    with tempfile.TemporaryDirectory(prefix="bfe_score_") as tmp:
        _write_tree(Path(tmp), files)
        run = await pool.execute_in_warm_pool(Path(tmp), t.pytest_cmd, timeout_s=timeout)
    passed, failed = extract_pytest_nodes(run.stdout, run.stderr)
    p2p = list(t.pass_to_pass or [])
    env_excluded: list[str] = []
    if t.precomputed:
        # 只算在同一评分环境里、未改动代码上本来就能通过的用例（排除环境差异/偶发失败，参照 SWE-bench）
        with tempfile.TemporaryDirectory(prefix="bfe_base_") as tmp:
            _write_tree(Path(tmp), {**t.buggy_files, **t.hidden})
            base = await pool.execute_in_warm_pool(Path(tmp), t.pytest_cmd, timeout_s=timeout)
        base_passed, _ = extract_pytest_nodes(base.stdout, base.stderr)
        env_excluded = sorted(n for n in p2p if n not in base_passed)
        p2p = [n for n in p2p if n in base_passed]
    f2p_ok = all(n in passed for n in (t.fail_to_pass or []))
    p2p_broken = sorted(n for n in p2p if n not in passed)
    out = {
        "fail_to_pass_passed": f2p_ok,
        "pass_to_pass_broken": p2p_broken,
        "resolved": f2p_ok and not p2p_broken,
        "sandbox_exit_code": run.exit_code,
        "timed_out": run.timed_out,
    }
    if t.precomputed:
        out["pass_to_pass_env_excluded"] = env_excluded
        out["fail_to_pass_failed"] = sorted(n for n in (t.fail_to_pass or []) if n not in passed)
    return out


async def rescore(path: Path, suite: str) -> dict[str, Any]:
    """不重跑 Agent：从数据库取出当时提交的补丁，用当前评分逻辑重新评分。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    tasks = {t.task_id: t for t in build_tasks(suite)}
    store = CloudStore()
    pool = SandboxPoolManager(pool_size=3, pool_namespace="p4rescore")
    await pool.start()
    try:
        for cfg_name, cfg in data["configs"].items():
            for rec in cfg["records"]:
                if "changed_files" not in rec or rec["task_id"] not in tasks:
                    continue
                project_id = f"ev_{cfg_name[:4]}_{rec['task_id']}".replace("-", "_")[:60]
                runs = store.list_tasks(project_id)
                approvals = store.list_patch_approvals(task_id=runs[0]["task_id"]) if runs else []
                if not approvals:
                    print(f"  {rec['task_id']}: 找不到补丁，跳过", flush=True)
                    continue
                before = rec.get("resolved")
                rec.update(await score_hidden(pool, tasks[rec["task_id"]], dict(approvals[0]["patched_files"])))
                print(f"  {rec['task_id']:42s} resolved {before} -> {rec['resolved']}", flush=True)
            cfg["summary"] = summarize(cfg["records"])
            print(json.dumps(cfg["summary"], ensure_ascii=False), flush=True)
    finally:
        await pool.close()
        store.close()
    data["rescored_at"] = datetime.now(UTC).isoformat()
    return data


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
        token_budget=400_000 if t.precomputed else 200_000,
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
        verification_command=t.pytest_cmd,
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
    tasks = build_tasks(args.suite)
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
        "benchmark": {
            "classic": "phase4_bugfix_eval_30_tasks",
            "hard": f"phase6_hard_eval_{len(tasks)}_tasks",
            "real": f"phase7_real_repo_eval_{len(tasks)}_tasks",
        }[args.suite],
        "suite": args.suite,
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
            if args.suite != "real"
            else "每个任务：真实开源仓库某次修复提交的父版本 + 真实 issue 描述；评分用那次修复里作者写的测试"
            "（FAIL_TO_PASS），resolved = 这些测试全过且原有测试不回归。"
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
    p.add_argument("--suite", choices=sorted(SUITES), default="classic", help="classic = 经典 30 题；hard = 困难 15 题；real = 真实开源仓库历史修复")
    p.add_argument("--output", default="")
    p.add_argument("--rescore", default="", help="对已有结果文件重新评分（不重跑 Agent）")
    args = p.parse_args()
    if args.rescore:
        src = Path(args.rescore)
        result = asyncio.run(rescore(src, args.suite))
        Path(args.output or src).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[done] 重新评分写入 {args.output or src}")
        return
    result = asyncio.run(main_async(args))
    if args.validate_only:
        return
    default_out = {"hard": HARD_RESULTS_PATH, "real": REAL_RESULTS_PATH}.get(args.suite, RESULTS_PATH)
    out_path = Path(args.output or default_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[done] 结果写入 {out_path}")


if __name__ == "__main__":
    main()
