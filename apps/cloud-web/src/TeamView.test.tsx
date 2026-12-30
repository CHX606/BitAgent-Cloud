import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { TeamView } from './TeamView';
import type { MemberItem, TeamMemory } from './types';

const members = [
  { project_id: 'p', user_id: 'wang', username: 'wang', display_name: '王磊', role: 'maintainer' },
  { project_id: 'p', user_id: 'li', username: 'li', display_name: '李娜', role: 'owner' },
] as MemberItem[];
const mem = (id: string, over: Partial<TeamMemory>): TeamMemory => ({
  memory_id: id, project_id: 'p', author_id: 'wang', tier: 'project_shared', module_tag: 'general', title: `标题${id}`, content: `内容${id}`,
  status: 'PENDING_REVIEW', version: 1, reviewer_id: null, updated_at: '2026-12-22T00:00:00Z', origin: 'agent', seen: 1, seen_in: [], ...over,
});
const view = (memories: TeamMemory[], over: Record<string, unknown> = {}) => {
  const props = { onReview: vi.fn(async () => undefined), onRejectAll: vi.fn(), onCreate: vi.fn(), onOpenTask: vi.fn() };
  render(<TeamView memories={memories} members={members} viewerId="wang" canReview canDraft busy={null} {...props} {...over} />);
  return props;
};
const item = (title: string) => screen.getByText(title).closest('li')!;

describe('团队规范', () => {
  it('碰到次数多的排前面，能看到是哪些任务并点进去', () => {
    const seen_in = [1, 2, 3, 4].map((i) => ({ task_id: `t${i}`, title: `任务${i}` }));
    const p = view([mem('A', { seen: 2 }), mem('B', { seen: 4, seen_in })]);
    expect(screen.getAllByText(/个任务碰到过/).map((e) => e.textContent)).toEqual(['4 个任务碰到过', '2 个任务碰到过']);
    expect(screen.queryByText('任务4')).not.toBeInTheDocument();
    fireEvent.click(screen.getByText('还有 1 个'));
    fireEvent.click(screen.getByText('任务4'));
    expect(p.onOpenTask).toHaveBeenCalledWith('t4');
  });

  it('发布前可以改措辞', async () => {
    const m = mem('A', {});
    const p = view([m]);
    fireEvent.click(screen.getByText('改一改'));
    fireEvent.change(screen.getByLabelText('标题'), { target: { value: '合并时两边的注册都要留' } });
    fireEvent.click(screen.getByRole('button', { name: '发布' }));
    await waitFor(() => expect(p.onReview).toHaveBeenCalledWith(m, 'approve', { title: '合并时两边的注册都要留', content: '内容A' }));
    await waitFor(() => expect(screen.queryByLabelText('标题')).not.toBeInTheDocument());
  });

  it('AI 从自己的任务里总结的可以自己发布，自己写的要别人审', () => {
    view([mem('A', {}), mem('B', { origin: 'human' })]);
    expect(within(item('标题A')).getByRole('button', { name: '发布' })).toBeEnabled();
    expect(within(item('标题B')).getByRole('button', { name: '发布' })).toBeDisabled();
  });

  it('事故底稿要补写完才能发布', () => {
    view([mem('A', { origin: 'incident' })]);
    expect(screen.queryByRole('button', { name: '发布' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '补写后发布' }));
    expect(screen.getByLabelText('内容')).toHaveValue('内容A');
  });

  it('只出现过一次的收在“还在观察”里，不算待审核', () => {
    view([mem('A', { status: 'OBSERVED' })]);
    expect(screen.getByText('没有待审核的规范')).toBeInTheDocument();
    expect(screen.getByText(/还在观察/).closest('details')).not.toHaveAttribute('open');
  });

  it('已生效的可以停用；超出总量没交给 Agent 的会说明', () => {
    const m = mem('A', { status: 'PUBLISHED', applied: false });
    const p = view([m]);
    expect(screen.getByText(/这条没有交给 Agent/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '停用' }));
    expect(p.onReview).toHaveBeenCalledWith(m, 'reject');
  });
});
