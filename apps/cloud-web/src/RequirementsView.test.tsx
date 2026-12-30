import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { RequirementsView } from './RequirementsView';
import type { PlanItem, Requirement } from './requirementsApi';
import type { MemberItem } from './types';

const person = (user_id: string, role: MemberItem['role'], display_name: string): MemberItem => ({
  project_id: 'p1',
  user_id,
  username: user_id,
  display_name,
  role,
});
const members = [
  person('pm', 'viewer', '小产'),
  person('lead', 'maintainer', '老周'),
  person('dev', 'developer', '小李'),
];

const item = (key: string, patch: Partial<PlanItem> = {}): PlanItem => ({
  key,
  title: `任务${key}`,
  goal: `做完${key}并通过测试`,
  assignee_id: 'dev',
  priority: 2,
  due_on: '',
  depends_on: [],
  plan_first: false,
  reason: '',
  ...patch,
});

const requirement = (patch: Partial<Requirement> = {}): Requirement => ({
  requirement_id: 'req_1',
  project_id: 'p1',
  title: '支持优惠券',
  body: '背景：客服手工改价',
  status: 'DRAFT',
  author_id: 'pm',
  reviewer_id: '',
  priority: 2,
  due_on: '',
  planning: false,
  error: '',
  reject_reason: '',
  items: [],
  comments: [],
  tasks: [],
  progress: { total: 0, merged: 0 },
  version: 1,
  created_at: '2026-12-20T00:00:00Z',
  updated_at: '2026-12-20T00:00:00Z',
  ...patch,
});

/** 假后端：db 是当前数据，handlers 按“方法 路径”改数据并返回；没写的请求一律报错 */
function backend(db: Requirement[], handlers: Record<string, (body: Record<string, unknown>) => Requirement | { status: number; detail: string }> = {}) {
  const calls: Array<{ key: string; body: Record<string, unknown> }> = [];
  global.fetch = vi.fn(async (url: string, init?: RequestInit) => {
    const key = `${init?.method ?? 'GET'} ${url}`;
    if (key === 'GET /api/v1/projects/p1/requirements') return { ok: true, json: async () => ({ requirements: [...db] }) };
    const body = init?.body ? JSON.parse(String(init.body)) : {};
    calls.push({ key, body });
    const r = handlers[key](body);
    if ('detail' in r) return { ok: false, status: r.status, statusText: '', json: async () => ({ detail: r.detail }) };
    const i = db.findIndex((x) => x.requirement_id === r.requirement_id);
    if (i >= 0) db[i] = r;
    else db.unshift(r);
    return { ok: true, json: async () => ({ requirement: r }) };
  }) as unknown as typeof fetch;
  return calls;
}

function show(viewerId: string) {
  const props = { notify: vi.fn(), onChanged: vi.fn(), onOpenTask: vi.fn() };
  render(
    <RequirementsView projectId="p1" members={members} viewerId={viewerId} canReview={viewerId === 'lead'} tasks={[]} {...props} />
  );
  return props;
}
const openFirst = async () => fireEvent.click(await screen.findByRole('button', { name: /支持优惠券/ }));

const ONE = '/api/v1/requirements/req_1';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

beforeEach(() => localStorage.clear());

