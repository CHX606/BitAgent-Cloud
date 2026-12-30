import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import App from './App';
import { ErrorBoundary } from './ErrorBoundary';
import { buildThread, displayStatus, isOverdue } from './format';
import { formatRoute, parseRoute } from './route';
import { TaskList } from './TaskList';
import { TaskThread } from './TaskThread';
import type { AgentTask, MemberItem, TaskEvent } from './types';

const members = [
  { project_id: 'p', user_id: 'lead', username: 'lead', display_name: '王磊', role: 'owner' },
  { project_id: 'p', user_id: 'lina', username: 'lina', display_name: '李娜', role: 'developer' },
] as MemberItem[];
const make = (id: string, over: Partial<AgentTask> = {}) =>
  ({
    task_id: id, project_id: 'p', creator_id: 'lead', assignee_id: 'lina', started_by: 'lina', title: `任务 ${id}`, goal: '目标', status: 'RUNNING',
    branch_name: `agent/${id}`, worktree_path: '/wt', version: 1, priority: 2, due_on: '', deps: [], merge_result: {}, error_message: '',
    created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z', ...over,
  }) as unknown as AgentTask;
const thread = (task: AgentTask) => <TaskThread task={task} events={[]} members={members} canWrite sending={false} onSend={async () => true} viewerId="lead" />;

beforeEach(() => localStorage.clear());

describe('草稿', () => {
  it('写给 A 任务的话不会带到 B 任务，回到 A 还在，刷新也在', () => {
    const { rerender, unmount } = render(thread(make('a')));
    const box = () => screen.getByLabelText('给 Agent 发消息') as HTMLTextAreaElement;
    fireEvent.change(box(), { target: { value: '只改 A' } });
    rerender(thread(make('b')));
    expect(box().value).toBe('');
    rerender(thread(make('a')));
    expect(box().value).toBe('只改 A');
    unmount();
    render(thread(make('a')));
    expect(box().value).toBe('只改 A');
  });

  it('发出去以后草稿清掉', async () => {
    render(thread(make('a')));
    const box = screen.getByLabelText('给 Agent 发消息') as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: '发了' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(box.value).toBe(''));
    expect(Object.keys(localStorage).filter((k) => k.startsWith('ba-draft:'))).toEqual([]);
  });
});

describe('链接', () => {
  it('地址栏和页面状态互相转换，旧邮件里的链接照样能用', () => {
    expect(parseRoute('?task=t1&panel=changes')).toMatchObject({ view: 'tasks', task: 't1', panel: 'changes' });
    expect(parseRoute('?req=r1').view).toBe('requirements');
    expect(parseRoute('?view=乱写').view).toBe('tasks');
    for (const s of ['?p=x&task=t1', '?p=x&view=requirements&req=r1', '?p=x&view=progress', '']) expect(formatRoute(parseRoute(s))).toBe(s);
  });
});

describe('任务列表', () => {
  const list = (tasks: AgentTask[], todo = new Map<string, string>()) => (
    <TaskList projectName="P" tasks={tasks} selectedId={null} composing={false} canCreate onSelect={() => {}} onNew={() => {}} members={members} todo={todo} />
  );
  const order = () => screen.getAllByText(/^任务 /).map((x) => x.textContent);

  it('待我处理的排最前，按优先级；其余按时间', () => {
    const tasks = [make('新', { updated_at: '2026-12-05T00:00:00Z' }), make('普通'), make('急', { priority: 0 })];
    render(list(tasks, new Map([['普通', '等你审批'], ['急', '派给你的，等你开始']])));
    expect(screen.getByText('待我处理')).toBeInTheDocument();
    const rows = screen.getAllByRole('listitem').map((x) => x.textContent ?? '');
    expect(rows.findIndex((r) => r.includes('任务 急'))).toBeLessThan(rows.findIndex((r) => r.includes('任务 普通')));
    expect(rows.findIndex((r) => r.includes('任务 普通'))).toBeLessThan(rows.findIndex((r) => r.includes('任务 新')));
  });

  it('可以按负责人搜索', () => {
    render(list([make('a'), make('b', { assignee_id: 'lead' })]));
    fireEvent.change(screen.getByLabelText('搜索任务'), { target: { value: '李娜' } });
    expect(order()).toEqual(['任务 a']);
  });
});

it('合起来会弄坏测试的任务显示“要同步主干”，时间线里列出失败用例', () => {
  const t = make('x', { status: 'SUCCEEDED', merge_result: { merged: false, breaks_main: { failed_tests: ['t::a'], output: '', at: '' } } });
  expect(displayStatus(t)).toBe('NEEDS_SYNC');
  const ev = { task_id: 'x', seq: 1, event_type: 'MERGE_BREAKS_MAIN', actor_id: 'lead', created_at: '2026-12-01T00:00:00Z', payload: { message: '会弄坏 1 个测试', failed_tests: ['t::a'] } } as TaskEvent;
  const item = buildThread(t, [ev], members).at(-1);
  expect(item?.kind === 'verify' && item.report).toMatchObject({ title: '没有合并：会弄坏 1 个测试', new_regressions: ['t::a'] });
});

