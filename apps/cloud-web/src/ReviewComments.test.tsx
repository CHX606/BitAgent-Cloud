import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { useState } from 'react';
import { ChangesPanel } from './ChangesPanel';
import { buildFeedback, MESSAGE_LIMIT, type ReviewComment } from './reviewApi';
import type { AgentTask, MemberItem, PatchApproval } from './types';
import { FileDiff, parseUnifiedDiff } from './ui';

const task = {
  task_id: 't1', project_id: 'p', creator_id: 'alice_dev', assignee_id: 'alice_dev', title: '修复截断', status: 'WAITING_APPROVAL',
  merge_result: {}, tokens_used: 0, token_budget: 1, steps_used: 0, max_steps: 1,
} as unknown as AgentTask;
const members = [
  { project_id: 'p', user_id: 'bob', username: 'bob', display_name: '鲍勃', role: 'maintainer' },
  { project_id: 'p', user_id: 'erin', username: 'erin', display_name: '艾琳', role: 'maintainer' },
] as MemberItem[];
const version = (id: string, status: string): PatchApproval => ({
  approval_id: id, task_id: 't1', project_id: 'p', proposer_id: 'alice_dev', summary: '说明', status, reviewer_id: null,
  review_comment: '', version: 1, created_at: '2026-12-02T00:00:00Z',
  file_diffs: [{ path: 'src/a.py', is_new: false, added_lines: 1, removed_lines: 1, unified_diff: '--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n keep\n-old line\n+new line\n' }],
});
const comment = (over: Partial<ReviewComment> = {}): ReviewComment => ({
  comment_id: 'rc1', approval_id: 'v2', task_id: 't1', path: 'src/a.py', line: 2, side: 'new', line_text: 'new line',
  body: '这里要判空', author_id: 'erin', resolved_at: '', resolved_by: '', created_at: new Date().toISOString(), ...over,
});

let items: ReviewComment[] = [];
let canWrite = true;
let failAdd = '';
const calls: Array<{ url: string; method: string; body: Record<string, unknown> }> = [];

beforeEach(() => {
  items = [];
  canWrite = true;
  failAdd = '';
  calls.length = 0;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    const body = init?.body ? JSON.parse(String(init.body)) : {};
    if (method !== 'GET') calls.push({ url, method, body });
    const json = (d: unknown, status = 200) => new Response(JSON.stringify(d), { status });
    if (method === 'POST' && url.endsWith('/comments')) {
      if (failAdd) return json({ detail: failAdd }, 409);
      const made = comment({ comment_id: `rc${items.length + 10}`, author_id: 'bob', ...body });
      items = [...items, made];
      return json(made);
    }
    if (url.endsWith('/resolve')) {
      items = items.map((c) => (url.includes(c.comment_id) ? { ...c, resolved_at: body.resolved ? 'now' : '', resolved_by: body.resolved ? 'bob' : '' } : c));
      return json(items[0]);
    }
    if (method === 'DELETE') {
      items = items.filter((c) => !url.endsWith(c.comment_id));
      return json({ deleted: 'x' });
    }
    return json({ items, can_write: canWrite });
  }));
});

function Panel({ approvals = [version('v2', 'PENDING')], onRequestChanges = async () => true }: {
  approvals?: PatchApproval[];
  onRequestChanges?: (t: string) => Promise<boolean>;
}) {
  const [tab, setTab] = useState<'changes' | 'usage'>('changes');
  return (
    <ChangesPanel
      task={task} approvals={approvals} spans={[]} members={members} canReview busy={null} viewerId="bob"
      onDecide={() => {}} onMerge={() => {}} onRollback={() => {}} tab={tab} onTab={setTab} onRequestChanges={onRequestChanges}
    />
  );
}

