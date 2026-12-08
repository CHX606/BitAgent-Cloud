export type ColorSchemeMode = 'light dark' | 'light' | 'dark';

export interface ProjectInfo {
  project_id: string;
  name: string;
  repo_path: string;
  default_branch: string;
  daily_token_budget: number;
  tokens_used_today: number;
  max_steps_per_task: number;
}

export interface MemberItem {
  project_id: string;
  user_id: string;
  username: string;
  display_name: string;
  role: 'owner' | 'maintainer' | 'developer' | 'viewer';
}

export interface BaselineDiffInfo {
  verdict?: string;
  fixed_failures?: string[];
  pre_existing_failures?: string[];
  new_regressions?: string[];
  baseline_duration_ms?: number;
  patched_duration_ms?: number;
}

export interface MergeReportInfo {
  merged?: boolean;
  fast_forward?: boolean;
  has_conflicts?: boolean;
  conflicting_files?: string[];
  merged_commit?: string | null;
  message?: string;
}

export interface AgentTask {
  task_id: string;
  project_id: string;
  creator_id: string;
  title: string;
  goal: string;
  status: string;
  branch_name: string;
  base_commit: string;
  worktree_path: string;
  version: number;
  max_steps: number;
  steps_used: number;
  token_budget: number;
  tokens_used: number;
  trace_id: string;
  prompt_prefix_hash: string;
  cache_hit_turns: number;
  baseline_diff: BaselineDiffInfo;
  merge_result: MergeReportInfo;
  error_message: string;
  created_at: string;
  updated_at: string;
}

export interface TaskEvent {
  task_id: string;
  seq: number;
  event_type: string;
  actor_id: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface FileDiffItem {
  path: string;
  is_new: boolean;
  added_lines: number;
  removed_lines: number;
  unified_diff: string;
}

export interface PatchApproval {
  approval_id: string;
  task_id: string;
  project_id: string;
  proposer_id: string;
  summary: string;
  file_diffs: FileDiffItem[];
  status: string;
  reviewer_id: string | null;
  review_comment: string;
  version: number;
  created_at: string;
}

export interface TraceSpan {
  span_id: string;
  trace_id: string;
  task_id: string;
  parent_span_id: string | null;
  span_kind: string;
  name: string;
  status: string;
  duration_ms: number;
  tokens_used: number;
  attributes: Record<string, unknown>;
}

export interface TeamMemory {
  memory_id: string;
  project_id: string;
  author_id: string;
  tier: string;
  module_tag: string;
  title: string;
  content: string;
  status: string;
  version: number;
  reviewer_id: string | null;
  updated_at: string;
}

export interface SecurityAudit {
  audit_id: string;
  project_id: string;
  task_id: string;
  actor_id: string;
  tool_name: string;
  risk_level: string;
  decision: string;
  reason: string;
  target_resource: string;
  created_at: string;
}

export interface SandboxPoolStatus {
  image: string;
  target_pool_size: number;
  warm_idle_count: number;
  busy_count: number;
  replenishing_count: number;
  total_warm_leases: number;
  total_destroyed: number;
  orphans_reaped: number;
  limits: {
    network: string;
    cpus: string;
    memory: string;
    pids_limit: number;
    user: string;
    read_only_rootfs: boolean;
  };
}

export interface PlatformOverview {
  project: ProjectInfo | null;
  members: MemberItem[];
  tasks: AgentTask[];
  approvals: PatchApproval[];
  memories: TeamMemory[];
  security_audits: SecurityAudit[];
  sandbox_pool: SandboxPoolStatus;
  active_worktrees: Array<Record<string, string>>;
  benchmarks: {
    phase1_worktree_handoff: {
      worktree_vs_full_clone: {
        concurrent_tasks: number;
        incremental_disk_saved_ratio: number;
        worktree_mean_ms: number;
        full_clone_mean_ms: number;
        wall_time_speedup_factor: number;
      };
      cross_user_handoff_and_cas: {
        single_winner_enforced: boolean;
        cas_outcomes: string[];
      };
    } | null;
    phase2_sandbox_pool: {
      cold_docker_run: { total_mean_ms: number; total_p50_ms: number; container_boot_mean_ms: number };
      warm_pool_exec: { total_mean_ms: number; total_p50_ms: number; lease_acquire_mean_ms: number };
      comparison: { end_to_end_speedup_mean: number; container_acquire_speedup_factor: number };
    } | null;
    phase3_e2e_workflow: Record<string, unknown> | null;
  };
}
