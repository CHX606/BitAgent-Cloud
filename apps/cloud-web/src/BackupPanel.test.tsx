import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { BackupPanel } from './BackupPanel';
import type { BackupStatus } from './types';

const base: BackupStatus = { enabled: true, dir: '/data/backups', keep: 14, hour: 3, same_disk: false, running: false, overdue: false, error: '', items: [] };
const file = { name: 'bitagent-20261222-030000-ab12.tar.gz', size: 22_400_000, created_at: new Date().toISOString() };
let now: BackupStatus;
let after: BackupStatus;

beforeEach(() => {
  now = base;
  vi.stubGlobal('fetch', vi.fn(async (_: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === 'POST') {
      const res = { ...now, running: true };
      now = after;
      return new Response(JSON.stringify(res));
    }
    return new Response(JSON.stringify(now));
  }));
});

it('立即备份：跑完后显示新的一份并提示', async () => {
  after = { ...base, items: [file] };
  const notify = vi.fn();
  render(<BackupPanel notify={notify} />);
  expect(await screen.findByText('还没有备份')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '立即备份' }));
  expect(await screen.findByRole('button', { name: '正在备份…' })).toBeDisabled();
  expect(await screen.findByText(file.name)).toBeInTheDocument();
  expect(screen.getByText(/22\.4 MB/)).toBeInTheDocument();
  await waitFor(() => expect(notify).toHaveBeenCalledWith('备份好了，已校验'));
});

it('失败、同一块盘、关闭都要说清楚', async () => {
  now = { ...base, items: [file], error: '磁盘满了', same_disk: true };
  const { unmount } = render(<BackupPanel notify={() => {}} />);
  expect(await screen.findByRole('alert')).toHaveTextContent('磁盘满了');
  expect(screen.getByText(/盘坏了会一起丢/)).toBeInTheDocument();
  unmount();
  now = { ...base, enabled: false, dir: '' };
  render(<BackupPanel notify={() => {}} />);
  expect(await screen.findByText(/自动备份已关闭/)).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '立即备份' })).not.toBeInTheDocument();
});
