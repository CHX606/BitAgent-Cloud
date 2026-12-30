import type { AgentTask, MemberItem, TaskEvent } from './types';

export type StatusTone = 'neutral' | 'active' | 'attention' | 'ok' | 'danger';

export const STATUS: Record<string, { label: string; tone: StatusTone }> = {
  ASSIGNED: { label: '待开始', tone: 'attention' },
  QUEUED: { label: '排队中', tone: 'neutral' },
  PLANNING: { label: '写方案', tone: 'active' },
  PLAN_REVIEW: { label: '方案待审', tone: 'attention' },
  RUNNING: { label: '执行中', tone: 'active' },
  WAITING_INPUT: { label: '等人回答', tone: 'attention' },
  WAITING_APPROVAL: { label: '待审批', tone: 'attention' },
  RESUMING: { label: '应用补丁', tone: 'active' },
  VERIFYING: { label: '验收中', tone: 'active' },
  SUCCEEDED: { label: '已通过', tone: 'ok' },
  FAILED: { label: '失败', tone: 'danger' },
  CANCELLED: { label: '已关闭', tone: 'neutral' },
  MERGED: { label: '已合并', tone: 'ok' },
  REVERTED: { label: '已撤回', tone: 'neutral' },
  NEEDS_SYNC: { label: '要同步主干', tone: 'danger' },
};

/** 展示用的状态：验收通过后分“已通过”（等着合并）和“已合并” */
export function displayStatus(task: AgentTask): string {
  if (task.status === 'SUCCEEDED' && task.merge_result?.merged) return task.merge_result.reverted ? 'REVERTED' : 'MERGED';
  return needsSync(task) ? 'NEEDS_SYNC' : task.status;
}

/** 验收通过了，但和最新主干合不到一起：有冲突，或合起来会弄坏测试 */
export function needsSync(task: AgentTask): boolean {
  const mr = task.merge_result;
  return task.status === 'SUCCEEDED' && !mr?.merged && Boolean(mr?.has_conflicts || mr?.breaks_main);
}

/** 负责人；老数据没有这个字段时就是发起人 */
export function doerOf(task: Pick<AgentTask, 'creator_id' | 'assignee_id'>): string {
  return task.assignee_id || task.creator_id;
}

export const PRIORITIES = [
  { value: '0', label: 'P0 马上' },
  { value: '1', label: 'P1 优先' },
  { value: '2', label: 'P2 正常' },
  { value: '3', label: 'P3 不急' },
];

/** 本地日期 YYYY-MM-DD */
export function today(now = new Date()): string {
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
}

/** 改动已经在主干上，或任务已关闭：不用再催进度 */
export function isFinished(task: AgentTask): boolean {
  return task.status === 'CANCELLED' || displayStatus(task) === 'MERGED';
}

export function isOverdue(task: AgentTask, day = today()): boolean {
  return Boolean(task.due_on) && String(task.due_on) < day && !isFinished(task);
}

/** 还没合进主干、挡着这个任务的前置 */
export function blockers(task: AgentTask) {
  return (task.deps ?? []).filter((d) => !d.merged);
}

export const ACTIVE_STATUSES = new Set(['QUEUED', 'PLANNING', 'RUNNING', 'RESUMING', 'VERIFYING']);
export const CLOSED_STATUSES = new Set(['SUCCEEDED', 'CANCELLED']);

export const ROLE_LABEL: Record<string, string> = {
  owner: '所有者',
  maintainer: '维护者',
  developer: '开发者',
  viewer: '只读成员',
};

/** 每个角色能做什么，一句话说清楚 */
export const ROLE_DOES: Record<string, string> = {
  owner: '什么都能做，包括管理成员和项目设置',
  maintainer: '可以派活、建任务、审批和合并',
  developer: '可以建任务、让 AI 改代码，改完由别人审批',
  viewer: '只能看，不能改',
};

const ROLE_RANK: Record<string, number> = { viewer: 0, developer: 1, maintainer: 2, owner: 3 };

export function can(role: string | undefined, need: 'developer' | 'maintainer'): boolean {
  return (ROLE_RANK[role ?? ''] ?? -1) >= ROLE_RANK[need];
}

/** user_id 形如 carol_owner，没有单独显示名时取第一段并首字母大写。 */
export function personName(userId: string, members: MemberItem[] = []): string {
  const m = members.find((x) => x.user_id === userId);
  if (m && m.display_name && m.display_name !== m.user_id) {
    return m.display_name.replace(/\s*[（(].*[)）]\s*$/, '');
  }
  const head = userId.split('_')[0] || userId;
  return head.charAt(0).toUpperCase() + head.slice(1);
}

export function initials(name: string): string {
  return name.trim().charAt(0).toUpperCase() || '?';
}

