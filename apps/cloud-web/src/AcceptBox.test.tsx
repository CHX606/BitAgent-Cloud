import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { AcceptBox, acceptedText } from './AcceptBox';
import { NewTaskForm } from './TaskThread';
import type { Requirement } from './requirementsApi';
import type { MemberItem } from './types';

const m = (id: string, name: string, role: MemberItem['role']) => ({ project_id: 'p', user_id: id, username: id, display_name: name, role }) as MemberItem;
const members = [m('pm', '周敏', 'viewer'), m('wang', '王磊', 'maintainer'), m('lina', '李娜', 'developer')];
const task = (id: string, over = {}) => ({ task_id: id, title: `任务${id}`, status: 'SUCCEEDED', assignee_id: 'lina', priority: 2, due_on: '', merged: true, reverted: false, change: `改动${id}`, ...over });
const req = {
  requirement_id: 'r1', project_id: 'p', title: '优惠券', body: '过期的券选不了', status: 'DISPATCHED', stage: 'TO_ACCEPT', author_id: 'pm', reviewer_id: 'wang',
  version: 7, tasks: [task('1'), task('2')], comments: [], items: [], progress: { total: 2, merged: 2 },
} as unknown as Requirement;

let sent: Array<[string, unknown]> = [];
beforeEach(() => {
  sent = [];
  localStorage.clear();
  vi.stubGlobal('fetch', vi.fn(async (u: RequestInfo | URL, init?: RequestInit) => {
    sent.push([String(u), init?.body ? JSON.parse(String(init.body)) : null]);
    return new Response(JSON.stringify({ requirement: { ...req, stage: 'ACCEPTED' }, nudged: ['pm'] }), { status: 200 });
  }));
});
const view = (viewerId: string, canReview: boolean, ok = true) => {
  const notify = vi.fn();
  render(<AcceptBox req={req} members={members} viewerId={viewerId} canReview={canReview} notify={notify} onOpenTask={vi.fn()} act={async (fn) => { await fn(); return ok; }} />);
  return notify;
};

describe('需求验收', () => {
  it('提需求的人（只读也行）看到改了什么，写上怎么验的就能通过', async () => {
    view('pm', false);
    expect(screen.getByRole('heading', { name: '做完了，等你验收' })).toBeInTheDocument();
    expect(screen.getByText('改动1')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '验收通过' }));
    fireEvent.change(screen.getByLabelText(/怎么验的/), { target: { value: '试过了' } });
    fireEvent.click(screen.getByRole('button', { name: '确认通过' }));
    await waitFor(() => expect(sent[0]).toEqual(['/api/v1/requirements/r1/accept', { note: '试过了', expected_version: 7 }]));
  });

  it('不对：要写清哪里不对，默认交给原来做的人；没派成时写的话还在', async () => {
    view('pm', false, false);
    fireEvent.click(screen.getByRole('button', { name: '不对，还要改' }));
    const submit = screen.getByRole('button', { name: '派出去改' });
    expect(submit).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/哪里不对/), { target: { value: '过期的券还能选' } });
    fireEvent.click(submit);
    await waitFor(() => expect(sent[0]).toEqual(['/api/v1/requirements/r1/send-back', { reason: '过期的券还能选', assignee_id: 'lina', expected_version: 7 }]));
    expect(screen.getByLabelText(/哪里不对/)).toHaveValue('过期的券还能选');
  });

  it('别的开发者只能看；维护者能代验，也能催', async () => {
    const { unmount } = render(<AcceptBox req={req} members={members} viewerId="lina" canReview={false} notify={vi.fn()} onOpenTask={vi.fn()} act={vi.fn()} />);
    expect(screen.getByRole('heading', { name: '做完了，等 周敏 验收' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '验收通过' })).not.toBeInTheDocument();
    unmount();
    const notify = view('wang', true);
    expect(screen.getByRole('button', { name: '验收通过' })).toBeInTheDocument();
    fireEvent.click(screen.getByText('催 周敏 验收'));
    await waitFor(() => expect(notify).toHaveBeenCalledWith('已提醒 周敏 来验收'));
  });

  it('验收过的写明谁验的；老需求没有记录就不写', () => {
    expect(acceptedText({ ...req, stage: 'ACCEPTED', accepted_by: 'pm', accepted_at: new Date().toISOString() }, members)).toBe('周敏 刚刚验收通过');
    expect(acceptedText({ ...req, stage: 'ACCEPTED', accepted_by: '' }, members)).toBe('');
  });
});

describe('新任务页说清楚该用哪个', () => {
  it('大事引到提需求；只有自己一个人时引到邀请同事', () => {
    const onBigger = vi.fn();
    const onInvite = vi.fn();
    render(<NewTaskForm busy={false} onCancel={vi.fn()} onCreate={vi.fn()} members={[members[1]]} viewerId="wang" canAssign onBigger={onBigger} onInvite={onInvite} />);
    fireEvent.click(screen.getByRole('button', { name: '提需求' }));
    fireEvent.click(screen.getByRole('button', { name: '邀请同事' }));
    expect(onBigger).toHaveBeenCalled();
    expect(onInvite).toHaveBeenCalled();
  });
});
