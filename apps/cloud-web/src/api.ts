import type { GuideProgress } from './guideSteps';
import type {
  AdminProject,
  AdminUser,
  AgentTask,
  UsageReport,
  ApprovalRule,
  BackupStatus,
  Disclosure,
  MailItem,
  MemberItem,
  NotificationItem,
  NotifySettings,
  PatchApproval,
  PlatformOverview,
  ProjectAuditItem,
  ProjectInfo,
  SecurityEvent,
  TaskEvent,
  TaskMessageMode,
  TeamMemory,
  TraceSpan,
  WebhookList,
} from './types';

// ===== 登录：会话放在浏览器的 HttpOnly Cookie 里，页面脚本读不到 =====
// 修改类请求在 X-CSRF-Token 头里带上后端下发的校验值（ba_csrf Cookie），防止别的网站冒用登录。

export const UNAUTHORIZED_EVENT = 'ba-unauthorized';
/** 另一个标签页换了账号：这一页显示的人和实际登录的人不一样了 */
export const SWITCHED_EVENT = 'ba-account-switched';

let shownUser = '';
/** 页面上显示的是谁。每个请求都带上，后端发现和实际登录的不是同一个人就拒绝执行。 */
export function setShownUser(userId: string) {
  shownUser = userId;
}

const userHeader = (url: string): Record<string, string> =>
  shownUser && !url.includes('/api/v1/auth/') ? { 'X-BA-User': encodeURIComponent(shownUser) } : {};

function readCookie(name: string): string {
  const m = document.cookie.split('; ').find((c) => c.startsWith(`${name}=`));
  return m ? decodeURIComponent(m.slice(name.length + 1)) : '';
}

function csrfHeaders(method: string | undefined): Record<string, string> {
  const m = (method ?? 'GET').toUpperCase();
  if (m === 'GET' || m === 'HEAD') return {};
  const v = readCookie('ba_csrf');
  return v ? { 'X-CSRF-Token': v } : {};
}

/** 旧版本把登录令牌存在 localStorage，读到就清掉。 */
export function clearLegacyToken() {
  try {
    localStorage.removeItem('ba-token');
  } catch {
    // ignore
  }
}

export interface AuthMethods {
  password: boolean;
  sso: { name: string } | null;
  /** 全新安装、还没有任何账号：登录页改成创建第一个管理员 */
  needs_setup?: boolean;
}

/** 公司统一登录的入口：由后端跳到公司登录页，登录完再回到当前页面。 */
export function ssoStartUrl(next: string): string {
  return `/api/v1/auth/sso/start?next=${encodeURIComponent(next)}`;
}

export interface Me {
  user: {
    user_id: string;
    username: string;
    display_name: string;
    auth_source?: 'sso' | 'password';
    is_admin?: boolean;
    /** 新手教程看到哪了 */
    guide?: GuideProgress;
  };
  projects: Array<{ project_id: string; name: string; role: string; archived_at?: string | null }>;
}

export async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(url, {
    ...init,
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', ...userHeader(url), ...csrfHeaders(init?.method), ...(init?.headers ?? {}) },
    });
  } catch {
    // 浏览器给的是 Failed to fetch 这类英文
    throw new Error('连不上服务器，请检查网络后重试');
  }
  if (res.status === 401 && !url.endsWith('/auth/login') && !url.endsWith('/auth/me')) {
    window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
  }
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    let info: unknown = null;
    try {
      const data = await res.json();
      if (data?.detail) {
        info = data.detail;
        if (data.detail.code === 'account_switched') window.dispatchEvent(new Event(SWITCHED_EVENT));
        detail =
          typeof data.detail === 'string'
            ? data.detail
            : Array.isArray(data.detail)
              ? '填写的内容不符合要求，请检查长度和格式'
              : data.detail.message ?? JSON.stringify(data.detail);
      }
    } catch {
      // ignore
    }
    throw Object.assign(new Error(detail), { status: res.status, info });
  }
  return (await res.json()) as T;
}

