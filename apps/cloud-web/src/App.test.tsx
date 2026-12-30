import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import App from './App';
import { buildThread, displayStatus, formatTokens, summarizeSteps } from './format';
import { TaskList } from './TaskList';
import { NewTaskForm, TaskThread } from './TaskThread';
import type { AgentTask, TaskEvent } from './types';

const mockOverview = {
  project: {
    project_id: 'proj_commerce_core',
    name: 'Commerce Settlement Core',
    repo_path: '/repos/proj_commerce_core',
    default_branch: 'main',
    daily_token_budget: 300000,
    tokens_used_today: 4200,
    max_steps_per_task: 20,
  },
  members: [
    { project_id: 'proj_commerce_core', user_id: 'alice_dev', username: 'alice_dev', display_name: 'alice_dev', role: 'developer' },
    { project_id: 'proj_commerce_core', user_id: 'bob_maintainer', username: 'bob_maintainer', display_name: 'bob_maintainer', role: 'maintainer' },
    { project_id: 'proj_commerce_core', user_id: 'dave_viewer', username: 'dave_viewer', display_name: 'Dave (只读观察员)', role: 'viewer' },
  ],
  tasks: [
    {
      task_id: 'task_fix_coupon',
      project_id: 'proj_commerce_core',
      creator_id: 'alice_dev',
      title: '修复满减优惠券超额抵扣缺陷',
      goal: '截断折后商品金额不低于 0',
      status: 'WAITING_APPROVAL',
      branch_name: 'agent/task_fix_coupon',
      base_commit: 'abc1234',
      worktree_path: '/wt/task_fix_coupon',
      version: 5,
      max_steps: 20,
      steps_used: 3,
      token_budget: 60000,
      tokens_used: 2150,
      trace_id: 'tr_001',
      prompt_prefix_hash: 'deadbeef',
      cache_hit_turns: 1,
      baseline_diff: { verdict: 'PASSED_WITH_PRE_EXISTING' },
      merge_result: { merged: true },
      error_message: '',
      created_at: '2026-12-02T00:00:00Z',
      updated_at: '2026-12-02T00:01:00Z',
    },
  ],
  approvals: [],
  memories: [],
  security_audits: [],
  sandbox_pool: {
    image: 'bitagent-sandbox:py-node',
    target_pool_size: 3,
    warm_idle_count: 3,
    busy_count: 0,
    replenishing_count: 0,
    total_warm_leases: 6,
    total_destroyed: 6,
    orphans_reaped: 1,
    limits: {
      network: 'none',
      cpus: '1.0',
      memory: '512m',
      pids_limit: 64,
      user: '10001:10001',
      read_only_rootfs: true,
    },
  },
  active_worktrees: [{}],
  benchmarks: {
    phase1_worktree_handoff: {
      worktree_vs_full_clone: {
        concurrent_tasks: 8,
        incremental_disk_saved_ratio: 0.724,
        worktree_mean_ms: 85.2,
        full_clone_mean_ms: 340.5,
        wall_time_speedup_factor: 3.9,
      },
      cross_user_handoff_and_cas: {
        single_winner_enforced: true,
        cas_outcomes: ['CONFLICT_409', 'SUCCEEDED_200'],
      },
    },
    phase2_sandbox_pool: {
      cold_docker_run: { total_mean_ms: 1420, total_p50_ms: 1390, container_boot_mean_ms: 810 },
      warm_pool_exec: { total_mean_ms: 560, total_p50_ms: 540, lease_acquire_mean_ms: 0.8 },
      comparison: { end_to_end_speedup_mean: 2.54, container_acquire_speedup_factor: 1012.5 },
    },
    phase3_e2e_workflow: null,
  },
};

const task = mockOverview.tasks[0] as unknown as AgentTask;

const events: TaskEvent[] = [
  { task_id: task.task_id, seq: 1, event_type: 'WORKTREE_CREATED', actor_id: 'alice_dev', payload: { branch_name: 'agent/task_fix_coupon', base_commit: 'abc1234def' }, created_at: '2026-12-02T00:00:01Z' },
  { task_id: task.task_id, seq: 2, event_type: 'TOOL_CALL', actor_id: 'MainAgent', payload: { tool: 'read_file', role: 'main', call_id: 'c1', args: { path: 'src/pricing.py' } }, created_at: '2026-12-02T00:00:02Z' },
  { task_id: task.task_id, seq: 3, event_type: 'TOOL_RESULT', actor_id: 'MainAgent', payload: { tool: 'read_file', role: 'main', call_id: 'c1', status: 'ok', preview: '1\tdef calculate_order_payable', chars: 30 }, created_at: '2026-12-02T00:00:03Z' },
  { task_id: task.task_id, seq: 4, event_type: 'TOOL_CALL', actor_id: 'MainAgent', payload: { tool: 'write_file', role: 'main', call_id: 'c2', args: { path: 'pyproject.toml' } }, created_at: '2026-12-02T00:00:04Z' },
  { task_id: task.task_id, seq: 5, event_type: 'TOOL_RESULT', actor_id: 'MainAgent', payload: { tool: 'write_file', role: 'main', call_id: 'c2', status: 'denied', preview: 'DENIED: 受保护文件', chars: 12 }, created_at: '2026-12-02T00:00:05Z' },
  { task_id: task.task_id, seq: 6, event_type: 'STATE_WAITING_APPROVAL', actor_id: 'orchestrator', payload: { from: 'RUNNING', to: 'WAITING_APPROVAL' }, created_at: '2026-12-02T00:00:06Z' },
];