describe('逐行评审意见', () => {
  it('点行号写意见，保存后显示在这一行下面；自己的可以删', async () => {
    render(<Panel />);
    fireEvent.click(await screen.findByRole('button', { name: '给删掉的第 2 行写意见' }));
    const box = screen.getByLabelText('对删掉的第 2 行的意见');
    expect(box).toHaveFocus();
    expect(screen.getByRole('button', { name: '添加意见' })).toBeDisabled();
    fireEvent.change(box, { target: { value: '为什么删' } });
    fireEvent.click(screen.getByRole('button', { name: '添加意见' }));
    await waitFor(() => expect(screen.queryByLabelText('对删掉的第 2 行的意见')).not.toBeInTheDocument());
    expect(calls[0]).toMatchObject({ url: '/api/v1/approvals/v2/comments', body: { path: 'src/a.py', line: 2, side: 'old', body: '为什么删' } });
    expect(screen.getByRole('button', { name: '给删掉的第 2 行写意见' })).toHaveFocus(); // 键盘用户回到原来的行
    const row = screen.getByText('old line').closest('.dl')!;
    expect(row.nextElementSibling).toHaveTextContent('为什么删');

    fireEvent.click(screen.getByRole('button', { name: '删除' }));
    fireEvent.click(screen.getByRole('button', { name: '确认删除' }));
    await waitFor(() => expect(screen.queryByText('为什么删')).not.toBeInTheDocument());
  });

  it('保存失败时写好的字还在', async () => {
    failAdd = '这一版已经不在待审批了';
    render(<Panel />);
    fireEvent.click(await screen.findByRole('button', { name: '给第 1 行写意见' }));
    fireEvent.change(screen.getByLabelText('对第 1 行的意见'), { target: { value: '写了很久' } });
    fireEvent.click(screen.getByRole('button', { name: '添加意见' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('已经不在待审批');
    expect(screen.getByLabelText('对第 1 行的意见')).toHaveValue('写了很久');
  });

  it('上下方向键在行号之间移动，一个文件只占一次 Tab', async () => {
    render(<Panel />);
    const first = await screen.findByRole('button', { name: '给第 1 行写意见' });
    const second = screen.getByRole('button', { name: '给删掉的第 2 行写意见' });
    expect(first).toHaveAttribute('tabindex', '0');
    expect(second).toHaveAttribute('tabindex', '-1');
    first.focus();
    fireEvent.keyDown(first, { key: 'ArrowDown' });
    expect(second).toHaveFocus();
    fireEvent.keyDown(second, { key: 'ArrowUp' });
    expect(first).toHaveFocus();
  });

  it('没有权限时只能看；旧版本能看当时的意见但不能加', async () => {
    canWrite = false;
    items = [comment()];
    const { unmount } = render(<Panel />);
    expect(await screen.findByText('这里要判空')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /写意见/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '标为已解决' })).not.toBeInTheDocument();
    unmount();

    canWrite = true;
    items = [comment({ approval_id: 'v1', body: '第一版的意见' })];
    render(<Panel approvals={[version('v2', 'PENDING'), version('v1', 'SUPERSEDED')]} />);
    expect(await screen.findByText(/还有 1 条意见没解决（之前的版本 1 条）/)).toBeInTheDocument();
    expect(screen.queryByText('第一版的意见')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'v1' }));
    expect(screen.getByText('第一版的意见')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /写意见/ })).not.toBeInTheDocument();
  });

  it('还有未解决意见时批准按钮旁有提示但不拦；标为已解决后消失', async () => {
    items = [comment()];
    render(<Panel />);
    expect(await screen.findByText('还有 1 条意见没解决')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /批准/ })).toBeEnabled();
    expect(screen.queryByRole('button', { name: '删除' })).not.toBeInTheDocument(); // 别人写的不能删
    fireEvent.click(screen.getByRole('button', { name: '标为已解决' }));
    await waitFor(() => expect(screen.queryByText('还有 1 条意见没解决')).not.toBeInTheDocument());
    expect(screen.getByText(/鲍勃 标为已解决/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '取消已解决' }));
    expect(await screen.findByText('还有 1 条意见没解决')).toBeInTheDocument();
  });

  it('要求修改：自动带上未解决的行意见，不写总体意见也能发，发完意见还在', async () => {
    items = [comment(), comment({ comment_id: 'rc2', body: '已经解决的', resolved_at: 'x', resolved_by: 'bob' })];
    const sent: string[] = [];
    render(<Panel onRequestChanges={async (t) => { sent.push(t); return true; }} />);
    await screen.findByText('还有 1 条意见没解决');
    fireEvent.click(screen.getByRole('button', { name: /要求修改/ }));
    const list = screen.getByText('会一起发给 Agent 的 1 条行意见：').parentElement!;
    expect(within(list).getByText('src/a.py:2')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '发给 Agent 返工' }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toContain('src/a.py:2\n代码：new line\n意见：这里要判空');
    expect(sent[0]).not.toContain('已经解决的');
    await waitFor(() => expect(screen.queryByRole('button', { name: '发给 Agent 返工' })).not.toBeInTheDocument());
    expect(screen.getByText('这里要判空')).toBeInTheDocument();
  });

  it('发送失败时表单和总体意见保留', async () => {
    render(<Panel onRequestChanges={async () => false} />);
    fireEvent.click(screen.getByRole('button', { name: /要求修改/ }));
    expect(screen.getByRole('button', { name: '发给 Agent 返工' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/要 Agent 改什么/), { target: { value: '补测试' } });
    fireEvent.click(screen.getByRole('button', { name: '发给 Agent 返工' }));
    await act(async () => {});
    expect(screen.getByLabelText(/要 Agent 改什么/)).toHaveValue('补测试');
  });
});

