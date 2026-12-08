"""BitAgent Cloud 多人异步任务编排引擎（CloudAgentOrchestrator）。

串联五大企业级核心闭环：
1. 四级 RBAC 鉴权 + `git worktree` 秒级同仓并发分支隔离；
2. OpenAI Agents SDK 主 Agent 工具调用循环（见 agent_loop.py）：读码 / 搜索 / 暂存修改 / 沙箱跑测试多轮修正，
   可派出最多 3 个真实调用模型的只读调查子 Agent（`asyncio.Semaphore(3)`）；每次模型调用前预检、调用后原子记账预算；
3. 复用 ContextManager（75%->60% 水位线压缩、SHA-256 大工具输出外置）+ 固定前缀系统指令以命中模型前缀缓存；
4. 产出多文件 Unified Diff 后持久化上下文快照并进入 `WAITING_APPROVAL` 立即释放执行槽位，支持跨成员 CAS 接力审批；
5. 恢复后调用 `SandboxPoolManager` 热池容器执行 `base_commit` 与补丁分支双跑对比，输出增量基线差分验收报告，通过后提交分支并支持三方合并预检。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import tempfile
from time import perf_counter
from typing import Any

from bit_agent.cloud.agent_loop import AgentLoopConfig, AgentRunState, run_main_agent
from bit_agent.cloud.baseline_diff import diagnose_incremental_baseline
from bit_agent.cloud.db import (
    BudgetCircuitOpenError,
    CloudStore,
)
from bit_agent.cloud.mcp_gateway import (
    PublicStatelessMCPGateway,
    RiskGateController,
    TaskStatefulMCPSession,
)
from bit_agent.cloud.paths import load_cloud_env, resolve_cloud_path
from bit_agent.cloud.rbac import (
    ProjectRole,
    issue_scoped_identity_token,
    require_permission,
)
from bit_agent.cloud.sandbox_pool import SandboxPoolManager
from bit_agent.cloud.worktree import GitWorktreeManager
from bit_agent.context.artifacts import FileContextArtifactStore
from bit_agent.context.manager import ContextManager
from bit_agent.context.models import ContextManagementPolicy
from bit_agent.memory.models import WorkingMemory

load_cloud_env()

def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class CloudAgentOrchestrator:
    """云端多人协同研发任务编排器。"""

    def __init__(
        self,
        *,
        store: CloudStore,
        worktree_manager: GitWorktreeManager,
        sandbox_pool: SandboxPoolManager,
        redis_url: str | None = None,
        artifacts_dir: str | Path | None = None,
    ) -> None:
        self.store = store
        self.worktrees = worktree_manager
        self.sandbox_pool = sandbox_pool
        self.redis_url = (redis_url or os.getenv("BITAGENT_REDIS_URL") or "").strip()
        self.risk_gate = RiskGateController(store)
        self.public_mcp = PublicStatelessMCPGateway(store, self.risk_gate)
        self.artifacts_root = resolve_cloud_path(artifacts_dir or "artifacts/context_externalized")

    def _check_user_permission(self, project_id: str, user_id: str, action: str) -> ProjectRole:
        role = self.store.get_member_role(project_id, user_id)
        require_permission(role, action, user_id=user_id, project_id=project_id)
        return role  # type: ignore[return-value]

    async def _push_redis_resume_signal(self, payload: dict[str, Any]) -> None:
        if not self.redis_url:
            return
        try:
            import redis.asyncio as aioredis

            r = aioredis.from_url(self.redis_url, decode_responses=True)
            try:
                await r.lpush("bitagent:cloud:resume_events", json.dumps(payload, ensure_ascii=False))
                await r.ltrim("bitagent:cloud:resume_events", 0, 199)
            finally:
                await r.aclose()
        except Exception:
            pass

    def submit_task(
        self,
        *,
        project_id: str,
        creator_id: str,
        title: str,
        goal: str,
        task_id: str | None = None,
        max_steps: int | None = None,
        token_budget: int = 60_000,
    ) -> dict[str, Any]:
        """校验开发者权限，秒级派生 `git worktree` 独立分支工作区并入队任务。"""
        self._check_user_permission(project_id, creator_id, "task:create")
        proj = self.store.get_project(project_id)
        if not proj:
            raise ValueError(f"项目不存在：{project_id}")

        import secrets

        tid = task_id or f"task_{secrets.token_hex(4)}"
        lease = self.worktrees.create_task_worktree(
            project_id,
            tid,
            base_ref=proj["default_branch"],
        )
        wm = WorkingMemory(
            thread_id=tid,
            objective=goal,
            constraints=["严禁篡改测试配置或访问宿主机敏感目录", "修改须经 Maintainer Diff 审批"],
            current_plan=["并发只读调查代码与测试", "生成最小修复补丁并挂起等待审批", "热池沙箱基线差分验收并合并"],
        )
        task = self.store.create_task(
            {
                "task_id": tid,
                "project_id": project_id,
                "creator_id": creator_id,
                "title": title,
                "goal": goal,
                "branch_name": lease.branch_name,
                "base_commit": lease.base_commit,
                "worktree_path": lease.worktree_path,
                "max_steps": max_steps or proj["max_steps_per_task"],
                "token_budget": token_budget,
                "working_memory": wm.model_dump(mode="json"),
            }
        )
        self.store.append_task_event(
            tid,
            event_type="WORKTREE_CREATED",
            actor_id=creator_id,
            payload={
                "branch_name": lease.branch_name,
                "base_commit": lease.base_commit,
                "worktree_path": lease.worktree_path,
                "worktree_create_ms": lease.created_ms,
            },
        )
        return task

    async def execute_until_approval(
        self,
        task_id: str,
        *,
        use_live_llm: bool = True,
        offline_patch_override: dict[str, str] | None = None,
        agent_config: AgentLoopConfig | None = None,
    ) -> dict[str, Any]:
        """运行第一阶段：Agent 工具循环调查与修改 -> 生成补丁提案 -> 挂起为 WAITING_APPROVAL 并释放执行槽位。

        - 默认走真实 Agent 循环（OpenAI Agents SDK，模型由 .env 或 agent_config.model_factory 提供）；
        - `use_live_llm=False` 且提供 `offline_patch_override` 时走离线确定性补丁（单测与演示用）。
        """
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        project_id = task["project_id"]
        creator_id = task["creator_id"]
        trace_id = task["trace_id"]
        role = self._check_user_permission(project_id, creator_id, "task:create")

        cfg = agent_config or AgentLoopConfig()
        use_agent = cfg.model_factory is not None or (
            use_live_llm and bool(os.getenv("API_KEY")) and bool(os.getenv("BASE_URL"))
        )
        if not use_agent and offline_patch_override is None:
            raise ValueError("未配置模型（API_KEY / BASE_URL）且未提供离线补丁，无法执行任务")

        orch_start_iso = _now_iso()
        orch_t0 = perf_counter()
        orch_span_id = f"sp_orch_{task_id}"

        self.store.transition_task(task_id, "RUNNING", actor_id="orchestrator")

        try:
            # 1. 签发短期项目作用域令牌调用无状态公共 MCP（Issue 与已审批团队规范）
            mcp_t0 = perf_counter()
            mcp_start_iso = _now_iso()
            scoped_token = issue_scoped_identity_token(
                user_id=creator_id, project_id=project_id, role=role, ttl_seconds=300
            )
            issues_res = self.public_mcp.call_tool(
                identity_token=scoped_token,
                target_project_id=project_id,
                tool_name="mcp_project_issues",
                arguments={},
                task_id=task_id,
            )
            docs_res = self.public_mcp.call_tool(
                identity_token=scoped_token,
                target_project_id=project_id,
                tool_name="mcp_engineering_docs",
                arguments={"topic": "bugfix"},
                task_id=task_id,
            )
            self.store.record_span(
                {
                    "trace_id": trace_id,
                    "task_id": task_id,
                    "parent_span_id": orch_span_id,
                    "span_kind": "MCP_PUBLIC",
                    "name": "PublicStatelessMCP(issues+guidelines)",
                    "started_at": mcp_start_iso,
                    "ended_at": _now_iso(),
                    "duration_ms": (perf_counter() - mcp_t0) * 1000.0,
                    "attributes": {"scoped_project": project_id, "issues_count": len(issues_res["issues"])},
                }
            )
            self.store.meter_step_and_tokens(task_id, step_increment=1, tokens_delta=0)

            # 2. 绑定本任务 worktree 的有状态 MCP 会话：写操作只进暂存区，审批前不落盘
            stateful_mcp = TaskStatefulMCPSession(
                task_id=task_id,
                project_id=project_id,
                actor_id=creator_id,
                worktree_path=task["worktree_path"],
                risk_gate=self.risk_gate,
            )
            wm = WorkingMemory.model_validate(
                task["working_memory"]
                if task.get("working_memory") and "thread_id" in task["working_memory"]
                else {"thread_id": task_id, "objective": task["goal"]}
            )
            repo_files = sorted(
                e["path"]
                for e in stateful_mcp.invoke_read_tool(
                    "list_files", {"directory": ".", "recursive": True}
                )["output"]["entries"]
            )

            artifact_store = FileContextArtifactStore(self.artifacts_root / task_id)
            ctx_mgr = ContextManager(
                policy=ContextManagementPolicy(
                    context_window_tokens=64_000,
                    reserved_output_tokens=8_000,
                    target_ratio=0.60,
                    soft_limit_ratio=0.75,
                    hard_limit_ratio=0.90,
                    tool_output_artifact_tokens=3_500,
                    inline_tool_output_tokens=1_200,
                ),
                artifact_store=artifact_store,
            )

            agent_metrics: dict[str, Any] = {}
            if use_agent:
                fresh = self.store.get_task(task_id) or task
                remaining_steps = int(fresh["max_steps"]) - int(fresh["steps_used"])
                if remaining_steps <= 0:
                    raise BudgetCircuitOpenError("单任务步数熔断：没有剩余步数可供 Agent 运行")
                state = AgentRunState(
                    task_id=task_id,
                    project_id=project_id,
                    trace_id=trace_id,
                    parent_span_id=orch_span_id,
                    store=self.store,
                    mcp=stateful_mcp,
                    sandbox_pool=self.sandbox_pool,
                    config=cfg,
                    working_memory=wm,
                    ctx_mgr=ctx_mgr,
                )
                loop_res = await run_main_agent(
                    state,
                    goal=task["goal"],
                    issues=issues_res.get("issues", []),
                    shared_guidelines=docs_res.get("shared_guidelines", []),
                    repo_files=repo_files,
                    max_turns=remaining_steps,
                )
                agent_metrics = loop_res.metrics()
                self.store.append_task_event(
                    task_id,
                    event_type="AGENT_LOOP_FINISHED",
                    actor_id="MainAgent",
                    payload=agent_metrics,
                )
                if not loop_res.submitted or not loop_res.staged_files:
                    reason = (
                        "Agent 达到步数上限仍未提交补丁"
                        if loop_res.stop_reason == "max_turns"
                        else "Agent 结束时没有提交任何代码修改"
                    )
                    failed = self.store.transition_task(
                        task_id,
                        "FAILED",
                        actor_id="orchestrator",
                        updates={"error_message": reason, "working_memory": wm.model_dump(mode="json")},
                        event_payload={"error": reason, "agent_metrics": agent_metrics},
                    )
                    return {"task": failed, "approval": None, "agent_metrics": agent_metrics}
                updated_files = loop_res.staged_files
                summary = loop_res.summary or task["title"]
                memory_candidate = {
                    "module_tag": "core",
                    "title": loop_res.lesson_title,
                    "content": loop_res.lesson_content,
                }
                prefix_hash = loop_res.prefix_hash
                tokens_used = loop_res.input_tokens + loop_res.output_tokens
            else:
                updated_files = {str(k): str(v) for k, v in (offline_patch_override or {}).items()}
                if not updated_files:
                    raise ValueError("Agent 未产出任何有效代码修改补丁")
                summary = "离线确定性补丁合成：已根据任务目标更新目标文件"
                memory_candidate = {
                    "module_tag": "core",
                    "title": f"任务 {task['title']} 修复经验",
                    "content": "修改核心计算逻辑后需结合基线差分验证确认未引入新增回归。",
                }
                prefix_hash = ""
                tokens_used = 420
                self.store.meter_step_and_tokens(task_id, step_increment=1, tokens_delta=tokens_used)

            file_diffs, original_files, clean_patched = stateful_mcp.stage_patch_proposal_preview(
                updated_files
            )
            wm.changed_files = list(dict.fromkeys(clean_patched.keys()))
            wm.has_unverified_changes = True

            approval = self.store.create_patch_approval(
                {
                    "task_id": task_id,
                    "project_id": project_id,
                    "proposer_id": creator_id,
                    "summary": str(summary),
                    "file_diffs": file_diffs,
                    "original_files": original_files,
                    "patched_files": clean_patched,
                }
            )

            context_snapshot = {
                "prompt_prefix_sha256": prefix_hash,
                "context_compactions": agent_metrics.get("compactions", 0),
                "artifacts": [a.model_dump() for a in ctx_mgr.artifacts],
                "extracted_memory_candidate": memory_candidate,
                "agent_metrics": agent_metrics,
                "suspended_at": _now_iso(),
                "worker_slot_released": True,
            }

            updated_task = self.store.transition_task(
                task_id,
                "WAITING_APPROVAL",
                actor_id="orchestrator",
                updates={
                    "working_memory": wm.model_dump(mode="json"),
                    "context_snapshot": context_snapshot,
                },
                event_payload={
                    "approval_id": approval["approval_id"],
                    "changed_files": list(clean_patched.keys()),
                    "worker_slot_released": True,
                },
            )

            self.store.record_span(
                {
                    "span_id": orch_span_id,
                    "trace_id": trace_id,
                    "task_id": task_id,
                    "parent_span_id": None,
                    "span_kind": "ORCHESTRATOR",
                    "name": "Phase1_AgentLoopAndSuspendForApproval",
                    "started_at": orch_start_iso,
                    "ended_at": _now_iso(),
                    "duration_ms": (perf_counter() - orch_t0) * 1000.0,
                    "tokens_used": tokens_used,
                    "attributes": {"suspended_approval_id": approval["approval_id"], **agent_metrics},
                }
            )
            return {"task": updated_task, "approval": approval, "agent_metrics": agent_metrics}

        except BudgetCircuitOpenError as exc:
            self.store.transition_task(
                task_id,
                "FAILED",
                actor_id="circuit_breaker",
                updates={"error_message": str(exc)},
                event_payload={"circuit_breaker": str(exc)},
            )
            raise
        except Exception as exc:
            self.store.transition_task(
                task_id,
                "FAILED",
                actor_id="orchestrator",
                updates={"error_message": str(exc)},
                event_payload={"error": str(exc)},
            )
            raise

    async def decide_approval_and_resume(
        self,
        approval_id: str,
        *,
        reviewer_id: str,
        expected_version: int,
        decision: str,  # "APPROVED" | "REJECTED"
        comment: str = "",
        verification_command: list[str] | None = None,
    ) -> dict[str, Any]:
        """跨成员 CAS 乐观锁接力审批：批准后自动拉起恢复流程，在 Docker 热池执行增量基线差分验收。"""
        approval = self.store.get_patch_approval(approval_id)
        if not approval:
            raise ValueError(f"审批单不存在：{approval_id}")

        project_id = approval["project_id"]
        task_id = approval["task_id"]
        action_perm = "patch:approve" if decision == "APPROVED" else "patch:reject"
        self._check_user_permission(project_id, reviewer_id, action_perm)

        # 原子乐观锁 CAS 更新，并发二次点击直接抛出 OptimisticLockConflictError
        decided_approval = self.store.decide_patch_approval_cas(
            approval_id,
            decision=decision,
            reviewer_id=reviewer_id,
            expected_version=expected_version,
            comment=comment,
        )

        if decision == "REJECTED":
            cancelled_task = self.store.transition_task(
                task_id,
                "CANCELLED",
                actor_id=reviewer_id,
                updates={"error_message": f"补丁被 {reviewer_id} 驳回：{comment}"},
                event_payload={"approval_id": approval_id, "comment": comment},
            )
            return {"task": cancelled_task, "approval": decided_approval, "baseline_diff": None}

        # APPROVED：投递 Redis 恢复信号 -> 进入 RESUMING -> 写入任务独立 Worktree -> 进入 VERIFYING
        await self._push_redis_resume_signal(
            {"task_id": task_id, "approval_id": approval_id, "reviewer_id": reviewer_id}
        )
        task = self.store.transition_task(
            task_id,
            "RESUMING",
            actor_id=reviewer_id,
            event_payload={"resumed_by": reviewer_id, "approval_id": approval_id},
        )

        wt_root = Path(task["worktree_path"])
        for rel_path, new_text in decided_approval["patched_files"].items():
            target_fp = (wt_root / rel_path).resolve()
            if not target_fp.is_relative_to(wt_root.resolve()):
                raise PermissionError(f"补丁路径越界：{rel_path}")
            target_fp.parent.mkdir(parents=True, exist_ok=True)
            target_fp.write_text(new_text, encoding="utf-8")

        self.store.transition_task(
            task_id,
            "VERIFYING",
            actor_id="sandbox_verifier",
            event_payload={"sandbox_mode": "docker_warm_pool"},
        )

        verify_cmd = verification_command or ["pytest", "-v"]
        ver_start_iso = _now_iso()
        ver_t0 = perf_counter()

        with tempfile.TemporaryDirectory(prefix="ba_base_") as base_tmp:
            base_dir = self.worktrees.export_commit_snapshot(
                project_id,
                task["base_commit"],
                Path(base_tmp) / "baseline",
            )
            # 在 Docker 禁网热池并发领用两台隔离热容器分别验证 base_commit 与当前补丁分支！
            baseline_run, patched_run = await asyncio.gather(
                self.sandbox_pool.execute_in_warm_pool(base_dir, verify_cmd, timeout_s=30.0),
                self.sandbox_pool.execute_in_warm_pool(wt_root, verify_cmd, timeout_s=30.0),
            )

        diff_report = diagnose_incremental_baseline(
            command=verify_cmd,
            baseline_run=baseline_run.to_dict(),
            patched_run=patched_run.to_dict(),
        )

        self.store.record_span(
            {
                "trace_id": task["trace_id"],
                "task_id": task_id,
                "parent_span_id": f"sp_orch_{task_id}",
                "span_kind": "SANDBOX_VERIFICATION",
                "name": "WarmPoolIncrementalBaselineVerify",
                "status": "OK" if diff_report.verdict in {"PASSED", "PASSED_WITH_PRE_EXISTING"} else "ERROR",
                "started_at": ver_start_iso,
                "ended_at": _now_iso(),
                "duration_ms": (perf_counter() - ver_t0) * 1000.0,
                "attributes": {
                    "verdict": diff_report.verdict,
                    "warm_lease_ms": patched_run.lease_acquire_ms,
                    "fixed_failures": diff_report.fixed_failures,
                    "pre_existing_failures": diff_report.pre_existing_failures,
                    "new_regressions": diff_report.new_regressions,
                },
            }
        )

        self.store.append_task_event(
            task_id,
            event_type="INCREMENTAL_VERIFICATION_REPORT",
            actor_id="sandbox_verifier",
            payload=diff_report.to_dict(),
        )

        if diff_report.verdict in {"PASSED", "PASSED_WITH_PRE_EXISTING"}:
            commit_sha = self.worktrees.commit_all_in_worktree(
                wt_root,
                author_name=task["creator_id"],
                message=f"fix({task_id}): {decided_approval['summary'][:72]}",
            )
            # 自动提炼的团队经验仅进入 PENDING_REVIEW 草稿态，需 Maintainer 审批才共享
            mem_cand = (task.get("context_snapshot") or {}).get("extracted_memory_candidate") or {}
            if mem_cand.get("title") and mem_cand.get("content"):
                self.store.create_memory(
                    {
                        "project_id": project_id,
                        "author_id": task["creator_id"],
                        "tier": "project_shared",
                        "status": "PENDING_REVIEW",
                        "module_tag": str(mem_cand.get("module_tag") or "core"),
                        "title": str(mem_cand["title"]),
                        "content": str(mem_cand["content"]),
                    }
                )

            final_task = self.store.transition_task(
                task_id,
                "SUCCEEDED",
                actor_id="orchestrator",
                updates={"baseline_diff": diff_report.to_dict()},
                event_payload={"branch_commit": commit_sha, "verdict": diff_report.verdict},
            )
        else:
            # 检测到本轮引入新回归破损：自动回滚工作区改动并标记 FAILED
            self._restore_original_files(wt_root, decided_approval["original_files"])
            final_task = self.store.transition_task(
                task_id,
                "FAILED",
                actor_id="sandbox_verifier",
                updates={
                    "baseline_diff": diff_report.to_dict(),
                    "error_message": f"引入新回归失败项：{', '.join(diff_report.new_regressions)}",
                },
                event_payload={"new_regressions": diff_report.new_regressions},
            )

        return {
            "task": final_task,
            "approval": decided_approval,
            "baseline_diff": diff_report.to_dict(),
            "sandbox_metrics": {
                "baseline_warm_run": baseline_run.to_dict(),
                "patched_warm_run": patched_run.to_dict(),
            },
        }

    def _restore_original_files(
        self, wt_root: Path, original_files: dict[str, str | None]
    ) -> None:
        for rel_path, old_text in original_files.items():
            fp = (wt_root / rel_path).resolve()
            if not fp.is_relative_to(wt_root.resolve()):
                continue
            if old_text is None:
                if fp.exists():
                    fp.unlink()
            else:
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(old_text, encoding="utf-8")

    def rollback_task_patch(
        self,
        task_id: str,
        *,
        operator_id: str,
    ) -> dict[str, Any]:
        """一键回滚某任务本轮已写入工作区的补丁改动。"""
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError("任务不存在")
        self._check_user_permission(task["project_id"], operator_id, "patch:reject")
        approvals = self.store.list_patch_approvals(task_id=task_id)
        if approvals and task.get("worktree_path"):
            wt_root = Path(task["worktree_path"])
            if wt_root.exists():
                self._restore_original_files(wt_root, approvals[0]["original_files"])
        self.store.append_task_event(
            task_id,
            event_type="PATCH_ROLLED_BACK",
            actor_id=operator_id,
            payload={"operator_id": operator_id},
        )
        return self.store.get_task(task_id)  # type: ignore[return-value]

    def merge_verified_task(
        self,
        task_id: str,
        *,
        merger_id: str,
        target_branch: str | None = None,
    ) -> dict[str, Any]:
        """由 Maintainer / Owner 将验收通过的任务独立分支三方预检并合入目标分支。"""
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        project_id = task["project_id"]
        self._check_user_permission(project_id, merger_id, "branch:merge")

        if task["status"] != "SUCCEEDED":
            raise ValueError(f"仅 SUCCEEDED 状态任务允许合并，当前为 {task['status']}")

        proj = self.store.get_project(project_id)
        assert proj is not None
        branch_target = target_branch or proj["default_branch"]

        report = self.worktrees.merge_task_branch_to_target(
            project_id,
            task_id=task_id,
            target_branch=branch_target,
            merger_id=merger_id,
        )
        rep_dict = report.to_dict()
        with self.store.session() as db:
            db.execute(
                "UPDATE agent_tasks SET merge_result_json = ?, updated_at = ? WHERE task_id = ?",
                (json.dumps(rep_dict, ensure_ascii=False), _now_iso(), task_id),
            )

        self.store.append_task_event(
            task_id,
            event_type="BRANCH_MERGED" if report.merged else "MERGE_CONFLICT_DETECTED",
            actor_id=merger_id,
            payload=rep_dict,
        )
        return {"task": self.store.get_task(task_id), "merge_report": rep_dict}
