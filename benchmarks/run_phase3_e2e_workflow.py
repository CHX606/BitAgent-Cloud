"""Phase 3 端到端全链路真实基准评测（真实大模型 + PostgreSQL 16 + Redis 7.4 + Git Worktree + Docker 热池）。

完整跑通并持久化到默认项目 `proj_commerce_core`（供 Web 协同控制台直接展示真实运行产物）：
1. 只读子 Agent（最多 3 并发）探查订单计价仓库；
2. 在线调用 `deepseek-flash` 生成修复补丁，自动进入 `WAITING_APPROVAL` 挂起并释放执行槽位；
3. Maintainer `bob_maintainer` 跨会话游标回放并点击 CAS 批准；
4. `SandboxPoolManager` 热池双跑对比 `base_commit` 与补丁分支：精准识别 `test_legacy_report.py` 为历史存量老 Bug、`test_pricing.py` 为本轮成功修复项且零新增回归（`PASSED_WITH_PRE_EXISTING`）；
5. 三方检查合入 `main` 主干，并额外创建第二个并发待审任务供前端工作台实时交互审批。

输出文件：`benchmarks/results/phase3_e2e_agent_workflow.json`
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
import os
from time import perf_counter
from typing import Any

from bit_agent.cloud.db import CloudStore
from bit_agent.cloud.mcp_gateway import RiskGateDeniedError
from bit_agent.cloud.orchestrator import CloudAgentOrchestrator
from bit_agent.cloud.paths import PROJECT_ROOT, load_cloud_env
from bit_agent.cloud.sandbox_pool import SandboxPoolManager
from bit_agent.cloud.worktree import GitWorktreeManager

load_cloud_env()

SEED_COMMERCE_FILES = {
    "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n",
    "README.md": "# Commerce Settlement Core\n\n核心订单计价与库存预占模块。\n",
    "src/pricing.py": '''"""订单应付金额与优惠券抵扣核心计算。"""


def calculate_order_payable(
    subtotal: float,
    coupon_discount: float,
    shipping_fee: float = 12.0,
) -> float:
    """计算订单最终应付金额：商品小计抵扣优惠券后再叠加运费。

    已知缺陷：当优惠券面额大于 subtotal 时，商品折后金额变成了负数，直接吃掉了运费甚至出现负应付额！
    契约规则：优惠券只能抵扣商品小计（折后商品金额最低为 0.0），运费不可被商品券抵扣。
    """
    if subtotal < 0 or coupon_discount < 0 or shipping_fee < 0:
        raise ValueError("金额参数不能为负数")
    discounted_goods = subtotal - coupon_discount
    return round(discounted_goods + shipping_fee, 2)
''',
    "src/inventory.py": '''"""库存安全扣减模块。"""


def reserve_stock(available: int, requested: int) -> int:
    if requested <= 0:
        raise ValueError("扣减数量必须为正整数")
    # 待优化：超卖校验
    return available - requested
''',
    "tests/test_pricing.py": '''from pricing import calculate_order_payable


def test_normal_coupon_and_shipping():
    assert calculate_order_payable(100.0, 20.0, shipping_fee=10.0) == 90.0


def test_coupon_exceeding_subtotal_clamps_goods_at_zero():
    # 50 元商品使用 80 元无门槛券，商品部分最低抵扣到 0 元，仍需支付 12 元运费
    assert calculate_order_payable(50.0, 80.0, shipping_fee=12.0) == 12.0
''',
    "tests/test_legacy_report.py": '''"""历史遗留旧版对账单格式单测（已知存量技术债 ISS-88，不在本轮计价修复范围内）。"""


def test_legacy_v0_banner_format():
    legacy_header = "REPORT_V0_DEPRECATED"
    assert legacy_header == "REPORT_V1_MIGRATED"
''',
}


async def run_phase3_e2e_benchmark() -> dict[str, Any]:
    store = CloudStore()
    project_id = "proj_commerce_core"

    # 清理同名演示项目旧数据与旧 worktree，保证可重复幂等实测
    with store.session() as db:
        db.execute("DELETE FROM security_audit_logs WHERE project_id = ?", (project_id,))
        db.execute(
            "DELETE FROM trace_spans WHERE task_id IN (SELECT task_id FROM agent_tasks WHERE project_id = ?)",
            (project_id,),
        )
        db.execute("DELETE FROM team_memory_versions WHERE memory_id IN (SELECT memory_id FROM team_memories WHERE project_id = ?)", (project_id,))
        db.execute("DELETE FROM team_memories WHERE project_id = ?", (project_id,))
        db.execute("DELETE FROM patch_approvals WHERE project_id = ?", (project_id,))
        db.execute(
            "DELETE FROM task_events WHERE task_id IN (SELECT task_id FROM agent_tasks WHERE project_id = ?)",
            (project_id,),
        )
        db.execute("DELETE FROM agent_tasks WHERE project_id = ?", (project_id,))
        db.execute("DELETE FROM project_members WHERE project_id = ?", (project_id,))
        db.execute("DELETE FROM projects WHERE project_id = ?", (project_id,))

    wt_mgr = GitWorktreeManager()
    base_repo = wt_mgr.base_repo_path(project_id)
    if base_repo.exists():
        import shutil

        shutil.rmtree(base_repo, ignore_errors=True)
    wt_proj_dir = wt_mgr.worktrees_dir / project_id
    if wt_proj_dir.exists():
        import shutil

        shutil.rmtree(wt_proj_dir, ignore_errors=True)

    repo_path, initial_head = wt_mgr.init_or_register_project_repo(
        project_id, seed_files=SEED_COMMERCE_FILES
    )

    members = [
        ("carol_owner", "carol_owner", "Carol (项目 Owner)", "owner"),
        ("bob_maintainer", "bob_maintainer", "Bob (主干 Maintainer)", "maintainer"),
        ("alice_dev", "alice_dev", "Alice (研发工程师)", "developer"),
        ("dave_viewer", "dave_viewer", "Dave (只读观察员)", "viewer"),
    ]
    for uid, uname, dname, _ in members:
        store.upsert_user(uid, uname, dname)
    store.upsert_project(
        project_id=project_id,
        name="Commerce Settlement Core (多人协同主仓)",
        repo_path=str(repo_path),
        daily_token_budget=300_000,
        max_steps_per_task=20,
    )
    for uid, _, _, role in members:
        store.set_project_member(project_id, uid, role)

    # 预置一条已审批生效的项目共享踩坑记忆，供固定前缀 Prompt Caching 注入
    seed_mem = store.create_memory(
        {
            "project_id": project_id,
            "author_id": "bob_maintainer",
            "tier": "project_shared",
            "module_tag": "pricing",
            "title": "计价模块禁止修改 legacy_report 存量对账测试",
            "content": "tests/test_legacy_report.py 属于 ISS-88 待下线模块，修复计价缺陷时只改 src/pricing.py 并依托基线差分验收放行存量失败。",
        }
    )
    store.review_memory_cas(
        seed_mem["memory_id"],
        action="approve",
        reviewer_id="carol_owner",
        expected_version=1,
        module_tag="pricing",
    )

    pool = SandboxPoolManager(pool_size=3, pool_namespace="p3e2e")
    await pool.start()

    overall_t0 = perf_counter()
    try:
        orch = CloudAgentOrchestrator(
            store=store,
            worktree_manager=wt_mgr,
            sandbox_pool=pool,
        )

        # 触发一次真实 Level 3 安全拦截留痕，便于安全审计台展示真实拦截记录
        try:
            orch.risk_gate.evaluate_and_audit(
                project_id=project_id,
                task_id="preflight_probe",
                actor_id="alice_dev",
                tool_name="read_host_env",
                arguments={"target": "DATABASE_URL"},
            )
        except RiskGateDeniedError:
            pass

        # 1. Alice 发起任务 1（在线调用真实大模型 deepseek-flash）
        t_submit = orch.submit_task(
            project_id=project_id,
            creator_id="alice_dev",
            title="修复满减优惠券超额抵扣侵蚀运费及产生负应付额缺陷",
            goal=(
                "请修复 `src/pricing.py` 中的 `calculate_order_payable`：当 `coupon_discount > subtotal` 时，"
                "折后商品金额最低截断为 `0.0`，再去叠加 `shipping_fee`，使 `tests/test_pricing.py` 全部通过；"
                "严格遵循团队规范，不要修改 `tests/test_legacy_report.py`。"
            ),
            task_id="task_fix_coupon",
        )

        p1_t0 = perf_counter()
        phase1_res = await orch.execute_until_approval(t_submit["task_id"], use_live_llm=True)
        phase1_ms = round((perf_counter() - p1_t0) * 1000.0, 2)

        approval = phase1_res["approval"]
        suspended_task = phase1_res["task"]

        # 2. Bob (Maintainer) 跨会话游标拉取事件流并执行 CAS 审批 -> 触发 Docker 热池增量基线差分验收
        events_before_resume = store.list_task_events(t_submit["task_id"], after_seq=0)

        p2_t0 = perf_counter()
        resume_res = await orch.decide_approval_and_resume(
            approval["approval_id"],
            reviewer_id="bob_maintainer",
            expected_version=1,
            decision="APPROVED",
            comment="Diff 清晰仅修复商品折后下限截断，批准在热池沙箱执行增量基线验收。",
        )
        phase2_verify_ms = round((perf_counter() - p2_t0) * 1000.0, 2)

        # 3. 验收通过后由 Maintainer 合入 main 主分支
        merge_res = orch.merge_verified_task(
            t_submit["task_id"],
            merger_id="bob_maintainer",
        )

        # 4. 并发创建第二个独立分支任务（库存防超卖修复，停留在 WAITING_APPROVAL 供前端演示多人同仓并发与在线交互审批）
        t_concurrent = orch.submit_task(
            project_id=project_id,
            creator_id="alice_dev",
            title="库存预占接口补充超卖下限校验",
            goal="在 `src/inventory.py` 的 `reserve_stock` 中，当 `requested > available` 时抛出 `ValueError('库存不足')`。",
            task_id="task_guard_stock",
        )
        await orch.execute_until_approval(t_concurrent["task_id"], use_live_llm=True)

        spans = store.list_spans(t_submit["task_id"])
        final_task = store.get_task(t_submit["task_id"])
        assert final_task is not None
    finally:
        await pool.close()

    total_wall_ms = round((perf_counter() - overall_t0) * 1000.0, 2)
    bdiff = resume_res["baseline_diff"]

    summary = {
        "benchmark": "phase3_live_llm_e2e_collaborative_agent_workflow",
        "measured_at": datetime.now(UTC).isoformat(),
        "llm_model": os.getenv("MODEL", "deepseek-flash"),
        "database_engine": "postgresql" if store.is_postgres else "sqlite",
        "project_id": project_id,
        "initial_base_commit": initial_head,
        "primary_task": {
            "task_id": final_task["task_id"],
            "branch_name": final_task["branch_name"],
            "final_status": final_task["status"],
            "steps_used": final_task["steps_used"],
            "tokens_used": final_task["tokens_used"],
            "prompt_prefix_hash": final_task["prompt_prefix_hash"][:16],
            "cache_hit_turns": final_task["cache_hit_turns"],
            "phase1_investigate_and_synthesize_ms": phase1_ms,
            "phase2_warm_sandbox_baseline_verify_ms": phase2_verify_ms,
            "events_replayed_before_approval": len(events_before_resume),
            "span_count": len(spans),
            "span_breakdown": [
                {
                    "span_kind": s["span_kind"],
                    "name": s["name"],
                    "duration_ms": s["duration_ms"],
                    "tokens_used": s["tokens_used"],
                }
                for s in spans
            ],
        },
        "incremental_baseline_diagnosis": {
            "verdict": bdiff["verdict"],
            "fixed_failures": bdiff["fixed_failures"],
            "pre_existing_failures": bdiff["pre_existing_failures"],
            "new_regressions": bdiff["new_regressions"],
            "baseline_warm_lease_ms": resume_res["sandbox_metrics"]["baseline_warm_run"]["lease_acquire_ms"],
            "patched_warm_lease_ms": resume_res["sandbox_metrics"]["patched_warm_run"]["lease_acquire_ms"],
        },
        "merge_outcome": merge_res["merge_report"],
        "concurrent_pending_task_id": t_concurrent["task_id"],
        "total_wall_ms": total_wall_ms,
    }

    out_path = PROJECT_ROOT / "benchmarks" / "results" / "phase3_e2e_agent_workflow.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[Phase 3 E2E] Status={final_task['status']} | Verdict={bdiff['verdict']} | "
        f"Fixed={len(bdiff['fixed_failures'])} | PreExisting={len(bdiff['pre_existing_failures'])} | "
        f"NewReg={len(bdiff['new_regressions'])} | Merged={merge_res['merge_report']['merged']} | "
        f"Tokens={final_task['tokens_used']} | Spans={len(spans)}"
    )
    return summary


if __name__ == "__main__":
    asyncio.run(run_phase3_e2e_benchmark())