/** 用 fetch 读 SSE（登录 Cookie 会自动带上），自己解析 event/data 块。 */
export async function streamTask(
  taskId: string,
  afterSeq: number,
  handlers: { onEvent: (ev: TaskEvent) => void; onEnd: () => void },
  signal: AbortSignal
): Promise<void> {
  const url = `/api/v1/tasks/${encodeURIComponent(taskId)}/stream?after_seq=${afterSeq}`;
  const res = await fetch(url, {
    credentials: 'same-origin',
    headers: userHeader(url),
    signal,
  });
  if (res.status === 401) {
    window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
    return;
  }
  if (!res.ok || !res.body) throw new Error(`实时推送连接失败：${res.status}`);
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let cut: number;
    while ((cut = buf.indexOf('\n\n')) >= 0) {
      const block = buf.slice(0, cut);
      buf = buf.slice(cut + 2);
      let event = 'message';
      const data: string[] = [];
      for (const line of block.split('\n')) {
        if (line.startsWith('event:')) event = line.slice(6).trim();
        else if (line.startsWith('data:')) data.push(line.slice(5).trimStart());
      }
      if (event === 'task_event' && data.length) handlers.onEvent(JSON.parse(data.join('\n')) as TaskEvent);
      else if (event === 'end') {
        handlers.onEnd();
        return;
      }
    }
  }
  handlers.onEnd();
}

export type InviteRole = 'developer' | 'maintainer' | 'viewer';
export interface InviteItem {
  invite_id: string;
  role: InviteRole;
  max_uses: number;
  uses: number;
  created_by: string;
  created_at: string;
  expires_at: string;
}
/** 打开邀请链接时看到的 */
export interface InviteInfo {
  project_id: string;
  project_name: string;
  role: InviteRole;
  inviter: string;
  expires_at: string;
}

