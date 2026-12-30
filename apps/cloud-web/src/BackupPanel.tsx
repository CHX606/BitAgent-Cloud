import { useCallback, useEffect, useRef, useState } from 'react';
import { DatabaseBackup, Loader2 } from 'lucide-react';
import { cloudApi } from './api';
import { timeAgo } from './format';
import type { BackupStatus } from './types';
import { Empty } from './ui';

const POLL_MS = 2_000;

function size(bytes: number): string {
  return bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : bytes >= 1e6 ? `${(bytes / 1e6).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1e3))} KB`;
}

/** 备份状态（平台管理员）：上次什么时候备份的、有没有失败、马上备份一次。恢复只能在服务器上用命令做。 */
export function BackupPanel({ notify }: { notify: (text: string, tone?: 'danger') => void }) {
  const [data, setData] = useState<BackupStatus | null>(null);
  const started = useRef(false);

  const load = useCallback(async () => {
    try {
      const next = await cloudApi.adminBackups();
      setData(next);
      if (started.current && !next.running) {
        started.current = false;
        if (next.error) notify(`备份失败：${next.error}`, 'danger');
        else notify('备份好了，已校验');
      }
    } catch (e) {
      notify(`读取备份状态失败：${(e as Error).message}`, 'danger');
    }
  }, [notify]);

  useEffect(() => {
    void load();
  }, [load]);
  useEffect(() => {
    if (!data?.running) return;
    const id = window.setInterval(() => void load(), POLL_MS);
    return () => window.clearInterval(id);
  }, [data?.running, load]);

  if (!data) return null;
  const last = data.items[0];
  return (
    <section className="section">
      <header className="section-head">
        <h2>
          备份 <span className="count">{data.items.length}</span>
        </h2>
        {data.enabled && (
          <button
            type="button"
            className="btn"
            disabled={data.running}
            onClick={async () => {
              try {
                started.current = true;
                setData(await cloudApi.adminBackupNow());
              } catch (e) {
                started.current = false;
                notify((e as Error).message, 'danger');
              }
            }}
          >
            {data.running ? <Loader2 size={14} className="spin" aria-hidden="true" /> : <DatabaseBackup size={14} aria-hidden="true" />}
            {data.running ? '正在备份…' : '立即备份'}
          </button>
        )}
      </header>
      {!data.enabled && <p className="warn-text">自动备份已关闭。数据库或代码仓库一旦损坏，没有办法找回。</p>}
      {data.error && (
        <p className="danger-text" role="alert">
          最近一次备份失败：{data.error}
        </p>
      )}
      {data.overdue && !data.error && <p className="warn-text">已经超过两天没有新备份，请检查后端是不是一直在运行。</p>}
      {data.enabled && data.items.length === 0 && !data.running && <Empty title="还没有备份">启动几分钟后会自动备份第一次，也可以现在就备份。</Empty>}
      {last && (
        <ul className="audit" aria-label="备份列表">
          {data.items.slice(0, 5).map((b) => (
            <li key={b.name}>
              <span className="mono">{b.name}</span>
              <span className="muted num" title={new Date(b.created_at).toLocaleString('zh-CN')}>
                {size(b.size)} · {timeAgo(b.created_at)}
              </span>
            </li>
          ))}
        </ul>
      )}
      {data.enabled && (
        <p className="muted form-hint">
          每天 {data.hour} 点自动备份数据库和全部代码仓库，保留最近 {data.keep} 份，放在服务器的 <span className="mono">{data.dir}</span>。
          {data.same_disk && '备份和数据在同一块盘上，盘坏了会一起丢，请定期把这个目录同步到别的机器。'}
          备份里有全部代码和账号信息，不要放到公开的地方。恢复方法见 README 的“备份与恢复”。
        </p>
      )}
    </section>
  );
}
