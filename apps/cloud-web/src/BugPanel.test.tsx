import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { BugPanel } from './BugPanel';
import type { Bug } from './bugsApi';
import type { AgentTask, MemberItem } from './types';

const task = (over: Partial<AgentTask> = {}) =>
  ({
    task_id: 't1', project_id: 'p', creator_id: 'bob', assignee_id: 'alice', title: '优惠券封顶', status: 'SUCCEEDED', kind: 'task',
    merge_result: { merged: true }, updated_at: '2026-12-01T00:00:00Z', created_at: '2026-12-01T00:00:00Z', ...over,
  }) as AgentTask;

const members = [
  { project_id: 'p', user_id: 'alice', username: 'alice', display_name: '李娜', role: 'developer' },
  { project_id: 'p', user_id: 'erin', username: 'erin', display_name: '王磊', role: 'developer' },
] as MemberItem[];

const bug = (over: Partial<Bug> = {}): Bug => ({
  bug_id: 'b1', project_id: 'p', task_id: 't1', task_title: '优惠券封顶', fix_task_id: 't2',
  fix_task: { task_id: 't2', title: '修复缺陷：金额为负', status: 'ASSIGNED', assignee_id: 'alice', merged: false, reverted: false },
  reporter_id: 'erin', title: '金额为负', detail: '显示 -100，应为 0', severity: 'major', status: 'OPEN', reopen_count: 0,
  close_note: '', created_at: new Date().toISOString(), updated_at: '', closed_at: '', can_refix: false, can_close: false, can_manage: true, ...over,
});

let served: { bugs: Bug[]; fix_for: Bug | null };
let calls: Array<{ url: string; method: string; body: unknown }>;
let reply: { status: number; body: unknown } | null;

beforeEach(() => {
  served = { bugs: [], fix_for: null };
  calls = [];
  reply = null;
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    calls.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    if (method === 'POST' && reply) return new Response(JSON.stringify(reply.body), { status: reply.status });
    return new Response(JSON.stringify(method === 'GET' ? served : { bug: bug() }), { status: 200 });
  }));
});
afterEach(() => vi.unstubAllGlobals());

const show = (t: AgentTask, props: Partial<Parameters<typeof BugPanel>[0]> = {}) =>
  render(<BugPanel task={t} members={members} viewerId="erin" canWrite {...props} />);
const posts = () => calls.filter((c) => c.method === 'POST');

it('没合并、已撤回的普通任务不显示也不发请求', () => {
  for (const t of [task({ status: 'WAITING_APPROVAL', merge_result: {} }), task({ merge_result: { merged: true, reverted: { commit: '', by: '', reason: '', at: '' } } })]) {
    const { container, unmount } = show(t);
    expect(container).toBeEmptyDOMElement();
    unmount();
  }
  expect(calls).toHaveLength(0);
});

it('提缺陷：填完才能提交，提交后刷新列表', async () => {
  const onChanged = vi.fn();
  show(task(), { onChanged });
  fireEvent.click(await screen.findByRole('button', { name: '提缺陷' }));
  const submit = screen.getByRole('button', { name: '提交并派修' });
  fireEvent.change(screen.getByLabelText('标题'), { target: { value: '金额为负' } });
  fireEvent.change(screen.getByLabelText('现象和复现步骤'), { target: { value: '满 100 减 200' } });
  expect(submit).toBeDisabled();
  fireEvent.change(screen.getByLabelText('期望结果'), { target: { value: '显示 0' } });
  fireEvent.click(screen.getByRole('button', { name: '严重程度：一般' }));
  fireEvent.click(screen.getByRole('menuitemradio', { name: '阻塞' }));
  served.bugs = [bug()];
  fireEvent.click(submit);
  expect(await screen.findByText('金额为负')).toBeInTheDocument();
  expect(posts()).toEqual([
    { url: '/api/v1/tasks/t1/bugs', method: 'POST', body: { title: '金额为负', detail: '现象和复现步骤：\n满 100 减 200\n\n期望结果：\n显示 0', severity: 'blocker' } },
  ]);
  expect(onChanged).toHaveBeenCalled();
  expect(screen.queryByLabelText('标题')).not.toBeInTheDocument();
});