export const cloudApi = {
  listInvites: (projectId: string) => fetchJson<{ items: InviteItem[] }>(`/api/v1/projects/${encodeURIComponent(projectId)}/invites`),
  createInvite: (projectId: string, p: { role: InviteRole; days: number; max_uses: number }) =>
    fetchJson<InviteItem & { token: string }>(`/api/v1/projects/${encodeURIComponent(projectId)}/invites`, {
      method: 'POST',
      body: JSON.stringify(p),
    }),
  revokeInvite: (projectId: string, inviteId: string) =>
    fetchJson<{ items: InviteItem[] }>(
      `/api/v1/projects/${encodeURIComponent(projectId)}/invites/${encodeURIComponent(inviteId)}`,
      { method: 'DELETE' }
    ),
  lookInvite: (token: string) =>
    fetchJson<InviteInfo>('/api/v1/invites/look', { method: 'POST', body: JSON.stringify({ token }) }),
  joinInvite: (token: string) =>
    fetchJson<{ project_id: string; joined: boolean }>('/api/v1/invites/join', { method: 'POST', body: JSON.stringify({ token }) }),
  registerByInvite: (p: { token: string; username: string; display_name: string; password: string }) =>
    fetchJson<Me & { project_id: string }>('/api/v1/invites/register', { method: 'POST', body: JSON.stringify(p) }),
  createExampleProject: () =>
    fetchJson<{ project: { project_id: string; name: string }; first_task: { title: string; goal: string } }>(
      '/api/v1/projects/example',
      { method: 'POST' }
    ),
  login: (username: string, password: string) =>
    fetchJson<Me>('/api/v1/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  authMethods: () => fetchJson<AuthMethods>('/api/v1/auth/methods'),
  setupFirstAdmin: (username: string, displayName: string, password: string) =>
    fetchJson<Me>('/api/v1/auth/setup', {
      method: 'POST',
      body: JSON.stringify({ username, display_name: displayName, password }),
    }),
  getNotifySettings: () => fetchJson<NotifySettings>('/api/v1/me/notification-settings'),
  putNotifySettings: (p: { email_enabled: boolean; kinds: string[] }) =>
    fetchJson<NotifySettings>('/api/v1/me/notification-settings', { method: 'PUT', body: JSON.stringify(p) }),
  requestEmailCode: (email: string) =>
    fetchJson<NotifySettings>('/api/v1/me/email', { method: 'POST', body: JSON.stringify({ email }) }),
  verifyEmailCode: (code: string) =>
    fetchJson<NotifySettings>('/api/v1/me/email/verify', { method: 'POST', body: JSON.stringify({ code }) }),
  sendTestEmail: () => fetchJson<{ ok: boolean; to: string }>('/api/v1/me/email/test', { method: 'POST' }),
  getMyEmails: () => fetchJson<{ items: MailItem[] }>('/api/v1/me/emails'),
  changePassword: (oldPassword: string, newPassword: string) =>
    fetchJson<{ ok: boolean }>('/api/v1/auth/password', {
      method: 'POST',
      body: JSON.stringify({ old_password: oldPassword, new_password: newPassword }),
    }),
  logout: () => fetchJson<{ ok: boolean }>('/api/v1/auth/logout', { method: 'POST' }),
  me: () => fetchJson<Me>('/api/v1/auth/me'),
  getOverview: (projectId: string, viewerId: string) =>
    fetchJson<PlatformOverview>(
      `/api/v1/overview?project_id=${encodeURIComponent(projectId)}&viewer_id=${encodeURIComponent(viewerId)}`
    ),
  getTaskDetail: (taskId: string, viewerId: string) =>
    fetchJson<{
      task: AgentTask;
      events: TaskEvent[];
      approvals: PatchApproval[];
      spans: TraceSpan[];
    }>(`/api/v1/tasks/${encodeURIComponent(taskId)}?viewer_id=${encodeURIComponent(viewerId)}`),
  getTaskEventsCursor: (taskId: string, afterSeq: number) =>
    fetchJson<{ task_id: string; after_seq: number; last_seq: number; events: TaskEvent[] }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/events?after_seq=${afterSeq}`
    ),
  createTask: (payload: {
    project_id: string;
    creator_id: string;
    title: string;
    goal: string;
    auto_run_phase1: boolean;
    use_live_llm: boolean;
    run_in_background?: boolean;
    assignee_id?: string;
    priority?: number;
    due_on?: string;
    plan_first?: boolean;
    depends_on?: string[];
  }) =>
    fetchJson<{ task: AgentTask; approval: PatchApproval | null }>('/api/v1/tasks', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateSchedule: (taskId: string, payload: { priority?: number; due_on?: string; depends_on?: string[] }) =>
    fetchJson<{ task: AgentTask }>(`/api/v1/tasks/${encodeURIComponent(taskId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  startTask: (taskId: string) =>
    fetchJson<{ task: AgentTask }>(`/api/v1/tasks/${encodeURIComponent(taskId)}/start`, { method: 'POST' }),
  assignTask: (taskId: string, assigneeId: string) =>
    fetchJson<{ task: AgentTask }>(`/api/v1/tasks/${encodeURIComponent(taskId)}/assign`, {
      method: 'POST',
      body: JSON.stringify({ assignee_id: assigneeId }),
    }),
  cancelTask: (taskId: string, reason: string) =>
    fetchJson<{ task: AgentTask }>(`/api/v1/tasks/${encodeURIComponent(taskId)}/cancel`, {
      method: 'POST',
      body: JSON.stringify({ reason }),
    }),
  postMessage: (taskId: string, authorId: string, content: string) =>
    fetchJson<{ mode: TaskMessageMode; event: TaskEvent; task: AgentTask }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/messages`,
      { method: 'POST', body: JSON.stringify({ author_id: authorId, content }) }
    ),
  streamUrl: (taskId: string, afterSeq: number) =>
    `/api/v1/tasks/${encodeURIComponent(taskId)}/stream?after_seq=${afterSeq}`,
  decideApproval: (
    approvalId: string,
    payload: { reviewer_id: string; expected_version: number; decision: 'APPROVED' | 'REJECTED'; comment: string }
  ) =>
    fetchJson<{
      task: AgentTask;
      approval: PatchApproval;
      baseline_diff: Record<string, unknown> | null;
      waiting_for_more_approvals?: boolean;
      verifying?: boolean;
    }>(
      `/api/v1/approvals/${encodeURIComponent(approvalId)}/decide`,
      {
        method: 'POST',
        // 批准后立即返回，验收在后台跑，跑完会收到提醒
        body: JSON.stringify({ ...payload, background: true }),
      }
    ),
  createRule: (projectId: string, payload: { pattern: string; approver_ids: string[]; required_approvals: number }) =>
    fetchJson<{ rule: ApprovalRule; rules: ApprovalRule[] }>(
      `/api/v1/projects/${encodeURIComponent(projectId)}/approval-rules`,
      { method: 'POST', body: JSON.stringify(payload) }
    ),
  deleteRule: (projectId: string, ruleId: string) =>
    fetchJson<{ rules: ApprovalRule[] }>(
      `/api/v1/projects/${encodeURIComponent(projectId)}/approval-rules/${encodeURIComponent(ruleId)}`,
      { method: 'DELETE' }
    ),
  addMember: (
    projectId: string,
    payload: { username: string; display_name: string; role: MemberItem['role']; initial_password?: string }
  ) =>
    fetchJson<{ members: MemberItem[] }>(`/api/v1/projects/${encodeURIComponent(projectId)}/members`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  changeRole: (projectId: string, userId: string, role: MemberItem['role']) =>
    fetchJson<{ members: MemberItem[] }>(
      `/api/v1/projects/${encodeURIComponent(projectId)}/members/${encodeURIComponent(userId)}`,
      { method: 'PATCH', body: JSON.stringify({ role }) }
    ),
  removeMember: (projectId: string, userId: string, handoverTo = '') =>
    fetchJson<{ members: MemberItem[] }>(
      `/api/v1/projects/${encodeURIComponent(projectId)}/members/${encodeURIComponent(userId)}${handoverTo ? `?handover_to=${encodeURIComponent(handoverTo)}` : ''}`,
      { method: 'DELETE' }
    ),
  getAudit: (projectId: string) =>
    fetchJson<{ items: ProjectAuditItem[] }>(`/api/v1/projects/${encodeURIComponent(projectId)}/audit`),
  saveGuide: (done: string[], off?: boolean) =>
    fetchJson<GuideProgress>('/api/v1/me/guide', { method: 'PUT', body: JSON.stringify({ done, off }) }),
  getNotifications: (projectId?: string) =>
    fetchJson<{ items: NotificationItem[]; unread: number }>(
      projectId ? `/api/v1/notifications?project_id=${encodeURIComponent(projectId)}` : '/api/v1/notifications'
    ),
  createProject: (projectId: string, name: string, sourceRepo = '', repoToken = '') =>
    fetchJson<{ project: { project_id: string; name: string } }>('/api/v1/projects', {
      method: 'POST',
      body: JSON.stringify({ project_id: projectId, name, source_repo: sourceRepo, repo_token: repoToken }),
    }),
  reverify: (taskId: string) =>
    fetchJson<{ task: AgentTask; verifying?: boolean }>(`/api/v1/tasks/${encodeURIComponent(taskId)}/reverify`, {
      method: 'POST',
    }),
  pushToSource: (taskId: string) =>
    fetchJson<{ branch: string; commit: string; source: string }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/push-to-source`,
      { method: 'POST' }
    ),
  usage: (projectId: string, days = 30) =>
    fetchJson<UsageReport>(`/api/v1/projects/${encodeURIComponent(projectId)}/usage?days=${days}`),
  getTestCommand: (projectId: string) =>
    fetchJson<{ configured: string; detected: string; effective: string; setup_detected?: string }>(
      `/api/v1/projects/${encodeURIComponent(projectId)}/test-command`
    ),
  adminUsers: () => fetchJson<{ items: AdminUser[] }>('/api/v1/admin/users'),
  adminSecurityEvents: (q: { group?: string; outcome?: string; user?: string } = {}) => {
    const p = new URLSearchParams();
    for (const [k, v] of Object.entries(q)) if (v) p.set(k, v);
    const qs = p.toString();
    return fetchJson<{ items: SecurityEvent[] }>(`/api/v1/admin/security-events${qs ? `?${qs}` : ''}`);
  },
  taskDisclosure: (id: string) => fetchJson<Disclosure>(`/api/v1/tasks/${encodeURIComponent(id)}/disclosure`),
  adminBackups: () => fetchJson<BackupStatus>('/api/v1/admin/backups'),
  adminBackupNow: () => fetchJson<BackupStatus>('/api/v1/admin/backups', { method: 'POST' }),
  adminProjects: () => fetchJson<{ items: AdminProject[] }>('/api/v1/admin/projects'),
  adminArchiveProject: (id: string) =>
    fetchJson<{ items: AdminProject[] }>(`/api/v1/admin/projects/${encodeURIComponent(id)}/archive`, { method: 'POST' }),
  adminUnarchiveProject: (id: string) =>
    fetchJson<{ items: AdminProject[] }>(`/api/v1/admin/projects/${encodeURIComponent(id)}/unarchive`, { method: 'POST' }),
  adminJoinProject: (id: string) =>
    fetchJson<{ items: AdminProject[] }>(`/api/v1/admin/projects/${encodeURIComponent(id)}/join`, { method: 'POST' }),
  updateProjectSettings: (
    id: string,
    p: {
      name?: string;
      daily_token_budget?: number;
      max_steps_per_task?: number;
      task_token_budget?: number;
      allow_test_edits?: boolean;
      merge_freeze?: string; test_command?: string; setup_command?: string; sandbox_network?: boolean; private_paths?: string;
    }
  ) =>
    fetchJson<{ project: ProjectInfo }>(`/api/v1/projects/${encodeURIComponent(id)}/settings`, {
      method: 'PATCH',
      body: JSON.stringify(p),
    }),
  getWebhooks: (id: string) => fetchJson<WebhookList>(`/api/v1/projects/${encodeURIComponent(id)}/webhooks`),
  addWebhook: (id: string, p: { kind: string; name: string; url: string; secret: string; events: string[] }) =>
    fetchJson<WebhookList>(`/api/v1/projects/${encodeURIComponent(id)}/webhooks`, { method: 'POST', body: JSON.stringify(p) }),
  patchWebhook: (id: string, wid: string, p: { enabled?: boolean; events?: string[] }) =>
    fetchJson<WebhookList>(`/api/v1/projects/${encodeURIComponent(id)}/webhooks/${encodeURIComponent(wid)}`, {
      method: 'PATCH',
      body: JSON.stringify(p),
    }),
  deleteWebhook: (id: string, wid: string) =>
    fetchJson<WebhookList>(`/api/v1/projects/${encodeURIComponent(id)}/webhooks/${encodeURIComponent(wid)}`, {
      method: 'DELETE',
    }),
  testWebhook: (id: string, wid: string) =>
    fetchJson<WebhookList>(`/api/v1/projects/${encodeURIComponent(id)}/webhooks/${encodeURIComponent(wid)}/test`, {
      method: 'POST',
    }),
  adminAudit: () => fetchJson<{ items: ProjectAuditItem[] }>('/api/v1/admin/audit'),
  adminDisable: (userId: string) =>
    fetchJson<{ items: AdminUser[] }>(`/api/v1/admin/users/${encodeURIComponent(userId)}/disable`, { method: 'POST' }),
  adminEnable: (userId: string) =>
    fetchJson<{ items: AdminUser[] }>(`/api/v1/admin/users/${encodeURIComponent(userId)}/enable`, { method: 'POST' }),
  adminSetAdmin: (userId: string, isAdmin: boolean) =>
    fetchJson<{ items: AdminUser[] }>(`/api/v1/admin/users/${encodeURIComponent(userId)}/admin`, {
      method: 'POST',
      body: JSON.stringify({ is_admin: isAdmin }),
    }),
  adminResetPassword: (userId: string, newPassword: string) =>
    fetchJson<{ items: AdminUser[] }>(`/api/v1/admin/users/${encodeURIComponent(userId)}/password`, {
      method: 'POST',
      body: JSON.stringify({ new_password: newPassword }),
    }),
  markNotificationsRead: (ids: string[] = []) =>
    fetchJson<{ unread: number }>('/api/v1/notifications/read', { method: 'POST', body: JSON.stringify({ ids }) }),
  rollbackTask: (taskId: string, operatorId: string) =>
    fetchJson<{ task: AgentTask }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/rollback?operator_id=${encodeURIComponent(operatorId)}`,
      { method: 'POST' }
    ),
  nudge: (taskId: string) =>
    fetchJson<{ nudged: string[] }>(`/api/v1/tasks/${encodeURIComponent(taskId)}/nudge`, { method: 'POST' }),
  mergeTask: (taskId: string, mergerId: string, force = false) =>
    fetchJson<{ task: AgentTask; merge_report: Record<string, unknown> }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/merge`,
      {
        method: 'POST',
        body: JSON.stringify({ merger_id: mergerId, force }),
      }
    ),
  createMemory: (payload: {
    project_id: string;
    author_id: string;
    tier: 'personal' | 'task' | 'project_shared';
    module_tag: string;
    title: string;
    content: string;
  }) =>
    fetchJson<TeamMemory>('/api/v1/memories', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  reviewMemory: (
    memoryId: string,
    payload: { reviewer_id: string; expected_version: number; action: 'approve' | 'reject'; module_tag?: string; title?: string; content?: string }
  ) =>
    fetchJson<TeamMemory>(`/api/v1/memories/${encodeURIComponent(memoryId)}/review`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
};