it('过了截止日没合并才算逾期', () => {
  expect(isOverdue(make('a', { due_on: '2026-12-01' }), '2026-12-02')).toBe(true);
  expect(isOverdue(make('a', { due_on: '2026-12-02' }), '2026-12-02')).toBe(false);
  expect(isOverdue(make('a', { due_on: '2026-12-01', status: 'CANCELLED' }), '2026-12-02')).toBe(false);
});

it('页面出错时给出说明，换到别的页面后恢复', () => {
  const quiet = vi.spyOn(console, 'error').mockImplementation(() => {});
  const Bad = () => {
    throw new Error('炸了');
  };
  const { rerender } = render(<ErrorBoundary resetKey="a"><Bad /></ErrorBoundary>);
  expect(screen.getByRole('alert')).toHaveTextContent('这个页面出错了');
  expect(screen.getByText('炸了')).toBeInTheDocument();
  rerender(<ErrorBoundary resetKey="b"><p>正常</p></ErrorBoundary>);
  expect(screen.getByText('正常')).toBeInTheDocument();
  quiet.mockRestore();
});

describe('多人同时用、网络不好时', () => {
  const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200 });
  const project = { project_id: 'p', name: 'P', repo_path: '', default_branch: 'main', daily_token_budget: 1, tokens_used_today: 0, max_steps_per_task: 20 };
  let tasks: AgentTask[];
  let posts: string[];
  let detail: (id: string) => Promise<Response>;
  let overview: () => Promise<Response>;

  beforeEach(() => {
    window.history.replaceState(null, '', '/');
    posts = [];
    detail = async (id) => ok({ task: tasks.find((t) => t.task_id === id), events: [], approvals: [], spans: [] });
    overview = async () => ok({ project, members, tasks, approvals: [], memories: [], security_audits: [], approval_rules: [], tasks_total: tasks.length });
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const u = String(input);
      if (init?.method === 'POST') posts.push(u);
      if (u.includes('/auth/methods')) return ok({ password: true, sso: null });
      if (u.includes('/auth/me')) return ok({ user: { user_id: 'lina', username: 'lina', display_name: '李娜', is_admin: false }, projects: [{ project_id: 'p', name: 'P', role: 'developer' }] });
      if (u.includes('/overview')) return overview();
      if (u.includes('/notifications')) return ok({ items: [], unread: 0 });
      if (u.endsWith('/messages')) return ok({ mode: 'sync', event: { seq: 9, event_type: 'USER_MESSAGE', payload: {}, actor_id: 'lina', created_at: '2026-12-01T00:00:00Z' } });
      const m = /\/tasks\/([^/?]+)\?/.exec(u);
      return m ? detail(m[1]) : ok({ items: [], bugs: [], plans: [], fix_for: null });
    }));
  });

  it('要同步主干的任务，发的话给原任务，不是另开一个新任务；连点两次只发一次', async () => {
    tasks = [make('a', { status: 'SUCCEEDED', merge_result: { merged: false, has_conflicts: true } })];
    render(<App />);
    const box = (await screen.findByLabelText('给 Agent 发消息', {}, { timeout: 5000 })) as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: '同步主干' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(box.value).toBe(''));
    expect(posts).toEqual(['/api/v1/tasks/a/messages']);
  });

  it('慢回来的旧任务详情不会顶掉现在看的任务', async () => {
    tasks = [make('a', { updated_at: '2026-12-03T00:00:00Z', status: 'FAILED', error_message: 'x' }), make('b', { status: 'CANCELLED' })];
    let release = () => {};
    const event = (id: string) => [{ task_id: id, seq: 1, event_type: 'AGENT_MESSAGE', actor_id: 'MainAgent', payload: { text: `来自 ${id}` }, created_at: '2026-12-01T00:00:00Z' }];
    detail = async (id) => {
      if (id === 'a') await new Promise<void>((r) => (release = r));
      return ok({ task: tasks.find((t) => t.task_id === id), events: event(id), approvals: [], spans: [] });
    };
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: /任务 b/ }, { timeout: 5000 }));
    expect(await screen.findByText('来自 b')).toBeInTheDocument();
    release();
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.getByText('来自 b')).toBeInTheDocument();
  });

  it('链接里的任务打不开时停在说明，不会悄悄换成别的任务', async () => {
    tasks = [make('a')];
    window.history.replaceState(null, '', '/?p=p&task=nope');
    detail = async () => new Response(JSON.stringify({ detail: '任务不存在' }), { status: 404 });
    render(<App />);
    expect(await screen.findByText('打不开这个任务', {}, { timeout: 5000 })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: '任务 a' })).toBeNull();
  });

  it('断网后提示内容可能过时，并且不冒英文', async () => {
    tasks = [make('a', { status: 'CANCELLED' })];
    render(<App />);
    await screen.findByRole('heading', { name: '任务 a' }, { timeout: 5000 });
    overview = async () => {
      throw new TypeError('Failed to fetch');
    };
    document.dispatchEvent(new Event('visibilitychange'));
    expect(await screen.findByText(/连不上服务，正在重试/)).toBeInTheDocument();
    expect(document.body.textContent).not.toContain('Failed to fetch');
  });
});