const approval = {
  approval_id: 'appr_1',
  task_id: task.task_id,
  project_id: 'proj_commerce_core',
  proposer_id: 'alice_dev',
  summary: '折后商品金额截断为 0',
  file_diffs: [{ path: 'src/pricing.py', is_new: false, added_lines: 1, removed_lines: 1, unified_diff: '@@ -1 +1 @@\n-a\n+b' }],
  status: 'PENDING',
  reviewer_id: null,
  review_comment: '',
  version: 1,
  created_at: '2026-12-02T00:00:06Z',
};

let guide: { done: string[]; off: boolean } | undefined; // 不给就是老后端，不弹教程
let notifItems: Array<Record<string, unknown>> = [];
const auditItems = [
  {
    audit_id: 'pa_1',
    project_id: 'proj_commerce_core',
    actor_id: 'carol_owner',
    action: 'member_role',
    target: 'alice_dev',
    detail: { from: 'viewer', to: 'developer' },
    created_at: '2026-12-02T00:00:00Z',
  },
];

// 机器繁忙时首屏数据可能超过默认的 1 秒
const WAIT = { timeout: 5000 };

const notifySettings = {
  mail_available: true,
  allowed_domains: ['corp.example'],
  email: 'bob@corp.example',
  pending_email: '',
  email_enabled: true,
  kinds: ['review_requested', 'rejected'],
  all_kinds: [
    { kind: 'review_requested', label: '待我审批的补丁' },
    { kind: 'vote', label: '我的任务有人批准（还差人）' },
    { kind: 'rejected', label: '我的任务被关闭' },
  ],
};

const myProjects = [
  { project_id: 'proj_commerce_core', name: 'Commerce Settlement Core', role: 'maintainer' },
  { project_id: 'proj_payments', name: 'Payments Gateway', role: 'developer' },
];
let isAdmin = false;
// 登录在 HttpOnly Cookie 里，前端看不到；测试里用这个开关模拟“后端认得这个浏览器”
let signedIn = false;
beforeEach(() => {
  signedIn = false;
});
const securityEvents = [
  { event_id: 'se1', created_at: new Date().toISOString(), kind: 'login', outcome: 'failed', user_id: '', username: 'ghost', ip: '10.0.0.8', user_agent: 'x', project_id: '', target: '', detail: { reason: 'bad_credentials' } },
  { event_id: 'se2', created_at: new Date().toISOString(), kind: 'task_merge', outcome: 'ok', user_id: 'erin_dev', username: 'erin_dev', ip: '10.0.0.9', user_agent: 'x', project_id: 'proj_commerce_core', target: 'task_1', detail: { branch: 'main' } },
];
const baseAdminUsers = [
  { user_id: 'bob_maintainer', username: 'bob_maintainer', display_name: 'Bob', is_admin: true, disabled: false, disabled_at: null, auth_source: 'password', project_count: 2, last_login_at: null, created_at: '2026-01-01' },
  { user_id: 'alice_dev', username: 'alice_dev', display_name: 'Alice', is_admin: false, disabled: false, disabled_at: null, auth_source: 'sso', project_count: 1, last_login_at: null, created_at: '2026-01-01' },
  { user_id: 'old_dev', username: 'old_dev', display_name: 'Old', is_admin: false, disabled: true, disabled_at: '2026-02-01', auth_source: 'password', project_count: 1, last_login_at: null, created_at: '2026-01-01' },
];
let adminUsers = baseAdminUsers;

let authMethods: { password: boolean; sso: { name: string } | null } = { password: true, sso: null };

const webhookList = {
  items: [
    { webhook_id: 'wh1', kind: 'wecom', kind_label: '企业微信群', name: '研发群', url_masked: 'https://qyapi.weixin.qq.com/…3456', has_secret: false, events: ['review_requested', 'merged'], enabled: true, last_ok: false, last_error: '对方拒绝了消息：invalid', last_sent_at: null, created_at: '2026-01-01' },
  ],
  kinds: [
    { kind: 'wecom', label: '企业微信群' },
    { kind: 'feishu', label: '飞书群' },
    { kind: 'generic', label: '自定义 Webhook' },
  ],
  events: [
    { event: 'review_requested', label: '有补丁等待审批' },
    { event: 'merged', label: '合并进主干' },
  ],
  default_events: ['review_requested', 'merged'],
};
let adminProjects = [
  { project_id: 'proj_commerce_core', name: 'Commerce Settlement Core', created_at: '2026-01-01', archived: false, archived_at: null, joined: true, daily_token_budget: 300000, tokens_used_today: 4200, max_steps_per_task: 20, member_count: 3, task_count: 1, last_activity_at: null, owners: [{ user_id: 'carol_owner', name: 'Carol' }] },
  { project_id: 'proj_legacy', name: 'Legacy Billing', created_at: '2026-01-01', archived: false, archived_at: null, joined: false, daily_token_budget: 100000, tokens_used_today: 0, max_steps_per_task: 20, member_count: 1, task_count: 0, last_activity_at: null, owners: [{ user_id: 'zoe', name: 'Zoe' }] },
];
let projectOverride: Record<string, unknown> = {};

