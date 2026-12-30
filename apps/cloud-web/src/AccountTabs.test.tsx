import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import App from './App';

/** 同一个浏览器开着几个标签页：登录是共用的，哪一页换了账号，其他页都要跟上。 */
let session: { id: string; name: string } | null;
let offline = false;
let seen: Array<{ url: string; as: string | null }> = [];

beforeEach(() => {
  window.history.replaceState(null, '', '/');
  localStorage.clear();
  session = { id: 'wang', name: '王磊' };
  offline = false;
  seen = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const as = new Headers(init?.headers).get('X-BA-User');
    seen.push({ url, as });
    const json = (d: unknown, status = 200) => new Response(JSON.stringify(d), { status });
    if (offline) throw new TypeError('Failed to fetch');
    if (url.includes('/auth/methods')) return json({ password: true, sso: null });
    if (url.includes('/auth/logout')) {
      session = null;
      return json({ ok: true });
    }
    if (!session) return json({ detail: '请先登录' }, 401);
    if (url.includes('/auth/me')) return json({ user: { user_id: session.id, username: session.id, display_name: session.name }, projects: [] });
    if (as && decodeURIComponent(as) !== session.id) return json({ detail: { code: 'account_switched', message: '这个浏览器已经换成另一个账号登录' } }, 409);
    return json({ items: [], unread: 0 });
  }));
});

const openMenu = async (name: string) => fireEvent.click(await screen.findByRole('button', { name: new RegExp(name) }));

describe('几个标签页共用一个登录', () => {
  it('另一个标签页换了账号：这一页跟着换，并说明原因', async () => {
    render(<App />);
    await screen.findByRole('button', { name: /王磊/ });
    await waitFor(() => expect(seen.some((s) => s.as === 'wang')).toBe(true));
    session = { id: 'li', name: '李娜' };
    const other = new BroadcastChannel('ba-account');
    other.postMessage('li');
    expect(await screen.findByRole('button', { name: /李娜/ })).toBeInTheDocument();
    expect(await screen.findByText(/已经换成 李娜 登录/)).toBeInTheDocument();
    other.close();
  });

  it('没收到通知也不会替别人操作：后端拒绝后页面换成实际登录的人', async () => {
    render(<App />);
    await screen.findByRole('button', { name: /王磊/ });
    session = { id: 'li', name: '李娜' };
    act(() => void document.dispatchEvent(new Event('visibilitychange')));
    expect(await screen.findByRole('button', { name: /李娜/ })).toBeInTheDocument();
  });

  it('另一个标签页退出了：这一页回到登录页', async () => {
    render(<App />);
    await screen.findByRole('button', { name: /王磊/ });
    session = null;
    const other = new BroadcastChannel('ba-account');
    other.postMessage('');
    expect(await screen.findByLabelText(/密码/)).toBeInTheDocument();
    other.close();
  });

  it('断网时退出不假装成功：留在原页并说明还在登录状态', async () => {
    render(<App />);
    await openMenu('王磊');
    offline = true;
    fireEvent.click(screen.getByRole('menuitem', { name: '退出登录' }));
    expect(await screen.findByText(/没有退出成功，你还在登录状态/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /王磊/ })).toBeInTheDocument();
    offline = false;
    await openMenu('王磊');
    fireEvent.click(screen.getByRole('menuitem', { name: '退出登录' }));
    expect(await screen.findByLabelText(/密码/)).toBeInTheDocument();
  });
});

it('刷新时后端正在重启：说明连不上，连上后自动进去，不显示登录页', async () => {
  offline = true;
  render(<App />);
  expect(await screen.findByText(/连不上服务器，可能正在重启/)).toBeInTheDocument();
  expect(screen.queryByLabelText(/密码/)).not.toBeInTheDocument();
  offline = false;
  expect(await screen.findByRole('button', { name: /王磊/ })).toBeInTheDocument();
});
