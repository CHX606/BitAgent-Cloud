import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { PlanCard } from './PlanCard';
import type { TaskPlan, TaskPlans } from './plansApi';
import type { AgentTask, MemberItem } from './types';

const members = [
  { project_id: 'p', user_id: 'alice', username: 'alice', display_name: '李娜', role: 'developer' },
  { project_id: 'p', user_id: 'bob', username: 'bob', display_name: '王博', role: 'maintainer' },
] as MemberItem[];

const task = (over: Partial<AgentTask> = {}) =>
  ({ task_id: 't1', creator_id: 'alice', assignee_id: 'alice', status: 'PLAN_REVIEW', version: 3, plan_first: 1, ...over }) as AgentTask;

const plan = (over: Partial<TaskPlan> = {}): TaskPlan => ({
  plan_id: 'plan_1',
  task_id: 't1',
  version: 1,
  content: '## 目标\n截断为 0\n- 改 `calc.py`\n<img src=x onerror=alert(1)>',
  status: 'PENDING',
  author_id: 'alice',
  reviewer_id: '',
  comment: '',
  created_at: new Date().toISOString(),
  decided_at: '',
  ...over,
});

let state: TaskPlans;
let postStatus = 200;
const calls: Array<{ url: string; method: string; body: unknown }> = [];
const gets = () => calls.filter((c) => c.method === 'GET').length;
const posts = () => calls.filter((c) => c.method === 'POST');

beforeEach(() => {
  calls.length = 0;
  postStatus = 200;
  state = { plans: [plan()], viewer: { can_review: true, can_close: true, reason: '' } };
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    calls.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const fail = method === 'POST' && postStatus !== 200;
    return new Response(JSON.stringify(fail ? { detail: '这版方案已经有人处理过了，请刷新页面' } : method === 'POST' ? {} : state), {
      status: fail ? postStatus : 200,
    });
  });
});
afterEach(() => vi.unstubAllGlobals());

const show = (t: AgentTask, viewerId = 'bob', onChanged = vi.fn()) => ({
  onChanged,
  ...render(<PlanCard task={t} members={members} viewerId={viewerId} canReview onChanged={onChanged} />),
});

describe('PlanCard', () => {
  it('没要求先出方案的任务：不显示，也不发请求', () => {
    const { container } = show(task({ plan_first: 0 }));
    expect(container).toBeEmptyDOMElement();
    expect(calls).toHaveLength(0);
  });

  it('正文按纯文本显示，同意时可以带补充意见', async () => {
    const { container, onChanged } = show(task());
    expect(await screen.findByRole('heading', { name: '目标' })).toBeInTheDocument();
    expect(screen.getByText('calc.py').tagName).toBe('CODE');
    expect(container.querySelector('img')).toBeNull();
    expect(screen.getByText('<img src=x onerror=alert(1)>')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '要求修改' })).toBeDisabled();

    fireEvent.change(screen.getByLabelText(/意见/), { target: { value: ' 零保持不变 ' } });
    expect(screen.getByRole('button', { name: '要求修改' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '同意，开始写代码' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(posts()).toEqual([
      { url: '/api/v1/plans/plan_1/decide', method: 'POST', body: { decision: 'APPROVED', comment: '零保持不变' } },
    ]);
  });

  it('要求修改；关闭任务要写原因', async () => {
    show(task());
    fireEvent.change(await screen.findByLabelText(/意见/), { target: { value: '补测试' } });
    fireEvent.click(screen.getByRole('button', { name: '要求修改' }));
    await waitFor(() => expect(posts()[0]?.body).toEqual({ decision: 'CHANGES', comment: '补测试' }));

    await waitFor(() => expect(screen.getByRole('button', { name: '关闭任务' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '关闭任务' }));
    expect(screen.getByRole('button', { name: '确认关闭任务' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText('关闭原因'), { target: { value: '不做了' } });
    fireEvent.click(screen.getByRole('button', { name: '确认关闭任务' }));
    await waitFor(() => expect(posts()[1]).toMatchObject({ url: '/api/v1/tasks/t1/plan/close', body: { reason: '不做了' } }));
  });

  it('不能审的人看到原因，没有按钮', async () => {
    state.viewer = { can_review: false, can_close: false, reason: '不能审批自己负责的任务' };
    show(task(), 'alice');
    expect(await screen.findByText(/不能审批自己负责的任务。有意见直接在下面发消息/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '同意，开始写代码' })).toBeNull();
    expect(screen.queryByRole('button', { name: '关闭任务' })).toBeNull();
  });

  it('被别人抢先处理：说明原因并拉最新的', async () => {
    postStatus = 409;
    show(task());
    const approve = await screen.findByRole('button', { name: '同意，开始写代码' });
    state = { plans: [plan({ status: 'APPROVED', reviewer_id: 'bob' })], viewer: { can_review: false, can_close: false, reason: '' } };
    fireEvent.click(approve);
    expect(await screen.findByRole('alert')).toHaveTextContent('已经有人处理过了');
    await waitFor(() => expect(screen.queryByRole('button', { name: '同意，开始写代码' })).toBeNull());
  });

  it('可以翻看旧版本；状态变化时重新拉取，已同意的默认收起', async () => {
    state.plans = [plan({ content: '旧写法', status: 'CHANGES', reviewer_id: 'bob', comment: '太粗' }), plan({ plan_id: 'plan_2', version: 2, content: '新写法' })];
    const { rerender } = show(task());
    expect(await screen.findByText('新写法')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '上一版' }));
    expect(screen.getByText('旧写法')).toBeInTheDocument();
    expect(screen.getByText('王博：太粗')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '同意，开始写代码' })).toBeNull(); // 旧版本不能审

    const before = gets();
    state = { plans: [state.plans[0], { ...state.plans[1], status: 'APPROVED' }], viewer: { can_review: false, can_close: false, reason: '' } };
    rerender(<PlanCard task={task({ status: 'RUNNING', version: 4 })} members={members} viewerId="bob" canReview />);
    expect(await screen.findByText('已同意')).toBeInTheDocument();
    expect(gets()).toBe(before + 1);
    expect(screen.queryByText('新写法')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '技术方案' }));
    expect(screen.getByText('新写法')).toBeInTheDocument();
  });

  it('加载失败可以重试', async () => {
    vi.stubGlobal('fetch', async () => new Response(JSON.stringify({ detail: '服务出错' }), { status: 500 }));
    show(task());
    expect(await screen.findByText(/方案没加载出来：服务出错/)).toBeInTheDocument();
    vi.stubGlobal('fetch', async () => new Response(JSON.stringify(state), { status: 200 }));
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    expect(await screen.findByRole('heading', { name: '目标' })).toBeInTheDocument();
  });
});

it('写了一半的意见：别人先审、出了新一版也还在', async () => {
  state = { plans: [plan({ content: '旧写法' })], viewer: { can_review: true, can_close: true, reason: '' } };
  const { rerender } = show(task());
  fireEvent.change(await screen.findByLabelText(/^意见/), { target: { value: '要考虑并发' } });
  state = { ...state, plans: [plan({ content: '旧写法', status: 'CHANGES', reviewer_id: 'bob', comment: '太粗' }), plan({ plan_id: 'plan_2', version: 2, content: '新写法' })] };
  rerender(<PlanCard task={task({ version: 9 })} members={members} viewerId="bob" canReview />);
  await screen.findByText('新写法');
  expect(screen.getByLabelText(/^意见/)).toHaveValue('要考虑并发');
});