function stubApi(userId = 'bob_maintainer', taskOverride: Partial<AgentTask> = {}, approvalOverride: Record<string, unknown> = {}) {
  const t = { ...task, ...taskOverride };
  const appr = { ...approval, ...approvalOverride };
  const ov = { ...mockOverview, tasks: [t], project: { ...mockOverview.project, ...projectOverride } };
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const u = String(input);
      if (u.includes('/api/v1/auth/methods')) return new Response(JSON.stringify(authMethods), { status: 200 });
      if (u.includes('/api/v1/admin/security-events')) return new Response(JSON.stringify({ items: securityEvents }), { status: 200 });
      if (u.includes('/webhooks')) return new Response(JSON.stringify(webhookList), { status: 200 });
      if (u.includes('/api/v1/admin/projects')) {
        if (u.endsWith('/archive')) adminProjects = adminProjects.map((x) => (u.includes(x.project_id) ? { ...x, archived: true } : x));
        return new Response(JSON.stringify({ items: adminProjects }), { status: 200 });
      }
      if (u.includes('/api/v1/admin/backups')) return new Response(JSON.stringify({ enabled: true, dir: '/b', keep: 14, hour: 3, same_disk: false, running: false, overdue: false, error: '', items: [] }), { status: 200 });
      if (u.includes('/api/v1/admin/audit')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (u.includes('/api/v1/admin/users')) {
        if (u.endsWith('/disable')) adminUsers = adminUsers.map((x) => (u.includes(x.user_id) ? { ...x, disabled: true } : x));
        return new Response(JSON.stringify({ items: adminUsers }), { status: 200 });
      }
      if (u.includes('/api/v1/me/notification-settings')) return new Response(JSON.stringify(notifySettings), { status: 200 });
      if (u.includes('/api/v1/me/emails')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      if (u.includes('/api/v1/auth/me') && !signedIn) return new Response(JSON.stringify({ detail: '请先登录' }), { status: 401 });
      if (u.includes('/api/v1/auth/me')) {
        return new Response(JSON.stringify({ user: { user_id: userId, username: userId, display_name: userId, is_admin: isAdmin, guide }, projects: myProjects }), {
          status: 200,
        });
      }
      if (u.includes('/api/v1/overview')) return new Response(JSON.stringify(ov), { status: 200 });
      if (u.includes('/api/v1/notifications/read')) return new Response(JSON.stringify({ unread: 0 }), { status: 200 });
      if (u.includes('/api/v1/notifications')) {
        return new Response(JSON.stringify({ items: notifItems, unread: notifItems.filter((n) => !n.read_at).length }), {
          status: 200,
        });
      }
      if (u.includes('/audit')) return new Response(JSON.stringify({ items: auditItems }), { status: 200 });
      if (u.endsWith('/messages')) {
        return new Response(JSON.stringify({ mode: 'revise', event: { ...events[0], seq: 9999, event_type: 'USER_MESSAGE' } }), { status: 200 });
      }
      if (u.includes('/usage?')) {
        return new Response(
          JSON.stringify({
            days: 30,
            totals: { billable: 1200000, input: 3000000, cached: 2400000, output: 90000, calls: 80, cache_hit_rate: 0.8, tasks: 4, merged_tasks: 3, tokens_per_merged_task: 400000 },
            by_day: [{ day: '2026-12-18', tokens: 1200000 }],
            by_member: [{ user_id: 'alice_dev', tokens: 1200000, tasks: 4, merged: 3 }],
            top_tasks: [],
          }),
          { status: 200 }
        );
      }
      if (u.endsWith('/reverify')) return new Response(JSON.stringify({ task: t, verifying: true }), { status: 200 });
      return new Response(JSON.stringify({ task: t, events, approvals: [appr], spans: [] }), { status: 200 });
    })
  );
}

// 页面位置记在地址栏里，不清掉会带进下一个用例
beforeEach(() => window.history.replaceState(null, '', '/'));

describe('新手教程', () => {
  beforeEach(() => {
    localStorage.clear();
    signedIn = true;
    vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([{}] as unknown as DOMRectList);
  });
  afterEach(() => {
    guide = undefined;
    vi.restoreAllMocks();
  });
  const saved = () =>
    vi.mocked(fetch).mock.calls.filter(([u]) => String(u).endsWith('/me/guide')).map(([, init]) => JSON.parse(String(init?.body)));

  it('第一次进来自动开始；跳过后记在账号上，不再弹，问号里还能打开', async () => {
    guide = { done: [], off: false };
    stubApi();
    render(<App />);
    expect(await screen.findByRole('dialog', { name: /欢迎来到 BitAgent/ })).toBeInTheDocument();
    // 项目里有任务时要讲对话和改动这两步，不能当成空项目
    fireEvent.click(screen.getByText('带我走一遍'));
    expect(screen.getByRole('img', { name: /第 2 步/ }).querySelectorAll('i').length).toBeGreaterThanOrEqual(9);
    fireEvent.click(screen.getByText('跳过'));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(saved()).toEqual([{ done: ['start', 'task'], off: true }]);
    expect(screen.getByText(/点右上角的问号/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '团队规范' }));
    await new Promise((r) => setTimeout(r, 700));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '新手教程' }));
    fireEvent.click(screen.getByRole('menuitem', { name: '从头看一遍教程' }));
    expect(screen.getByRole('dialog', { name: /欢迎来到 BitAgent/ })).toBeInTheDocument();
  });

  it('看过开头的人，第一次打开某一页时只讲这一页，讲过就不再讲', async () => {
    guide = { done: ['start', 'task', 'review'], off: false };
    stubApi();
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: '团队规范' }));
    fireEvent.click(await screen.findByText('知道了', {}, { timeout: 3000 }));
    expect(saved()).toEqual([{ done: ['team'] }]);
    fireEvent.click(screen.getByRole('button', { name: /^任务/ }));
    fireEvent.click(screen.getByRole('button', { name: '团队规范' }));
    await new Promise((r) => setTimeout(r, 700));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });
});

