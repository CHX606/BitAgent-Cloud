export type ColorSchemeMode = 'light dark' | 'light' | 'dark';

export interface ProjectInfo {
  project_id: string;
  name: string;
  repo_path: string;
  /** 导入时的原仓库（路径或 Git 地址）；空表示不是导入的 */
  source_repo?: string;
  /** 测试命令；空表示按仓库里的文件自动判断 */
  test_command?: string;
  /** 安装依赖的命令；空表示自动判断 */
  setup_command?: string;
  sandbox_network?: number | boolean;
  /** 不许发给 AI 的文件，一行一个 */
  private_paths?: string;
  /** 封版原因：不为空时只有所有者能合并 */
  merge_freeze?: string;
  default_branch: string;
  daily_token_budget: number;
  tokens_used_today: number;
  max_steps_per_task: number;
  /** 单个任务（含每轮返工）的 Token 上限 */
  task_token_budget?: number;
  /** 是否允许 Agent 修改已有测试 */
  allow_test_edits?: boolean | number;
  archived_at?: string | null;
}

export interface MemberItem {
  project_id: string;
  user_id: string;
  username: string;
  display_name: string;
  role: 'owner' | 'maintainer' | 'developer' | 'viewer';
  /** 1 表示账号已被平台管理员停用 */
  disabled?: number;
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
  /** 没有文本冲突，但和最新主干合起来会弄坏测试 */
  breaks_main?: { failed_tests: string[]; output: string; at: string };
  /** 合并后又撤回：merged 仍是 true，这里记下撤回信息 */
  reverted?: { commit: string; by: string; reason: string; at: string };
}

export interface TaskDep {
  task_id: string;
  title: string;
  status: string;
  /** 改动现在在主干上（合并过且没被撤回） */
  merged: boolean;
}

export interface AgentTask {
  task_id: string;
  project_id: string;
  creator_id: string;
  /** 负责人（干活的人）；和发起人不同就是派给别人的任务 */
  assignee_id?: string;
  /** 点“开始”启动 Agent 的人，改派后也不能审自己跑出来的补丁 */
  started_by?: string;
  /** 和当前登录的人有关：我发起、我负责、该我审或我审过；所有者全部算 */
  mine?: boolean;
  requirement_id?: string;
  /** 0 最急 … 3 最不急，默认 2 */
  priority?: number;
  /** YYYY-MM-DD，空表示没定 */
  due_on?: string;
  plan_first?: number;
  kind?: string;
  /** 前置任务：全部合进主干后才能开始 */
  deps?: TaskDep[];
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
  is_deleted?: boolean;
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
  review?: ApprovalReview;
}

export interface ApprovalRequirement {
  rule_id: string;
  pattern: string;
  files: string[];
  approver_ids: string[];
  required: number;
  approved_by: string[];
  satisfied: boolean;
  unreachable: boolean;
  /** 除了发起人没人能审这条规则：发起人自己批准一票就够 */
  self_approval?: boolean;
}

export interface ApprovalFacts {
  files: number;
  new_files: string[];
  added_lines: number;
  removed_lines: number;
  new_tests: string[];
  modified_tests: string[];
  deleted_files?: string[];
  /** 动了依赖清单 */
  dependency_files?: string[];
  conflict_markers: string[];
  /** 新增行里的疑似密钥：block 是服务商格式明确的密钥，warn 是可疑的硬编码 */
  secrets?: Array<{ path: string; line: number; kind: string; level: 'block' | 'warn'; preview: string }>;
  overlaps: Array<{ task_id: string; title: string; status: string; files: string[] }>;
  /** 提交前平台跑全部测试的结果；没有表示没跑过（老数据） */
  test_check?: { status: 'passed' | 'failed' | 'unavailable'; failed_tests?: string[]; output?: string; message?: string } | null;
}

export interface ApprovalReview {
  /** 平台自己从补丁里核对出来的事实（不是 Agent 说的） */
  facts?: ApprovalFacts;
  requirements: ApprovalRequirement[];
  votes: Array<{ reviewer_id: string; decision: string; comment: string; created_at?: string }>;
  satisfied: boolean;
  approved_count: number;
  viewer?: { can_review: boolean; reason: string; vote: string | null };
}