it('提交失败保留填过的内容', async () => {
  reply = { status: 409, body: { detail: '这个任务上已经有同名的缺陷，还没关闭' } };
  show(task());
  fireEvent.click(await screen.findByRole('button', { name: '提缺陷' }));
  fireEvent.change(screen.getByLabelText('标题'), { target: { value: '金额为负' } });
  fireEvent.change(screen.getByLabelText('现象和复现步骤'), { target: { value: '满减' } });
  fireEvent.change(screen.getByLabelText('期望结果'), { target: { value: '0' } });
  fireEvent.click(screen.getByRole('button', { name: '提交并派修' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('同名的缺陷');
  expect(screen.getByLabelText('标题')).toHaveValue('金额为负');
  expect(screen.getByRole('button', { name: '提交并派修' })).toBeEnabled();
});

it('验证不通过必须写明问题，链接能打开修复任务', async () => {
  served.bugs = [bug({ status: 'TO_VERIFY', reopen_count: 1 })];
  const onOpenTask = vi.fn();
  show(task(), { onOpenTask });
  fireEvent.click(await screen.findByRole('button', { name: '修复缺陷：金额为负' }));
  expect(onOpenTask).toHaveBeenCalledWith('t2');
  expect(screen.getByText(/王磊 提于/)).toHaveTextContent('重新打开过 1 次');
  fireEvent.click(screen.getByRole('button', { name: '还有问题' }));
  expect(screen.getByRole('button', { name: '重新派修' })).toBeDisabled();
  fireEvent.change(screen.getByLabelText('还有什么问题'), { target: { value: '叠加时还是负数' } });
  fireEvent.click(screen.getByRole('button', { name: '重新派修' }));
  await waitFor(() => expect(posts()[0]).toMatchObject({ url: '/api/v1/bugs/b1/verify', body: { passed: false, note: '叠加时还是负数' } }));
});

it('别人已经处理过：报错并刷新成最新状态', async () => {
  served.bugs = [bug({ status: 'TO_VERIFY' })];
  show(task());
  fireEvent.click(await screen.findByRole('button', { name: '验证通过' }));
  reply = { status: 409, body: { detail: '缺陷已经关闭' } };
  served.bugs = [bug({ status: 'CLOSED', close_note: '测过了' })];
  fireEvent.click(screen.getByRole('button', { name: '确认通过并关闭' }));
  expect(await screen.findByText('关闭说明：测过了')).toBeInTheDocument();
  expect(screen.getByRole('alert')).toHaveTextContent('缺陷已经关闭');
  expect(screen.queryByRole('button', { name: '确认通过并关闭' })).not.toBeInTheDocument();
});

it('修复任务没了：可以重新派修或不修', async () => {
  served.bugs = [bug({ can_refix: true, can_close: true, fix_task: { ...bug().fix_task!, status: 'CANCELLED' } })];
  show(task());
  expect(await screen.findByRole('button', { name: '重新派修' })).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '不修了' }));
  fireEvent.change(screen.getByLabelText('为什么不修'), { target: { value: '活动下线' } });
  fireEvent.click(screen.getByRole('button', { name: '确认不修，关闭' }));
  await waitFor(() => expect(posts()[0]).toMatchObject({ url: '/api/v1/bugs/b1/close', body: { note: '活动下线' } }));
});

it('修复任务上显示它要修的缺陷和原任务，不能在这里提缺陷', async () => {
  served.fix_for = bug();
  const onOpenTask = vi.fn();
  show(task({ task_id: 't2', kind: 'bug', status: 'ASSIGNED', merge_result: {} }), { onOpenTask });
  fireEvent.click(await screen.findByRole('button', { name: '优惠券封顶' }));
  expect(onOpenTask).toHaveBeenCalledWith('t1');
  expect(screen.queryByText(/修复任务：/)).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '提缺陷' })).not.toBeInTheDocument();
});

it('只读成员只能看；没有缺陷时什么都不显示', async () => {
  served.bugs = [bug({ status: 'TO_VERIFY', can_manage: false })];
  const { unmount } = show(task(), { canWrite: false });
  expect(await screen.findByText('金额为负')).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /提缺陷|验证通过|还有问题/ })).not.toBeInTheDocument();
  unmount();
  served.bugs = [];
  const { container } = show(task(), { canWrite: false });
  await act(async () => {});
  expect(container).toBeEmptyDOMElement();
});

it('缺陷写到一半切走再回来，写的还在；点取消才清掉', async () => {
  const first = show(task());
  fireEvent.click(await screen.findByRole('button', { name: '提缺陷' }));
  fireEvent.change(screen.getByLabelText('标题'), { target: { value: '导出乱码' } });
  first.unmount();
  const second = show(task());
  fireEvent.click(await screen.findByRole('button', { name: '提缺陷' }));
  expect(screen.getByLabelText('标题')).toHaveValue('导出乱码');
  fireEvent.click(screen.getByRole('button', { name: '取消' }));
  second.unmount();
  show(task());
  fireEvent.click(await screen.findByRole('button', { name: '提缺陷' }));
  expect(screen.getByLabelText('标题')).toHaveValue('');
});