describe('BitAgent 任务工作区', () => {
  beforeEach(() => {
    localStorage.clear();
    signedIn = true;
  });

  it('选中任务后显示对话、工具调用和待审批补丁', async () => {
    stubApi();
    render(<App />);
    await waitFor(() => expect(screen.getByRole('heading', { name: task.title })).toBeInTheDocument(), WAIT);
    // 连续的工具调用折叠成一句摘要
    expect(await screen.findByText('查看 1 个文件', {}, WAIT)).toBeInTheDocument();
    expect(screen.getByText('1 次被拦截')).toBeInTheDocument();
    expect(await screen.findByText('折后商品金额截断为 0', {}, WAIT)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /批准并验收/ })).toBeEnabled();
    expect(screen.getByPlaceholderText('提修改意见，Agent 会在同一分支上返工')).toBeEnabled();
  });

  it('审批面板：要求修改把意见发给 Agent，关闭任务要写原因', async () => {
    stubApi();
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: /要求修改/ }, WAIT));
    const box = screen.getByLabelText(/要 Agent 改什么/);
    fireEvent.change(box, { target: { value: '错误码改成 409' } });
    fireEvent.click(screen.getByRole('button', { name: '发给 Agent 返工' }));
    await waitFor(() => {
      const calls = (fetch as unknown as { mock: { calls: [RequestInfo, RequestInit?][] } }).mock.calls;
      const sent = calls.find(([u]) => String(u).endsWith('/messages'));
      expect(sent && String(sent[1]?.body)).toContain('错误码改成 409');
    });
    fireEvent.click(await screen.findByRole('button', { name: '关闭任务' }, WAIT));
    expect(screen.getByText(/改动全部作废/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '确认关闭任务' })).toBeDisabled();
  });

  it('验收失败的任务可以重跑验收，并能看到报错输出', async () => {
    stubApi('alice_dev', { status: 'FAILED', error_message: '验收出错：Docker 没有运行' });
    render(<App />);
    expect(await screen.findByText('验收出错：Docker 没有运行', {}, WAIT)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '重跑验收' })).toBeEnabled();
  });

  it('运行环境页显示近 30 天用量：缓存命中率、每个合并任务平均、按成员', async () => {
    stubApi();
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: '运行环境' }, WAIT));
    expect(await screen.findByText('近 30 天用量', {}, WAIT)).toBeInTheDocument();
    expect(screen.getByText('80%')).toBeInTheDocument();
    expect(screen.getByText('4 / 3')).toBeInTheDocument();
  });

  it('只读成员不能发消息也不能审批', async () => {
    stubApi('dave_viewer');
    render(<App />);
    expect(await screen.findByPlaceholderText('只读成员不能给 Agent 发消息', {}, WAIT)).toBeDisabled();
    expect(await screen.findByRole('button', { name: /批准并验收/ }, WAIT)).toBeDisabled();
  });
});

describe('公司统一登录', () => {
  beforeEach(() => {
    localStorage.clear();
    authMethods = { password: true, sso: { name: '飞书账号' } };
  });
  afterEach(() => {
    authMethods = { password: true, sso: null };
    window.history.replaceState(null, '', '/');
  });

  it('开启后登录页多一个公司账号入口，本地账号仍可用', async () => {
    stubApi();
    render(<App />);
    const link = await screen.findByRole('link', { name: '使用飞书账号登录' }, WAIT);
    expect(link.getAttribute('href')).toContain('/api/v1/auth/sso/start');
    expect(screen.getByLabelText('用户名')).toBeInTheDocument();
  });

  it('关掉密码登录后只剩公司账号入口', async () => {
    authMethods = { password: false, sso: { name: '飞书账号' } };
    stubApi();
    render(<App />);
    expect(await screen.findByRole('link', { name: '使用飞书账号登录' }, WAIT)).toBeInTheDocument();
    expect(screen.queryByLabelText('用户名')).not.toBeInTheDocument();
  });

  it('从公司登录回来直接是登录状态，旧版存在本机的令牌会被清掉', async () => {
    signedIn = true;
    localStorage.setItem('ba-token', 'old-token-from-previous-version');
    stubApi();
    render(<App />);
    await waitFor(() => expect(screen.getByRole('heading', { name: task.title })).toBeInTheDocument(), WAIT);
    expect(localStorage.getItem('ba-token')).toBeNull();
  });

  it('公司登录失败时在登录页显示原因', async () => {
    window.history.replaceState(null, '', `/#sso_error=${encodeURIComponent('只允许公司邮箱的账号登录')}`);
    stubApi();
    render(<App />);
    expect(await screen.findByRole('alert', {}, WAIT)).toHaveTextContent('只允许公司邮箱的账号登录');
    expect(window.location.hash).toBe('');
  });
});

