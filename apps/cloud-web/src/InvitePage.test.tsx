import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { InvitePage, forgetInvite, inviteUrl, takeInviteToken } from './InvitePage';
import { InvitePanel } from './InvitePanel';
import type { Me } from './api';

const TOKEN = 'abcDEF_123-xyz456';
const me: Me = { user: { user_id: 'zhou', username: 'zhou', display_name: '周强' }, projects: [] };
const info = { project_id: 'pay', project_name: '支付', role: 'developer', inviter: '王磊', expires_at: '2099-01-01T00:00:00Z' };
let calls: Array<[string, unknown, string]> = [];
let replies: Record<string, [number, unknown]> = {};

beforeEach(() => {
  calls = [];
  replies = { look: [200, info], join: [200, { project_id: 'pay', joined: true }] };
  sessionStorage.clear();
  window.history.replaceState(null, '', '/');
  vi.stubGlobal(
    'fetch',
    vi.fn(async (u: RequestInfo | URL, init?: RequestInit) => {
      const path = String(u);
      calls.push([path, init?.body ? JSON.parse(String(init.body)) : null, init?.method ?? 'GET']);
      const key = path.split('/').pop()!;
      const [status, body] = replies[key] ?? [200, { items: [] }];
      return new Response(JSON.stringify(body), { status });
    })
  );
});

const page = (account: Me | null = null, over: Record<string, unknown> = {}) => {
  const props = { onLogin: vi.fn(async () => null), onLogout: vi.fn(async () => undefined), onJoined: vi.fn(), onClose: vi.fn() };
  const el = (acc: Me | null) => <InvitePage token={TOKEN} account={acc} methods={{ password: true, sso: null }} {...props} {...over} />;
  const view = render(el(account));
  return { ...props, signIn: () => view.rerender(el(me)) };
};

describe('打开邀请链接', () => {
  it('令牌从地址栏拿走，不留在网址里；刷新后还记得，用完就忘', () => {
    window.history.replaceState(null, '', `/#invite=${TOKEN}`);
    expect(inviteUrl(TOKEN)).toBe(`${window.location.origin}/#invite=${TOKEN}`);
    expect(takeInviteToken()).toBe(TOKEN);
    expect(window.location.hash).toBe('');
    expect(takeInviteToken()).toBe(TOKEN);
    forgetInvite();
    expect(takeInviteToken()).toBeNull();
    window.history.replaceState(null, '', '/#invite=<script>');
    expect(takeInviteToken()).toBeNull();
  });

  it('新同事：看得到谁邀请、什么身份，填完直接进项目', async () => {
    replies.register = [200, { ...me, project_id: 'pay' }];
    const p = page();
    expect(await screen.findByRole('heading', { name: '加入 支付' })).toBeInTheDocument();
    expect(screen.getByText('王磊')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '加入' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText('你的名字'), { target: { value: '李娜' } });
    fireEvent.change(screen.getByLabelText('登录账号'), { target: { value: 'lina' } });
    fireEvent.change(screen.getByLabelText(/设一个密码/), { target: { value: 'lina-pass-1' } });
    fireEvent.click(screen.getByRole('button', { name: '加入' }));
    await waitFor(() => expect(p.onJoined).toHaveBeenCalledWith('pay', expect.objectContaining({ project_id: 'pay' })));
    expect(calls.at(-1)![1]).toEqual({ token: TOKEN, username: 'lina', display_name: '李娜', password: 'lina-pass-1' });
  });

  it('已有账号：登录后自动加入，不用再点一次', async () => {
    const p = page();
    fireEvent.click(await screen.findByText('我已经有账号'));
    fireEvent.change(screen.getByLabelText('账号'), { target: { value: 'zhou' } });
    fireEvent.change(screen.getByLabelText('密码'), { target: { value: 'zhou-pass-1' } });
    fireEvent.click(screen.getByRole('button', { name: '登录并加入' }));
    await waitFor(() => expect(p.onLogin).toHaveBeenCalled());
    p.signIn();
    await waitFor(() => expect(p.onJoined).toHaveBeenCalledWith('pay'));
  });

  it('密码输错不会自动加入，原因显示出来', async () => {
    const p = page(null, { onLogin: vi.fn(async () => '用户名或密码不正确') });
    fireEvent.click(await screen.findByText('我已经有账号'));
    fireEvent.change(screen.getByLabelText('账号'), { target: { value: 'zhou' } });
    fireEvent.change(screen.getByLabelText('密码'), { target: { value: 'wrong' } });
    fireEvent.click(screen.getByRole('button', { name: '登录并加入' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('用户名或密码不正确');
    expect(p.onJoined).not.toHaveBeenCalled();
  });

  it('已经登录的人先确认身份再加入，不会一点开就自动进去', async () => {
    const p = page(me);
    const btn = await screen.findByRole('button', { name: '以 周强 加入' });
    expect(calls.some(([u]) => u.endsWith('/join'))).toBe(false);
    fireEvent.click(btn);
    await waitFor(() => expect(p.onJoined).toHaveBeenCalledWith('pay'));
  });

  it('失效的链接说明原因，并给出去处', async () => {
    replies.look = [410, { detail: '这个邀请链接已经失效' }];
    const p = page();
    expect(await screen.findByText('这个邀请链接已经失效')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '去登录' }));
    expect(p.onClose).toHaveBeenCalled();
  });
});

describe('生成邀请链接', () => {
  it('生成后显示完整链接，可以作废', async () => {
    const item = { invite_id: 'inv_1', role: 'developer', max_uses: 0, uses: 2, created_by: 'wang', created_at: new Date().toISOString(), expires_at: new Date(Date.now() + 7 * 86_400_000).toISOString() };
    replies.invites = [200, { items: [item], ...item, token: TOKEN }];
    replies.inv_1 = [200, { items: [] }];
    render(<InvitePanel projectId="pay" members={[]} notify={vi.fn()} onClose={vi.fn()} onManual={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: '生成链接' }));
    expect(await screen.findByLabelText('邀请链接')).toHaveValue(inviteUrl(TOKEN));
    expect(calls.find(([, , m]) => m === 'POST')![1]).toEqual({ role: 'developer', days: 7, max_uses: 0 });
    expect(screen.getByText(/2 人已加入/)).toHaveTextContent('7 天后过期');
    fireEvent.click(screen.getByText('作废'));
    await waitFor(() => expect(screen.queryByLabelText('邀请链接')).not.toBeInTheDocument());
  });
});