export interface ApprovalRule {
  rule_id: string;
  project_id: string;
  pattern: string;
  approver_ids: string[];
  required_approvals: number;
  created_by: string;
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
  /** agent：AI 从任务里总结的；incident：撤回合并时留的底稿 */
  origin?: 'human' | 'agent' | 'incident';
  /** 几个任务碰到过 */
  seen?: number;
  seen_in?: Array<{ task_id: string; title: string }>;
  from_feedback?: boolean;
  /** 已发布的里，真的会交给 Agent 的 */
  applied?: boolean;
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
  /** 代码会发到哪个模型 */
  model?: ModelInfo;
  /** 我提的缺陷修好了、等我验证的修复任务 */
  to_verify?: string[];
  project: ProjectInfo | null;
  members: MemberItem[];
  tasks: AgentTask[];
  /** 项目任务总数（概览里已结束的任务只带最近一部分） */
  tasks_total?: number;
  approvals: PatchApproval[];
  approval_rules?: ApprovalRule[];
  memories: TeamMemory[];
  /** 等我验收的需求 */
  to_accept?: string[];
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

export type TaskMessageMode = 'steer' | 'revise' | 'note' | 'sync' | 'brief';

export interface NotificationItem {
  notification_id: string;
  user_id: string;
  project_id: string;
  kind: 'review_requested' | 'vote' | 'rejected' | 'verified' | 'verify_failed' | 'membership' | 'merged' | string;
  task_id: string;
  approval_id: string;
  /** 不是任务的提醒（比如需求）对应哪一条 */
  ref_id?: string;
  actor_id: string;
  title: string;
  body: string;
  created_at: string;
  read_at: string | null;
}

export interface ProjectAuditItem {
  audit_id: string;
  project_id: string;
  actor_id: string;
  action: 'member_add' | 'member_role' | 'member_remove' | 'rule_add' | 'rule_remove' | string;
  target: string;
  detail: Record<string, unknown>;
  created_at: string;
}

export interface NotifySettings {
  mail_available: boolean;
  allowed_domains: string[];
  email: string;
  pending_email: string;
  email_enabled: boolean;
  kinds: string[];
  all_kinds: Array<{ kind: string; label: string }>;
}

export interface MailItem {
  outbox_id: string;
  subject: string;
  status: 'sent' | 'pending' | 'failed' | string;
  attempts: number;
  created_at: string;
  sent_at: string | null;
}

export interface AdminUser {
  user_id: string;
  username: string;
  display_name: string;
  is_admin: boolean;
  disabled: boolean;
  disabled_at: string | null;
  auth_source: 'sso' | 'password';
  project_count: number;
  last_login_at: string | null;
  created_at: string;
}

export interface SecurityEvent {
  event_id: string;
  created_at: string;
  kind: string;
  outcome: 'ok' | 'failed' | 'denied' | string;
  user_id: string;
  username: string;
  ip: string;
  user_agent: string;
  project_id: string;
  target: string;
  detail: Record<string, unknown>;
}

export interface WebhookItem {
  webhook_id: string;
  kind: string;
  kind_label: string;
  name: string;
  url_masked: string;
  has_secret: boolean;
  events: string[];
  enabled: boolean;
  last_ok: boolean | null;
  last_error: string;
  last_sent_at: string | null;
  created_at: string;
}

export interface WebhookList {
  items: WebhookItem[];
  kinds: Array<{ kind: string; label: string }>;
  events: Array<{ event: string; label: string }>;
  default_events: string[];
}

export interface AdminProject {
  project_id: string;
  name: string;
  created_at: string;
  archived: boolean;
  archived_at: string | null;
  joined: boolean;
  daily_token_budget: number;
  tokens_used_today: number;
  max_steps_per_task: number;
  member_count: number;
  task_count: number;
  last_activity_at: string | null;
  owners: Array<{ user_id: string; name: string }>;
}

export interface UsageReport {
  days: number;
  totals: {
    billable: number;
    input: number;
    cached: number;
    output: number;
    calls: number;
    cache_hit_rate: number;
    tasks: number;
    merged_tasks: number;
    tokens_per_merged_task: number | null;
  };
  by_day: Array<{ day: string; tokens: number }>;
  by_member: Array<{ user_id: string; tokens: number; tasks: number; merged: number }>;
  top_tasks: Array<{ task_id: string; title: string; creator_id: string; status: string; tokens: number; calls: number; merged: boolean }>;
}

/** 平台备份的状态（管理员） */
export interface BackupStatus {
  enabled: boolean;
  dir: string;
  keep: number;
  /** 每天几点 */
  hour: number;
  /** 备份和数据在同一块盘上 */
  same_disk: boolean;
  running: boolean;
  /** 超过两天没有新备份 */
  overdue: boolean;
  /** 最近一次失败的原因 */
  error: string;
  items: Array<{ name: string; size: number; created_at: string }>;
}

export interface ModelInfo {
  model: string;
  host: string;
  /** 地址在公司内网 */
  internal: boolean;
  configured: boolean;
}

/** 一个任务发给模型过什么 */
export interface Disclosure {
  models: Array<{ model: string; host: string; since: string }>;
  files: Array<{ path: string; times: number; how: string }>;
  outputs: number;
  output_chars: number;
  outbound: Array<{ command: string; at: string }>;
  private_paths: string[];
}