describe('邮件提醒', () => {
  beforeEach(() => {
    localStorage.clear();
    signedIn = true;
  });
  afterEach(() => window.history.replaceState(null, '', '/'));

  it('账号菜单进入账号设置，显示已验证邮箱和接收的提醒类型', async () => {
    stubApi();
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: /^Bob，/ }, WAIT));
    fireEvent.click(screen.getByRole('menuitem', { name: '账号设置' }));
    expect(await screen.findByRole('heading', { name: '账号设置' }, WAIT)).toBeInTheDocument();
    // 两次新密码不一样时不能提交
    fireEvent.change(screen.getByLabelText('原密码'), { target: { value: 'old-pass-1' } });
    fireEvent.change(screen.getByLabelText(/新密码/), { target: { value: 'new-pass-22' } });
    fireEvent.change(screen.getByLabelText('再输一次'), { target: { value: 'new-pass-2' } });
    expect(screen.getByRole('button', { name: '修改密码' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText('再输一次'), { target: { value: 'new-pass-22' } });
    fireEvent.click(screen.getByRole('button', { name: '修改密码' }));
    expect(await screen.findByText(/密码已修改/)).toBeInTheDocument();
    expect(await screen.findByText('bob@corp.example', {}, WAIT)).toBeInTheDocument();
    expect(screen.getByLabelText('待我审批的补丁')).toBeChecked();
    expect(screen.getByLabelText('我的任务有人批准（还差人）')).not.toBeChecked();
    expect(screen.getByRole('button', { name: '发测试邮件' })).toBeEnabled();
  });

  it('邮件里的链接直接打开对应任务的改动面板', async () => {
    window.history.replaceState(null, '', `/?task=${task.task_id}&panel=changes`);
    stubApi();
    render(<App />);
    await waitFor(() => expect(screen.getByRole('heading', { name: task.title })).toBeInTheDocument(), WAIT);
    // 地址栏保留任务和面板：刷新还在这里，也能直接复制给同事
    expect(window.location.search).toBe(`?p=proj_commerce_core&task=${task.task_id}&panel=changes`);
  });
});

async function openAdmin() {
  fireEvent.click(await screen.findByRole('button', { name: /平台管理员|维护者|所有者|开发者/ }, WAIT));
  fireEvent.click(await screen.findByRole('menuitem', { name: '账号管理' }, WAIT));
}

describe('项目切换与账号管理', () => {
  beforeEach(() => {
    localStorage.clear();
    signedIn = true;
    adminUsers = baseAdminUsers;
  });
  afterEach(() => {
    isAdmin = false;
  });

  it('顶栏可以切换项目，切换后按新项目加载', async () => {
    stubApi();
    render(<App />);
    const btn = await screen.findByRole('button', { name: /当前项目：Commerce Settlement Core/ }, WAIT);
    fireEvent.click(btn);
    expect(screen.queryByRole('menuitem', { name: '新建项目' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('menuitemradio', { name: /Payments Gateway/ }));
    await waitFor(() => {
      const calls = (fetch as unknown as { mock: { calls: unknown[][] } }).mock.calls.map((c) => String(c[0]));
      expect(calls.some((u) => u.includes('/api/v1/overview?project_id=proj_payments'))).toBe(true);
    }, WAIT);
    expect(localStorage.getItem('ba-project')).toBe('proj_payments');
    expect(screen.queryByRole('button', { name: '账号管理' })).not.toBeInTheDocument();
  });

  it('管理员可以停用账号，停用前要确认', async () => {
    isAdmin = true;
    stubApi();
    render(<App />);
    await openAdmin();
    expect(await screen.findByRole('heading', { name: '账号管理' }, WAIT)).toBeInTheDocument();
    expect(await screen.findByText('已停用', {}, WAIT)).toBeInTheDocument();
    // Alice 是公司账号：没有“重置密码”
    const alice = screen.getByText('alice_dev').closest('li') as HTMLElement;
    expect(alice.textContent).toContain('公司账号');
    expect(alice.querySelector('button')?.textContent).toBe('设为管理员');
    expect(Array.from(alice.querySelectorAll('button')).some((b) => b.textContent === '重置密码')).toBe(false);
    fireEvent.click(Array.from(alice.querySelectorAll('button')).find((b) => b.textContent === '停用') as HTMLElement);
    document.cookie = 'ba_csrf=csrf-abc';
    fireEvent.click(screen.getByRole('button', { name: '确认停用' }));
    await waitFor(() => expect((screen.getByText('alice_dev').closest('li') as HTMLElement).textContent).toContain('已停用'), WAIT);
    // 修改类请求带上防伪造校验值
    const call = (fetch as unknown as { mock: { calls: Array<[string, RequestInit]> } }).mock.calls.find((c) =>
      String(c[0]).endsWith('/alice_dev/disable')
    );
    expect((call?.[1].headers as Record<string, string>)['X-CSRF-Token']).toBe('csrf-abc');
    document.cookie = 'ba_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT';

    // 安全日志：失败的登录标红，带 IP
    expect(await screen.findByText(/密码登录失败（用户名或密码不对）/, {}, WAIT)).toBeInTheDocument();
    expect(screen.getByText(/合并了任务 task_1 到 main/)).toBeInTheDocument();
    expect(screen.getAllByText(/10\.0\.0\.8/).length).toBeGreaterThan(0);
  });
});

describe('项目归档、项目设置与群提醒', () => {
  beforeEach(() => {
    signedIn = true;
    projectOverride = {};
  });
  afterEach(() => {
    isAdmin = false;
    projectOverride = {};
  });

  it('归档的项目顶部提示只能查看', async () => {
    projectOverride = { archived_at: '2026-02-01T00:00:00+00:00' };
    stubApi();
    render(<App />);
    expect(await screen.findByText(/这个项目已归档，只能查看/, {}, WAIT)).toBeInTheDocument();
  });

  it('维护者能看到群提醒和项目设置，但改不了', async () => {
    stubApi('bob_maintainer');
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: '成员与权限' }, WAIT));
    expect(await screen.findByText('研发群', {}, WAIT)).toBeInTheDocument();
    expect(screen.getByText(/上次失败：对方拒绝了消息/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /添加群机器人/ })).toBeDisabled();
    expect(screen.queryByRole('button', { name: '发测试消息' })).not.toBeInTheDocument();
    expect(screen.getByLabelText('每日 Token 预算')).toBeDisabled();
  });

  it('管理员在账号管理里看到全部项目，归档前要确认', async () => {
    isAdmin = true;
    stubApi();
    render(<App />);
    await openAdmin();
    const legacy = (await screen.findByText('Legacy Billing', {}, WAIT)).closest('li') as HTMLElement;
    expect(legacy.textContent).toContain('所有者 Zoe');
    expect(Array.from(legacy.querySelectorAll('button')).map((b) => b.textContent)).toEqual(['加入', '归档']);
    fireEvent.click(Array.from(legacy.querySelectorAll('button')).find((b) => b.textContent === '归档') as HTMLElement);
    fireEvent.click(screen.getByRole('button', { name: '确认归档' }));
    await waitFor(
      () => expect((screen.getByText('Legacy Billing').closest('li') as HTMLElement).textContent).toContain('已归档'),
      WAIT
    );
  });
});