describe('拼给 Agent 的文本', () => {
  it('超长时先截短代码，意见一条不少；还放不下就报出超了多少', () => {
    const many = Array.from({ length: 12 }, (_, i) => comment({ line: i + 1, line_text: 'x'.repeat(900), body: `意见${i}号` }));
    const r = buildFeedback(many, '总体上还行');
    expect(r.text.length).toBeLessThanOrEqual(MESSAGE_LIMIT);
    expect(r).toMatchObject({ shortened: true, over: 0 });
    many.forEach((c) => expect(r.text).toContain(c.body));
    expect(r.text).toContain('总体意见：\n总体上还行');

    const huge = buildFeedback(many.map((c) => ({ ...c, body: '长'.repeat(900) })), '');
    expect(huge.over).toBeGreaterThan(0);
    expect(huge.text.match(/长{900}/g)).toHaveLength(12);
    expect(buildFeedback([comment()], '')).toMatchObject({ shortened: false, over: 0 });
    expect(buildFeedback([], '  只有总体  ').text).toBe('只有总体');
  });

  it('意见太多放不下时不让发，并说明怎么办', async () => {
    items = Array.from({ length: 6 }, (_, i) => comment({ comment_id: `c${i}`, body: '长'.repeat(900) }));
    render(<Panel />);
    await screen.findByText('还有 6 条意见没解决');
    await act(async () => void fireEvent.click(screen.getByRole('button', { name: /要求修改/ })));
    expect(screen.getByRole('alert')).toHaveTextContent('一次最多发 4000 字');
    expect(screen.getByRole('button', { name: '发给 Agent 返工' })).toBeDisabled();
  });
});

describe('补丁解析与大文件', () => {
  it('删掉以 -- 开头的行不会被当成文件头，后面行号不错位', () => {
    const rows = parseUnifiedDiff('--- a/x\n+++ b/x\n@@ -1,3 +1,2 @@\n a\n--- 注释\n c\n');
    expect(rows.map((r) => [r.kind, r.oldNo, r.newNo])).toEqual([
      ['hunk', undefined, undefined], ['ctx', 1, 1], ['del', 2, undefined], ['ctx', 3, 2],
    ]);
  });

  it('5000 行的改动能打开输入框，别的行不重画', () => {
    const n = 5000;
    const diff = `@@ -0,0 +1,${n} @@\n${Array.from({ length: n }, (_, i) => `+line ${i + 1}`).join('\n')}\n`;
    const file = { path: 'big.txt', is_new: true, added_lines: n, removed_lines: 0, unified_diff: diff };
    const review = { canWrite: true, lines: new Map<string, number>(), renderThread: (_p: string, l: string) => <div data-testid="thread">{l}</div> };
    const { container } = render(<FileDiff file={file} review={review} />);
    const rows = container.querySelectorAll('.dl.add');
    expect(rows).toHaveLength(n);
    const changed: MutationRecord[] = [];
    const ob = new MutationObserver((m) => changed.push(...m));
    ob.observe(container, { subtree: true, childList: true, attributes: true });
    fireEvent.click(rows[2499].querySelector('button')!);
    changed.push(...ob.takeRecords());
    expect(rows[2499].nextElementSibling).toHaveAttribute('data-testid', 'thread');
    expect(changed.length).toBeLessThan(5); // 只插入了一块，没有动其他行
  });
});

