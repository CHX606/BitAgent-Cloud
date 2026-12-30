import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { ChangesPanel } from './ChangesPanel';
import type { AgentTask, MemberItem, PatchApproval } from './types';

const members = [{ project_id: 'p', user_id: 'bob', username: 'bob', display_name: '鲍勃', role: 'maintainer' }] as MemberItem[];
const approval = {
  approval_id: 'v1', task_id: 't1', project_id: 'p', proposer_id: 'alice', summary: '说明', status: 'APPROVED', reviewer_id: 'bob',
  review_comment: '', version: 2, created_at: '2026-12-02T00:00:00Z', file_diffs: [],
} as PatchApproval;

let replies: Array<{ status: number; body: unknown }> = [];
const sent: Array<Record<string, unknown>> = [];
const notify = vi.fn();
const onChanged = vi.fn();

beforeEach(() => {
  replies = [];
  sent.length = 0;
  notify.mockClear();
  onChanged.mockClear();
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (!String(input).endsWith('/revert')) return new Response(JSON.stringify({ items: [], can_write: true }), { status: 200 });
    sent.push(JSON.parse(String(init?.body)));
    const r = replies.shift()!;
    return new Response(JSON.stringify(r.body), { status: r.status });
  }));
});

async function show(over: { canReview?: boolean; merge?: Record<string, unknown> } = {}) {
  const task = {
    task_id: 't1', project_id: 'p', creator_id: 'alice', title: '修复截断', status: 'SUCCEEDED',
    merge_result: { merged: true, merged_commit: 'abcdef1234567', ...over.merge },
  } as unknown as AgentTask;
  render(
    <ChangesPanel
      task={task} approvals={[approval]} spans={[]} members={members} canReview={over.canReview ?? true} busy={null} viewerId="bob"
      onDecide={() => {}} onMerge={() => {}} onRollback={() => {}} tab="changes" onTab={() => {}} sourceRepo="https://git.example/x.git"
      onPush={async () => null} notify={notify} onChanged={onChanged}
    />
  );
  await act(async () => {}); // 等意见列表取完
}

function openForm() {
  fireEvent.click(screen.getByRole('button', { name: '撤回这次合并' }));
  expect(screen.getByRole('button', { name: '确认撤回' })).toBeDisabled();
  fireEvent.change(screen.getByLabelText(/撤回原因/), { target: { value: '金额算错' } });
}

describe('合并后撤回', () => {
  it('写了原因才能撤；成功后提示并刷新', async () => {
    replies = [{ status: 200, body: { task: {}, reverted: {} } }];
    await show();
    openForm();
    fireEvent.click(screen.getByRole('button', { name: '确认撤回' }));
    expect(screen.getByRole('status')).toHaveTextContent('跑测试');
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(sent).toEqual([{ reason: '金额算错', force: false }]);
    expect(notify).toHaveBeenCalledWith(expect.stringContaining('已从主干撤回'));
  });

  it('测试会失败时列出用例，可以仍要撤回', async () => {
    replies = [
      { status: 409, body: { detail: { code: 'tests_failed', message: '撤回后有 1 个原来能过的测试会失败', failed_tests: ['tests/t.py::test_neg'], output: 'assert -3 == 0' } } },
      { status: 200, body: { task: {}, reverted: {} } },
    ];
    await show();
    openForm();
    fireEvent.click(screen.getByRole('button', { name: '确认撤回' }));
    expect(await screen.findByText('tests/t.py::test_neg')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('没有撤回，主干没变');
    fireEvent.click(screen.getByRole('button', { name: '仍要撤回' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(sent[1]).toEqual({ reason: '金额算错', force: true });
  });

  it('测试跑不起来也能选择仍要撤回；冲突时不能强行撤', async () => {
    replies = [
      { status: 409, body: { detail: { code: 'tests_unavailable', message: '没能跑测试确认撤回是否安全：Docker 没有运行' } } },
      { status: 409, body: { detail: { code: 'conflict', message: '后来的改动动过同样的地方', files: ['src/a.py'] } } },
    ];
    await show();
    openForm();
    fireEvent.click(screen.getByRole('button', { name: '确认撤回' }));
    fireEvent.click(await screen.findByRole('button', { name: '仍要撤回' }));
    expect(await screen.findByText('src/a.py')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '仍要撤回' })).not.toBeInTheDocument();
    expect(screen.getByLabelText(/撤回原因/)).toHaveValue('金额算错');
  });

  it('普通错误直接显示文字', async () => {
    replies = [{ status: 400, body: { detail: '主干上已经没有这个任务的改动了，不用撤回' } }];
    await show();
    openForm();
    fireEvent.click(screen.getByRole('button', { name: '确认撤回' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('不用撤回');
  });

  it('撤回后显示谁、为什么，不再出现推到原仓库；推过的话提醒自己处理', async () => {
    await show({ merge: { reverted: { commit: '1234567abc', by: 'bob', reason: '金额算错', at: new Date().toISOString(), pushed_branch: 'bitagent/t1' } } });
    expect(screen.getByText(/鲍勃/, { selector: '.rv-reverted p' })).toHaveTextContent('刚刚撤回了这次合并');
    expect(screen.getByText('原因：金额算错')).toBeInTheDocument();
    expect(screen.getByText('bitagent/t1')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /推到原仓库/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '撤回这次合并' })).not.toBeInTheDocument();
  });

  it('没有合并权限的人看不到撤回入口', async () => {
    await show({ canReview: false });
    expect(screen.getByText(/已合并/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '撤回这次合并' })).not.toBeInTheDocument();
  });
});