describe('登录与职责分离', () => {
  beforeEach(() => localStorage.clear());

  it('没有登录时只显示登录页', async () => {
    stubApi();
    render(<App />);
    expect(await screen.findByRole('heading', { name: '登录' }, WAIT)).toBeInTheDocument();
    expect(screen.queryByText(task.title)).not.toBeInTheDocument();
  });

  it('维护者不能批准自己负责的任务', async () => {
    signedIn = true;
    stubApi('bob_maintainer', { creator_id: 'bob_maintainer' });
    render(<App />);
    expect(await screen.findByRole('button', { name: /批准并验收/ }, WAIT)).toBeDisabled();
    expect(screen.getByText('这是你负责的任务，需要其他人审批。')).toBeInTheDocument();
  });
});

describe('按目录审批与多人审批', () => {
  beforeEach(() => {
    localStorage.clear();
    signedIn = true;
  });

  const review = (approvedBy: string[], vote: string | null = null) => ({
    review: {
      requirements: [
        {
          rule_id: 'r1',
          pattern: 'src/',
          files: ['src/pricing.py'],
          approver_ids: ['bob_maintainer', 'carol_owner'],
          required: 2,
          approved_by: approvedBy,
          satisfied: approvedBy.length >= 2,
          unreachable: false,
        },
      ],
      votes: approvedBy.map((u) => ({ reviewer_id: u, decision: 'APPROVED', comment: '' })),
      satisfied: approvedBy.length >= 2,
      approved_count: approvedBy.length,
      viewer: { can_review: vote === null, reason: vote ? '你已经审过这一版' : '', vote },
    },
  });

  it('平台核对：列出补丁事实、冲突标记和别的任务也在改的文件', async () => {
    const facts = {
      files: 2,
      new_files: ['tests/test_x.py'],
      added_lines: 12,
      removed_lines: 1,
      new_tests: ['tests/test_x.py'],
      modified_tests: [],
      conflict_markers: ['src/context.py'],
      overlaps: [{ task_id: 't9', title: 'API 模块', status: 'WAITING_APPROVAL', files: ['src/context.py'] }],
    };
    stubApi('bob_maintainer', {}, { review: { ...review([]).review, facts } });
    render(<App />);
    expect(await screen.findByText(/改了 2 个文件（新建 1 个）/, {}, WAIT)).toBeInTheDocument();
    expect(screen.getByText('还留着冲突标记：src/context.py')).toBeInTheDocument();
    expect(screen.getByText(/任务「API 模块」（待审批）也改了 src\/context.py/)).toBeInTheDocument();
  });

  it('还差别人时按钮只写“批准”，并显示每条规则的进度', async () => {
    stubApi('bob_maintainer', {}, review([]));
    render(<App />);
    expect(await screen.findByRole('button', { name: '批准' }, WAIT)).toBeEnabled();
    expect(screen.getByText('src/')).toBeInTheDocument();
    expect(screen.getByText('0/2')).toBeInTheDocument();
  });

  it('我这一票凑齐时按钮是“批准并验收”', async () => {
    stubApi('bob_maintainer', {}, review(['carol_owner']));
    render(<App />);
    expect(await screen.findByRole('button', { name: /批准并验收/ }, WAIT)).toBeEnabled();
    expect(screen.getByText('1/2')).toBeInTheDocument();
  });

  it('已经投过票的人不能再投', async () => {
    stubApi('bob_maintainer', {}, review(['bob_maintainer'], 'APPROVED'));
    render(<App />);
    expect(await screen.findByText('你已批准，等待其他审批人。', {}, WAIT)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '批准' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '关闭任务' })).toBeDisabled();
  });

  it('审批规则：非所有者只能看', async () => {
    stubApi('bob_maintainer');
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: '成员与权限' }, WAIT));
    expect(await screen.findByText('所有文件', {}, WAIT)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /新增规则/ })).toBeDisabled();
  });
});

