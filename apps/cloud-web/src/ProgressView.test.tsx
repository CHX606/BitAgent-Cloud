import { act, fireEvent, render, screen, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { ProgressView, blockerText, waited } from './ProgressView';
import type { Blocker, ProjectProgress } from './progressApi';
import type { MemberItem } from './types';

const members = ['李娜', '王磊', '赵敏', '孙浩'].map((n, i) => ({
  project_id: 'p', user_id: `u${i}`, username: `u${i}`, display_name: n, role: 'maintainer',
})) as MemberItem[];

const ago = (hours: number) => new Date(Date.now() - hours * 3_600_000).toISOString();
const blocker = (over: Partial<Blocker> = {}): Blocker => ({
  task_id: 't1', title: '结算接口', kind: 'approval', waiting_on: ['u1'], since: ago(49), detail: '', ...over,
});
const empty = (): ProjectProgress => ({
  today: '2026-12-21',
  summary: { open_tasks: 0, merged_this_week: 0, overdue: 0, blocked: 0, pending_review: 0, open_bugs: 0, bugs_by_severity: { blocker: 0, major: 0, normal: 0, minor: 0 } },
  requirements: [], others: null, members: [], bugs: [],
});
const group = { requirement_id: 'r1', title: '优惠券', priority: 1, due_on: '2026-12-20', total: 4, merged: 1, percent: 25, risk: 'overdue' as const, blockers: [blocker()], blocker_total: 3 };

let served: ProjectProgress;
let ok: boolean;
const fetchMock = vi.fn(async () => new Response(JSON.stringify(ok ? served : { detail: '服务器忙' }), { status: ok ? 200 : 500 }));
let hidden = false;

beforeEach(() => {
  served = empty();
  ok = true;
  hidden = false;
  fetchMock.mockClear();
  vi.stubGlobal('fetch', fetchMock);
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  Reflect.deleteProperty(document, 'hidden');
});

const show = () => {
  const p = { onOpenTask: vi.fn(), onOpenRequirements: vi.fn() };
  render(<ProgressView projectId="p" members={members} {...p} />);
  return p;
};

it('卡点说清等谁、因为什么、等了多久', () => {
  const text = (over: Partial<Blocker>) => blockerText(blocker(over), members);
  expect(text({})).toBe('等 王磊 审批');
  expect(text({ waiting_on: ['u0', 'u1', 'u2', 'u3'] })).toBe('等 李娜、王磊 等 4 人 审批');
  expect(text({ kind: 'not_started', waiting_on: ['u0'] })).toBe('李娜 还没开始');
  expect(text({ kind: 'waiting_dep', detail: '登录' })).toBe('等前置「登录」合并');
  expect(text({ kind: 'plan', waiting_on: [] })).toContain('没人能看方案');
  expect([waited(ago(0.5)), waited(ago(5.5)), waited(ago(49)), waited('')]).toEqual(['', '已 5 小时', '已 2 天', '']);
});

it('空项目引导去需求页', async () => {
  const p = show();
  fireEvent.click(await screen.findByRole('button', { name: '去写需求' }));
  expect(p.onOpenRequirements).toHaveBeenCalled();
});

it('显示需求进度、成员负载和缺陷，都能点进任务', async () => {
  served = {
    ...empty(),
    summary: { ...empty().summary, open_tasks: 7, overdue: 2, open_bugs: 1, bugs_by_severity: { blocker: 1, major: 0, normal: 0, minor: 0 } },
    requirements: [group, { ...group, requirement_id: 'r2', title: '早做完的', risk: 'done', percent: 100, merged: 4, blockers: [], blocker_total: 0 }],
    others: { ...group, requirement_id: '', title: '其他任务', due_on: '', risk: 'ok', blockers: [], blocker_total: 0 },
    members: [
      { user_id: 'u0', open_tasks: 3, to_review: 1, overdue: 2, active: true },
      { user_id: 'gone_dev', open_tasks: 1, to_review: 0, overdue: 0, active: false },
    ],
    bugs: [{
      bug_id: 'b1', project_id: 'p', task_id: 't8', task_title: '满减', fix_task_id: 't9', reporter_id: 'u2', title: '金额为负', detail: '', severity: 'blocker',
      fix_task: { task_id: 't9', title: '修', status: 'RUNNING', assignee_id: 'u0', merged: false, reverted: false },
      status: 'OPEN', reopen_count: 0, close_note: '', created_at: '', updated_at: '', closed_at: '', can_refix: false, can_close: false,
    }],
  };
  const p = show();
  expect(await screen.findByRole('progressbar', { name: '优惠券 的完成度' })).toHaveAttribute('aria-valuenow', '25');
  expect(screen.getByText('已逾期')).toBeInTheDocument();
  expect(screen.getByText('还有 2 个任务在等')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: /等 王磊 审批，已 2 天/ }));
  expect(p.onOpenTask).toHaveBeenLastCalledWith('t1');
  fireEvent.click(screen.getByRole('button', { name: /金额为负.*李娜 在修/ }));
  expect(p.onOpenTask).toHaveBeenLastCalledWith('t9');
  expect(within(screen.getByRole('row', { name: /李娜/ })).getAllByRole('cell').map((c) => c.textContent)).toEqual(['李娜', '3', '1', '2']);
  expect(screen.getByRole('row', { name: /已不在项目/ })).toBeInTheDocument();
  expect(screen.queryByText('早做完的')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '已完成的需求 1 个' }));
  expect(screen.getByText('早做完的')).toBeInTheDocument();
});

it('每 30 秒刷新，隐藏时不刷新，失败时保留上次的数据', async () => {
  vi.useFakeTimers();
  served = { ...empty(), requirements: [group] };
  show();
  await act(async () => vi.advanceTimersByTimeAsync(0));
  expect(screen.getByText('优惠券')).toBeInTheDocument();
  expect(fetchMock).toHaveBeenCalledTimes(1);
  await act(async () => vi.advanceTimersByTimeAsync(30_000));
  expect(fetchMock).toHaveBeenCalledTimes(2);
  hidden = true;
  await act(async () => vi.advanceTimersByTimeAsync(90_000));
  expect(fetchMock).toHaveBeenCalledTimes(2);
  hidden = false;
  ok = false;
  await act(async () => {
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(0);
  });
  expect(fetchMock).toHaveBeenCalledTimes(3);
  expect(screen.getByRole('alert')).toHaveTextContent('服务器忙');
  expect(screen.getByText('优惠券')).toBeInTheDocument();
});