describe('写了一半的行意见', () => {
  beforeEach(() => localStorage.clear());

  it('刷新后输入框和写的字都还在，取消才丢掉', async () => {
    const first = render(<Panel />);
    fireEvent.click(await screen.findByRole('button', { name: '给第 2 行写意见' }));
    fireEvent.change(screen.getByLabelText('对第 2 行的意见'), { target: { value: '这里要加锁' } });
    first.unmount();
    const second = render(<Panel />);
    expect(await screen.findByLabelText('对第 2 行的意见')).toHaveValue('这里要加锁');
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    second.unmount();
    render(<Panel />);
    await screen.findByRole('button', { name: '给第 2 行写意见' });
    expect(screen.queryByLabelText('对第 2 行的意见')).not.toBeInTheDocument();
  });

  it('正写着别人先处理了这一版：没发的意见留着，能放进对新一版的修改意见', async () => {
    const sent: string[] = [];
    const send = async (t: string) => { sent.push(t); return true; };
    const { rerender } = render(<Panel onRequestChanges={send} />);
    fireEvent.click(await screen.findByRole('button', { name: '给第 2 行写意见' }));
    fireEvent.change(screen.getByLabelText('对第 2 行的意见'), { target: { value: '这里要加锁' } });
    // 别人要求修改了：这一版作废，新一版还没出来
    rerender(<Panel approvals={[version('v2', 'SUPERSEDED')]} onRequestChanges={send} />);
    const box = await screen.findByRole('region', { name: '没发出去的行意见' });
    expect(within(box).getByText(/这里要加锁/)).toBeInTheDocument();
    expect(within(box).queryByRole('button', { name: /放进/ })).not.toBeInTheDocument();
    rerender(<Panel approvals={[version('v3', 'PENDING'), version('v2', 'SUPERSEDED')]} onRequestChanges={send} />);
    fireEvent.click(await screen.findByRole('button', { name: '放进对新一版的修改意见' }));
    expect(screen.queryByRole('region', { name: '没发出去的行意见' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '发给 Agent 返工' }));
    await waitFor(() => expect(sent).toEqual(['src/a.py 第 2 行：这里要加锁']));
  });

  it('发出去之后不再当草稿', async () => {
    render(<Panel />);
    fireEvent.click(await screen.findByRole('button', { name: '给第 2 行写意见' }));
    fireEvent.change(screen.getByLabelText('对第 2 行的意见'), { target: { value: '改名' } });
    fireEvent.click(screen.getByRole('button', { name: '添加意见' }));
    await waitFor(() => expect(screen.queryByLabelText('对第 2 行的意见')).not.toBeInTheDocument());
    expect(localStorage.getItem('ba-draft:none:lines')).toBeNull();
  });
});

it('提交前的测试结果直接写给审批人看', async () => {
  const withCheck = (test_check: unknown): PatchApproval => ({
    ...version('v2', 'PENDING'),
    review: { facts: { files: 1, new_files: [], added_lines: 1, removed_lines: 1, new_tests: [], modified_tests: [], conflict_markers: [], overlaps: [], test_check }, requirements: [], votes: [], viewer: { can_review: true, reason: '', vote: null } },
  } as unknown as PatchApproval);
  const { rerender } = render(<Panel approvals={[withCheck({ status: 'passed' })]} />);
  expect(await screen.findByText('提交前已跑全部测试，通过')).toBeInTheDocument();
  rerender(<Panel approvals={[withCheck({ status: 'failed', failed_tests: ['tests/test_a.py::test_x'], output: 'E assert 1 == 2' })]} />);
  expect(screen.getByText(/弄坏了 tests\/test_a\.py::test_x/)).toBeInTheDocument();
  expect(screen.getByText('E assert 1 == 2')).toBeInTheDocument();
});