describe('成员与权限、提醒', () => {
  beforeEach(() => {
    localStorage.clear();
    signedIn = true;
    notifItems = [];
  });

  it('维护者能看成员和操作记录，但不能改角色', async () => {
    stubApi('bob_maintainer');
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: '成员与权限' }, WAIT));
    expect(await screen.findByText('Carol 把 Alice 从只读成员改为开发者', {}, WAIT)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /邀请同事/ })).toBeDisabled();
    expect(screen.queryByRole('button', { name: /的角色/ })).not.toBeInTheDocument();
  });

  it('所有者可以用下拉改别人的角色，自己的不行', async () => {
    stubApi('carol_owner');
    const ownerOverview = { ...mockOverview };
    ownerOverview.members = [
      ...mockOverview.members,
      { project_id: 'proj_commerce_core', user_id: 'carol_owner', username: 'carol_owner', display_name: 'carol_owner', role: 'owner' },
    ];
    const prev = globalThis.fetch;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
        String(input).includes('/api/v1/overview')
          ? new Response(JSON.stringify(ownerOverview), { status: 200 })
          : (prev as typeof fetch)(input, init)
      )
    );
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: '成员与权限' }, WAIT));
    const picker = await screen.findByRole('button', { name: 'Alice 的角色：开发者' }, WAIT);
    fireEvent.click(picker);
    expect(screen.getByRole('menuitemradio', { name: '维护者' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Carol 的角色/ })).not.toBeInTheDocument();
  });

  it('提醒铃铛显示未读数，点开跳到对应任务', async () => {
    notifItems = [
      {
        notification_id: 'nt_1',
        user_id: 'bob_maintainer',
        project_id: 'proj_commerce_core',
        kind: 'review_requested',
        task_id: task.task_id,
        approval_id: 'appr_1',
        actor_id: 'alice_dev',
        title: `待你审批：${task.title}`,
        body: 'Alice 发起，改动 1 个文件',
        created_at: '2026-12-02T00:00:00Z',
        read_at: null,
      },
    ];
    stubApi('bob_maintainer');
    render(<App />);
    const bell = await screen.findByRole('button', { name: '提醒，1 条未读' }, WAIT);
    fireEvent.click(screen.getByRole('button', { name: '成员与权限' }));
    fireEvent.click(bell);
    fireEvent.click(screen.getByRole('menuitem', { name: new RegExp(`待你审批：${task.title}`) }));
    expect(await screen.findByRole('heading', { name: task.title }, WAIT)).toBeInTheDocument();
  });
});

describe('summarizeSteps', () => {
  it('同一文件读多次只算一次，被拦截的写入不算修改', () => {
    const tools = buildThread(task, events, mockOverview.members as never).filter((i) => i.kind === 'tool');
    expect(summarizeSteps(tools as never)).toEqual({ text: '查看 1 个文件', blocked: 1 });
  });
});

describe('buildThread', () => {
  it('把工具调用和结果按 call_id 配对，状态事件变成说明行', () => {
    const items = buildThread(task, events, mockOverview.members as never);
    const tools = items.filter((i) => i.kind === 'tool');
    expect(tools).toHaveLength(2);
    expect(tools[0].kind === 'tool' && tools[0].result?.status).toBe('ok');
    expect(tools[1].kind === 'tool' && tools[1].result?.status).toBe('denied');
    expect(items[0].kind).toBe('goal');
    expect(items.some((i) => i.kind === 'system' && i.text.includes('等待维护者审批'))).toBe(true);
  });
});

describe('验收失败与状态显示', () => {
  const names = Array.from({ length: 8 }, (_, i) => `tests/test_mod.py::test_case_${i}`);
  const failed = {
    ...task,
    status: 'FAILED',
    merge_result: null,
    baseline_diff: { verdict: 'FAILED_NEW_REGRESSION', new_regressions: names },
    error_message: `验收未通过：新增失败：${names.join(', ')}`,
  } as unknown as AgentTask;
  const ev = (seq: number, event_type: string, payload: Record<string, unknown>) =>
    ({ task_id: task.task_id, seq, event_type, actor_id: 'bob_maintainer', payload, created_at: '2026-12-02T00:00:09Z' }) as unknown as TaskEvent;

  it('失败用例只列前几个、可展开，失败原因里不再重复整串名单', () => {
    render(
      <TaskThread
        task={failed}
        events={[ev(1, 'INCREMENTAL_VERIFICATION_REPORT', { verdict: 'FAILED_NEW_REGRESSION', new_regressions: names })]}
        members={[]}
        canWrite
        sending={false}
        onSend={async () => true}
      />
    );
    expect(screen.getByText('新增失败 8 个用例')).toBeInTheDocument();
    expect(screen.getByText('验收未通过：改动让 8 个原来能过的用例失败了')).toBeInTheDocument();
    expect(screen.queryByText(names[7])).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '还有 3 个' }));
    expect(screen.getByText(names[7])).toBeInTheDocument();
  });

  it('对话栏隐藏时（量出高度为 0）不把输入框压扁', () => {
    // jsdom 不做排版，scrollHeight 恒为 0，和隐藏时一样
    render(<TaskThread task={failed} events={[]} members={[]} canWrite sending={false} onSend={async () => true} />);
    const box = screen.getByRole('textbox');
    fireEvent.change(box, { target: { value: '改一下' } });
    expect(box.style.height).toBe('auto');
  });

  it('记录谁重跑了验收；关闭任务只显示一行', () => {
    const texts = buildThread(
      failed,
      [
        ev(1, 'STATE_RESUMING', { reverify_by: 'bob_maintainer' }),
        ev(2, 'STATE_RESUMING', { approval_id: 'a1' }),
        ev(3, 'PATCH_REJECTED', { reviewer_id: 'bob_maintainer', comment: '不做了' }),
        ev(4, 'STATE_CANCELLED', {}),
      ],
      []
    )
      .filter((x) => x.kind === 'system')
      .map((x) => (x.kind === 'system' ? x.text : ''));
    expect(texts).toEqual(['Bob 重跑了验收', 'Bob 关闭了任务']);
  });

  it('区分已通过和已合并；大数字用 M', () => {
    expect(displayStatus({ ...failed, status: 'SUCCEEDED' })).toBe('SUCCEEDED');
    expect(displayStatus({ ...failed, status: 'SUCCEEDED', merge_result: { merged: true } } as AgentTask)).toBe('MERGED');
    expect(displayStatus(task)).toBe('WAITING_APPROVAL');
    expect([formatTokens(9999), formatTokens(425_000), formatTokens(5_519_000), formatTokens(20_000_000)]).toEqual(['9,999', '425k', '5.52M', '20M']);
  });
});