export function timeAgo(iso: string, now = Date.now()): string {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return '';
  const s = Math.max(0, Math.round((now - t) / 1000));
  if (s < 45) return '刚刚';
  const m = Math.round(s / 60);
  if (m < 60) return `${m} 分钟前`;
  const h = Math.round(m / 60);
  if (h < 24) return `${h} 小时前`;
  const d = Math.round(h / 24);
  if (d < 30) return `${d} 天前`;
  return new Date(t).toLocaleDateString('zh-CN');
}

export function clockTime(iso: string): string {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return '';
  return new Date(t).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

export function shortSha(sha: string | null | undefined): string {
  return (sha ?? '').slice(0, 7);
}

export function formatTokens(n: number): string {
  if (n >= 1_000_000) return `${Number((n / 1_000_000).toFixed(2))}M`;
  if (n >= 10_000) return `${(n / 1000).toFixed(n >= 100_000 ? 0 : 1)}k`;
  return n.toLocaleString('zh-CN');
}

// ===== 事件流 -> 对话线程 =====

type Args = Record<string, unknown>;

const str = (v: unknown) => (typeof v === 'string' ? v : v == null ? '' : String(v));

export function describeTool(tool: string, args: Args): { verb: string; target: string } {
  switch (tool) {
    case 'list_files':
      return { verb: '查看目录', target: str(args.directory) || '.' };
    case 'read_file': {
      const range = args.start_line ? `:${str(args.start_line)}-${str(args.end_line) || '末尾'}` : '';
      return { verb: '读取', target: `${str(args.path)}${range}` };
    }
    case 'search_code':
      return { verb: '搜索', target: str(args.pattern) };
    case 'write_file':
      return { verb: '写入', target: str(args.path) };
    case 'replace_in_file':
      return { verb: '修改', target: str(args.path) };
    case 'run_command':
      return { verb: '执行命令', target: str(args.command).split('\n')[0].slice(0, 120) };
    case 'read_web_page':
      return { verb: '查网页', target: str(args.url) };
    case 'delete_file':
      return { verb: '删除', target: str(args.path) };
    case 'run_tests':
      return { verb: '运行测试', target: str(args.test_selector) || '全部用例' };
    case 'delegate_investigation': {
      const qs = Array.isArray(args.questions) ? args.questions : [];
      return { verb: '派出调查', target: qs.length ? `${qs.length} 个方向` : '' };
    }
    case 'submit_patch':
      return { verb: '提交补丁', target: '' };
    case 'ask_team':
      return { verb: '向团队提问', target: '' };
    case 'submit_plan':
      return { verb: '提交方案', target: '' };
    case 'mcp_project_issues':
      return { verb: '读取项目 Issue', target: '' };
    case 'mcp_engineering_docs':
      return { verb: '读取团队规范', target: '' };
    default:
      return { verb: tool, target: '' };
  }
}

export type ThreadItem =
  | { kind: 'goal'; key: string; author: string; text: string; at: string }
  | { kind: 'user'; key: string; author: string; text: string; at: string; mode: string }
  | { kind: 'agent'; key: string; author: string; text: string; at: string }
  | {
      kind: 'tool';
      key: string;
      actor: string;
      sub: boolean;
      tool: string;
      args: Args;
      at: string;
      result?: { status: string; preview: string; chars: number };
    }
  | { kind: 'system'; key: string; text: string; at: string; tone: StatusTone; detail?: string }
  | { kind: 'verify'; key: string; at: string; report: Record<string, unknown> };

const STATE_TEXT: Record<string, [string, StatusTone]> = {
  STATE_WAITING_APPROVAL: ['补丁已提交，等待维护者审批', 'attention'],
  STATE_PLAN_REVIEW: ['方案已提交，等待审批人看', 'attention'],
  STATE_FAILED: ['任务失败', 'danger'],
  STATE_CANCELLED: ['任务已关闭', 'neutral'],
};

export function buildThread(task: AgentTask, events: TaskEvent[], members: MemberItem[]): ThreadItem[] {
  const items: ThreadItem[] = [
    { kind: 'goal', key: 'goal', author: personName(task.creator_id, members), text: task.goal, at: task.created_at },
  ];
  let closedBySomeone = false;
  const toolByCall = new Map<string, Extract<ThreadItem, { kind: 'tool' }>>();

  for (const ev of events) {
    const p = (ev.payload ?? {}) as Args;
    const key = `e${ev.seq}`;
    const at = ev.created_at;
    switch (ev.event_type) {
      case 'TOOL_CALL': {
        const item: Extract<ThreadItem, { kind: 'tool' }> = {
          kind: 'tool',
          key,
          actor: ev.actor_id,
          sub: p.role === 'sub',
          tool: str(p.tool),
          args: (p.args as Args) ?? {},
          at,
        };
        if (p.call_id) toolByCall.set(str(p.call_id), item);
        items.push(item);
        break;
      }
      case 'TOOL_RESULT': {
        const target = toolByCall.get(str(p.call_id));
        if (target) {
          target.result = { status: str(p.status), preview: str(p.preview), chars: Number(p.chars ?? 0) };
        }
        break;
      }
      case 'AGENT_MESSAGE':
        items.push({ kind: 'agent', key, author: ev.actor_id, text: str(p.text), at });
        break;
      case 'USER_MESSAGE':
        items.push({
          kind: 'user',
          key,
          author: personName(ev.actor_id, members),
          text: str(p.content),
          at,
          mode: str(p.mode),
        });
        break;
      case 'AUTO_RESUMED':
        items.push({
          kind: 'system',
          key,
          at,
          tone: 'neutral',
          text: p.verifying ? '服务器重启过，自动重跑验收' : '服务器重启过，Agent 自动接着做',
          detail: p.verifying ? undefined : '之前改好的内容都在，不用重新开始',
        });
        break;
      case 'WORKTREE_CREATED':
      case 'AGENT_LOOP_FINISHED':
      case 'SUBAGENTS_INVESTIGATION_DONE':
      case 'TASK_QUEUED':
        break;
      case 'INCREMENTAL_VERIFICATION_REPORT':
        items.push({ kind: 'verify', key, at, report: p });
        break;
      case 'PATCH_APPROVED':
        items.push({
          kind: 'system',
          key,
          at,
          tone: 'ok',
          text: `${personName(str(p.reviewer_id) || ev.actor_id, members)} 批准了补丁`,
          detail: str(p.comment) || undefined,
        });
        break;
      case 'PATCH_REJECTED':
        closedBySomeone = true;
        items.push({
          kind: 'system',
          key,
          at,
          tone: 'danger',
          text: `${personName(str(p.reviewer_id) || ev.actor_id, members)} 关闭了任务`,
          detail: str(p.comment) || undefined,
        });
        break;
      case 'PATCH_SUPERSEDED':
        items.push({ kind: 'system', key, at, tone: 'neutral', text: '上一版补丁已作废' });
        break;
      case 'PATCH_ROLLED_BACK':
        items.push({
          kind: 'system',
          key,
          at,
          tone: 'neutral',
          text: `${personName(ev.actor_id, members)} 回滚了工作区改动`,
        });
        break;
      case 'BRANCH_MERGED':
        items.push({
          kind: 'system',
          key,
          at,
          tone: 'ok',
          text: `${personName(ev.actor_id, members)} 已合并到主干${p.merged_commit ? `（${shortSha(str(p.merged_commit))}）` : ''}`,
        });
        break;
      case 'STATE_WAITING_INPUT':
        items.push({ kind: 'agent', key, author: 'MainAgent', text: str(p.question), at });
        items.push({ kind: 'system', key: `${key}-w`, at, tone: 'attention', text: '任务暂停，等负责人或发起人回答' });
        break;
      case 'SYNC_FAILED':
        items.push({ kind: 'system', key, at, tone: 'danger', text: '同步主干没有成功', detail: str(p.error) || undefined });
        break;
      case 'MERGE_BREAKS_MAIN':
        items.push({
          kind: 'verify',
          key,
          at,
          report: { title: `没有合并：${str(p.message)}`, verdict: 'FAILED_NEW_REGRESSION', new_regressions: p.failed_tests, failure_output: p.failure_output },
        });
        break;
      case 'BRANCH_REVERTED':
        items.push({
          kind: 'system',
          key,
          at,
          tone: 'danger',
          text: `${personName(ev.actor_id, members)} 把改动从主干撤回了`,
          detail: str(p.reason) || undefined,
        });
        break;
      case 'PLAN_APPROVED':
      case 'PLAN_CHANGES':
        items.push({
          kind: 'system',
          key,
          at,
          tone: ev.event_type === 'PLAN_APPROVED' ? 'ok' : 'attention',
          text: `${personName(ev.actor_id, members)} ${ev.event_type === 'PLAN_APPROVED' ? '同意了方案' : '要求修改方案'}`,
          detail: str(p.comment) || undefined,
        });
        break;
      case 'BUG_OPENED':
      case 'BUG_REOPENED':
      case 'BUG_CLOSED':
        items.push({
          kind: 'system',
          key,
          at,
          tone: ev.event_type === 'BUG_CLOSED' ? 'ok' : 'attention',
          text: `${personName(ev.actor_id, members)} ${
            ev.event_type === 'BUG_OPENED'
              ? '提了缺陷'
              : ev.event_type === 'BUG_CLOSED'
                ? p.fixed === false
                  ? '关闭了缺陷（不修）'
                  : '验证通过，关闭缺陷'
                : p.reason === 'reverted'
                  ? '撤回了修复，缺陷重新打开'
                  : '验证没通过，重新打开缺陷'
          }：${str(p.title)}`,
          detail: str(p.note) || undefined,
        });
        break;
      case 'MERGE_CONFLICT_DETECTED':
        items.push({
          kind: 'system',
          key,
          at,
          tone: 'danger',
          text: '合并时发现冲突',
          detail: Array.isArray(p.conflicting_files) ? (p.conflicting_files as string[]).join('、') : undefined,
        });
        break;
      case 'TASK_ASSIGNED':
        if (!p.previous_assignee && str(p.assignee_id) === ev.actor_id) break; // 自己负责、在等前置任务
        items.push({
          kind: 'system',
          key,
          at,
          tone: 'neutral',
          text: `${personName(ev.actor_id, members)} 把任务${p.previous_assignee ? '改派给' : '派给'}了 ${personName(str(p.assignee_id), members)}`,
        });
        break;
      case 'STATE_QUEUED':
        if (p.started_by) {
          items.push({ kind: 'system', key, at, tone: 'neutral', text: `${personName(str(p.started_by), members)} 开始了任务` });
        }
        break;
      case 'STATE_RESUMING':
        if (p.reverify_by) {
          items.push({
            kind: 'system',
            key,
            at,
            tone: 'neutral',
            text: `${personName(str(p.reverify_by), members)} 重跑了验收`,
          });
        }
        break;
      default: {
        const st = STATE_TEXT[ev.event_type];
        // “某某 关闭了任务”后面紧跟着的状态变化说的是同一件事，不再重复一行
        if (st && !(ev.event_type === 'STATE_CANCELLED' && closedBySomeone)) {
          const detail = str(p.error) || str(p.circuit_breaker) || undefined;
          const text = p.withdrawn_by
            ? `${personName(str(p.withdrawn_by), members)} 撤回了任务`
            : p.closed_by
              ? `${personName(str(p.closed_by), members)} 关闭了任务`
              : st[0];
          items.push({ kind: 'system', key, at, tone: st[1], text, detail: detail ?? (p.withdrawn_by || p.closed_by ? str(p.comment) || undefined : undefined) });
        }
      }
    }
  }
  return items;
}

export function verdictLabel(v: string): { text: string; tone: StatusTone } {
  switch (v) {
    case 'PASSED':
      return { text: '全部通过', tone: 'ok' };
    case 'PASSED_WITH_PRE_EXISTING':
      return { text: '通过（有历史遗留失败）', tone: 'ok' };
    case 'FAILED_NEW_REGRESSION':
      return { text: '引入新失败', tone: 'danger' };
    case 'EXECUTION_ERROR':
      return { text: '验收未能运行', tone: 'danger' };
    default:
      return { text: v || '未知', tone: 'neutral' };
  }
}

type ToolItem = Extract<ThreadItem, { kind: 'tool' }>;

/** 一段连续的工具调用压成一句话：查看 5 个文件 · 修改 1 个文件 · 运行测试 2 次 */
export function summarizeSteps(tools: ToolItem[]): { text: string; blocked: number } {
  const read = new Set<string>();
  const changed = new Set<string>();
  let searches = 0;
  let tests = 0;
  let investigators = 0;
  let submitted = false;
  let planned = false;
  let blocked = 0;
  for (const t of tools) {
    const path = typeof t.args.path === 'string' ? t.args.path : '';
    if (t.result && t.result.status !== 'ok') blocked += 1;
    switch (t.tool) {
      case 'read_file':
        read.add(path || t.key);
        break;
      case 'list_files':
      case 'search_code':
        searches += 1;
        break;
      case 'write_file':
      case 'replace_in_file':
      case 'delete_file':
        if (!t.result || t.result.status === 'ok') changed.add(path || t.key);
        break;
      case 'run_tests':
        tests += 1;
        break;
      case 'delegate_investigation':
        investigators += Array.isArray(t.args.questions) ? Math.min(3, t.args.questions.length) : 1;
        break;
      case 'submit_patch':
        submitted = true;
        break;
      case 'submit_plan':
        planned = true;
        break;
    }
  }
  const parts = [
    read.size ? `查看 ${read.size} 个文件` : '',
    searches ? `检索 ${searches} 次` : '',
    investigators ? `派出 ${investigators} 个调查员` : '',
    changed.size ? `修改 ${changed.size} 个文件` : '',
    tests ? `运行测试 ${tests} 次` : '',
    planned ? '提交方案' : '',
    submitted ? '提交补丁' : '',
  ].filter(Boolean);
  return { text: parts.join(' · ') || `执行 ${tools.length} 步`, blocked };
}