describe('需求', () => {
  it('列表显示状态和进度，已派发的能点进任务', async () => {
    backend([
      requirement({
        status: 'DISPATCHED',
        due_on: '2027-01-31',
        progress: { total: 8, merged: 5 },
        tasks: [
          { task_id: 'task_a', title: '加券表', status: 'SUCCEEDED', assignee_id: 'dev', priority: 2, due_on: '', merged: true, reverted: false },
        ],
      }),
      requirement({ requirement_id: 'req_2', title: '还在讨论的' }),
    ]);
    const { onOpenTask } = show('dev');
    expect(await screen.findByText('5/8 已合并')).toBeInTheDocument();
    // 等人处理的排在前面
    const rows = screen.getAllByRole('listitem');
    expect(rows[0]).toHaveTextContent('还在讨论的');
    expect(rows[1]).toHaveTextContent('截止 2027-01-31');
    await openFirst();
    expect(screen.queryByText('AI 拆任务')).not.toBeInTheDocument();
    expect(screen.getByText('已合并')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /加券表/ }));
    expect(onOpenTask).toHaveBeenCalledWith('task_a');
  });

  it('只读成员能提需求、评论、改自己的，看不到拆解和派发按钮', async () => {
    const db: Requirement[] = [];
    const calls = backend(db, {
      'POST /api/v1/projects/p1/requirements': (b) => requirement({ title: String(b.title), body: String(b.body) }),
      [`POST ${ONE}/comments`]: (b) => ({
        ...db[0],
        comments: [{ comment_id: 'c1', author_id: 'pm', body: String(b.body), created_at: '2026-12-20T00:00:00Z' }],
      }),
      [`PATCH ${ONE}`]: (b) => ({ ...db[0], title: String(b.title), version: 2 }),
    });
    const { onChanged } = show('pm');
    expect(await screen.findByText('还没有需求')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '提需求' }));
    expect(screen.getByText(/背景（为什么要做）、要什么、怎样算完成/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('标题'), { target: { value: ' 支持优惠券 ' } });
    fireEvent.change(screen.getByLabelText('内容'), { target: { value: '背景：客服手工改价' } });
    fireEvent.click(screen.getByRole('button', { name: '提交评审' }));

    // 提交后直接进到这个需求
    expect(await screen.findByRole('heading', { name: '支持优惠券' })).toBeInTheDocument();
    expect(calls[0].body).toEqual({ title: '支持优惠券', body: '背景：客服手工改价', priority: 2, due_on: '' });
    expect(onChanged).toHaveBeenCalled();
    for (const name of ['AI 拆任务', '自己加任务', '不做这个需求']) expect(screen.queryByText(name)).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/说说你的看法/), { target: { value: '券能叠加吗' } });
    fireEvent.click(screen.getByRole('button', { name: '发表' }));
    expect(await screen.findByText('券能叠加吗', { selector: 'p' })).toBeInTheDocument();
    expect(screen.getByLabelText(/说说你的看法/)).toHaveValue('');

    fireEvent.click(screen.getByRole('button', { name: '修改需求' }));
    fireEvent.change(screen.getByLabelText('标题'), { target: { value: '支持满减券' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    expect(await screen.findByRole('heading', { name: '支持满减券' })).toBeInTheDocument();
    expect(calls[2].body.expected_version).toBe(1);
  });

  it('AI 拆解时自动轮询，拆好后能改、能派发', async () => {
    const db = [requirement()];
    const calls = backend(db, {
      [`POST ${ONE}/plan`]: () => ({ ...db[0], planning: true }),
      [`PUT ${ONE}/plan`]: (b) => ({ ...db[0], items: b.items as PlanItem[], version: 3 }),
      [`POST ${ONE}/dispatch`]: () => ({ ...db[0], status: 'DISPATCHED', version: 4, progress: { total: 2, merged: 0 } }),
    });
    const { onChanged } = show('lead');
    await openFirst();
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2)); // 打开时重新取过一次
    vi.useFakeTimers();
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'AI 拆任务' })));
    expect(screen.getByRole('status')).toHaveTextContent('正在处理');
    db[0] = requirement({
      status: 'PLANNED',
      version: 2,
      items: [item('T1', { assignee_id: 'gone', reason: '先做底座' }), item('T2', { depends_on: ['T1'] })],
    });
    await act(async () => vi.advanceTimersByTimeAsync(3100));
    vi.useRealTimers();

    // 负责人已经不在项目里：要重新选才能派
    expect(screen.getByText('AI 的理由：先做底座')).toBeInTheDocument();
    expect(screen.getByText('第 1 个任务还没定负责人')).toBeInTheDocument();
    const dispatchBtn = screen.getByRole('button', { name: '确认并派发' });
    expect(dispatchBtn).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: /^第 1 个任务的负责人/ }));
    const menu = screen.getByRole('menu');
    expect(within(menu).queryByText('小产')).not.toBeInTheDocument(); // 只读成员不能派
    fireEvent.click(within(menu).getByText('老周'));
    fireEvent.change(screen.getByLabelText('第 1 个任务的标题'), { target: { value: '先做底座' } });

    fireEvent.click(dispatchBtn);
    expect(screen.getByText(/派出 2 个任务给 2 个人/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '派出去' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    // 有改动时先保存，再用保存后的版本派发
    expect(calls.slice(1).map((c) => [c.key, c.body.expected_version])).toEqual([
      [`PUT ${ONE}/plan`, 2],
      [`POST ${ONE}/dispatch`, 3],
    ]);
    expect((calls[1].body.items as PlanItem[])[0]).toMatchObject({ title: '先做底座', assignee_id: 'lead' });
    expect(screen.queryByRole('button', { name: '确认并派发' })).not.toBeInTheDocument();
  });

  it('手工加任务、设前置；删掉前置后引用一起去掉', async () => {
    const db = [requirement()];
    const calls = backend(db, { [`PUT ${ONE}/plan`]: (b) => ({ ...db[0], status: 'PLANNED', items: b.items as PlanItem[], version: 2 }) });
    show('lead');
    await openFirst();
    fireEvent.click(screen.getByRole('button', { name: '自己加任务' }));
    fireEvent.click(screen.getByRole('button', { name: '加一个任务' }));
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
    for (const n of [1, 2]) {
      fireEvent.change(screen.getByLabelText(`第 ${n} 个任务的标题`), { target: { value: `任务${n}` } });
      fireEvent.change(screen.getAllByLabelText('说明和验收标准')[n - 1], { target: { value: '做完并通过测试' } });
    }
    fireEvent.click(screen.getAllByRole('button', { name: '设置前置任务' })[1]);
    fireEvent.click(screen.getByLabelText('1. 任务1'));
    expect(screen.getByRole('button', { name: '等第 1 个做完' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '删除第 1 个任务' }));
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    await waitFor(() => expect(calls).toHaveLength(1));
    const sent = calls[0].body.items as PlanItem[];
    expect(sent.map((i) => [i.title, i.depends_on])).toEqual([['任务2', []]]);
  });

  it('正在改的时候被别人改过：不丢自己的修改，也不能盖掉别人的', async () => {
    const db = [requirement({ status: 'PLANNED', items: [item('T1')] })];
    backend(db, {
      [`PUT ${ONE}/plan`]: () => {
        db[0] = requirement({ status: 'PLANNED', version: 5, items: [item('T1', { title: '别人改的' })] });
        return { status: 409, detail: '需求刚被别人改过，请刷新后再操作' };
      },
    });
    const { notify } = show('lead');
    await openFirst();
    fireEvent.change(screen.getByLabelText('第 1 个任务的标题'), { target: { value: '我改的' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    expect(await screen.findByText(/又被别人改过/)).toBeInTheDocument();
    expect(notify).toHaveBeenCalledWith('需求刚被别人改过，请刷新后再操作', 'danger');
    expect(screen.getByLabelText('第 1 个任务的标题')).toHaveValue('我改的');
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '放弃我的修改，看最新的' }));
    expect(screen.getByLabelText('第 1 个任务的标题')).toHaveValue('别人改的');
  });

  it('不做要写原因；失败原因显示出来并能重试', async () => {
    const db = [requirement({ error: '拆解失败：模型太久没有回应' })];
    const calls = backend(db, {
      [`POST ${ONE}/reject`]: (b) => ({ ...db[0], status: 'REJECTED', error: '', reject_reason: String(b.reason), version: 2 }),
    });
    show('lead');
    await openFirst();
    expect(screen.getByRole('alert')).toHaveTextContent('模型太久没有回应');
    expect(screen.getByRole('button', { name: 'AI 拆任务' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '不做这个需求' }));
    const ok = screen.getByRole('button', { name: '确认不做' });
    expect(ok).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/为什么不做/), { target: { value: '这个季度不排' } });
    fireEvent.click(ok);
    expect(await screen.findByText('不做的原因：这个季度不排')).toBeInTheDocument();
    expect(calls[0].body).toEqual({ reason: '这个季度不排', expected_version: 1 });
    // 只有提出的人能改了重新提交
    expect(screen.queryByRole('button', { name: '修改后重新提交' })).not.toBeInTheDocument();
  });
});