describe('派活与“与我相关”', () => {
  const m = (user_id: string, display_name: string, role: string, disabled = 0) =>
    ({ project_id: 'p', user_id, username: user_id, display_name, role, disabled }) as never;
  const team = [
    m('lead', '王磊（技术负责人）', 'owner'),
    m('lina', '李娜（后端开发）', 'developer'),
    m('pm', '钱晨（产品经理）', 'viewer'),
    m('gone', '赵强（后端开发）', 'developer', 1),
  ];
  const assigned = { ...task, status: 'ASSIGNED', creator_id: 'lead', assignee_id: 'lina', started_by: '', merge_result: null } as unknown as AgentTask;

  it('负责人可以选成员，只列开发者及以上的在用成员，派出时带上对方', () => {
    const onCreate = vi.fn();
    render(<NewTaskForm busy={false} onCancel={() => {}} onCreate={onCreate} members={team} viewerId="lead" canAssign />);
    expect(screen.getByRole('button', { name: '开始' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: /^负责人/ }));
    expect(screen.getAllByRole('menuitemradio').map((x) => x.textContent)).toEqual(['我自己（王磊）', '李娜（后端开发）']);
    fireEvent.click(screen.getByRole('menuitemradio', { name: '李娜（后端开发）' }));
    fireEvent.change(screen.getByLabelText('要 Agent 做什么'), { target: { value: '实现建单' } });
    fireEvent.click(screen.getByRole('button', { name: '派给 李娜' }));
    expect(onCreate).toHaveBeenCalledWith('实现建单', '实现建单', 'lina', { priority: 2, due_on: '', plan_first: false, depends_on: [] });
  });

  it('开发者建任务没有负责人选项', () => {
    render(<NewTaskForm busy={false} onCancel={() => {}} onCreate={() => {}} members={team} viewerId="lina" />);
    expect(screen.queryByRole('button', { name: /^负责人/ })).toBeNull();
  });

  it('待开始：负责人看到“开始”，派活的人看到在等谁、能改派和撤回', () => {
    const base = { task: assigned, events: [], members: team, canWrite: true, sending: false, onSend: async () => true, onStart: async () => {}, onAssign: async () => {}, onWithdraw: async () => {} };
    const { unmount } = render(<TaskThread {...base} viewerId="lina" />);
    expect(screen.getByRole('button', { name: '开始' })).toBeEnabled();
    expect(screen.queryByRole('button', { name: '撤回任务' })).toBeNull();
    expect(screen.queryByRole('button', { name: /^负责人/ })).toBeNull();
    unmount();
    render(<TaskThread {...base} viewerId="lead" canAssign />);
    expect(screen.queryByRole('button', { name: '开始' })).toBeNull();
    expect(screen.getByText(/等 李娜 开始/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '撤回任务' })).toBeEnabled();
    expect(screen.getByRole('button', { name: /^负责人/ })).toBeEnabled();
  });

  it('列表只放和自己有关的，等我处理的一定在；看别人的去“进度”', () => {
    const tasks = [
      { ...assigned, task_id: 'a', title: '我的活', mine: true },
      { ...assigned, task_id: 'b', title: '别人的活', mine: false },
    ] as AgentTask[];
    const onOpenProgress = vi.fn();
    const base = { projectName: 'P', tasks, selectedId: null, composing: false, canCreate: true, onSelect: () => {}, onNew: () => {}, onOpenProgress, members: team };
    const { rerender } = render(<TaskList {...base} />);
    expect(screen.getByText('我的活')).toBeInTheDocument();
    expect(screen.queryByText('别人的活')).toBeNull();
    rerender(<TaskList {...base} todo={new Map([['b', '验收通过，可以合并']])} />);
    expect(screen.getByText('别人的活')).toBeInTheDocument();
    rerender(<TaskList {...base} tasks={[tasks[1]]} />);
    expect(screen.getByText(/现在没有你的任务/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '进度' }));
    expect(onOpenProgress).toHaveBeenCalled();
  });
});
