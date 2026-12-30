import { useCallback, useEffect, useState } from 'react';
import { cloudApi } from './api';
import { formatTokens, timeAgo } from './format';
import type { AdminProject } from './types';
import { Empty } from './ui';

/** 全部项目（平台管理员）：归档 / 恢复、以所有者身份加入没人管的项目。 */
export function AdminProjects({
  notify,
  onJoined,
}: {
  notify: (text: string, tone?: 'danger') => void;
  onJoined: () => void;
}) {
  const [items, setItems] = useState<AdminProject[] | null>(null);
  const [confirm, setConfirm] = useState<{ id: string; kind: 'archive' | 'join' } | null>(null);
  const [busy, setBusy] = useState(false);
  const [q, setQ] = useState('');

  const load = useCallback(async () => {
    try {
      setItems((await cloudApi.adminProjects()).items ?? []);
    } catch (e) {
      notify(`读取项目失败：${(e as Error).message}`, 'danger');
    }
  }, [notify]);

  useEffect(() => {
    void load();
  }, [load]);

  const act = async (fn: () => Promise<{ items: AdminProject[] }>, ok: string, after?: () => void) => {
    setBusy(true);
    try {
      setItems((await fn()).items ?? []);
      setConfirm(null);
      notify(ok);
      after?.();
    } catch (e) {
      notify((e as Error).message, 'danger');
    } finally {
      setBusy(false);
    }
  };

  if (!items) return null;
  const kw = q.trim().toLowerCase();
  const shown = items.filter(
    (p) =>
      (!kw || p.name.toLowerCase().includes(kw) || p.project_id.toLowerCase().includes(kw) || p.owners.some((o) => o.name.toLowerCase().includes(kw)))
  );
  const archivedCount = items.filter((p) => p.archived).length;
  return (
    <section className="section">
      <header className="section-head">
        <h2>
          项目 <span className="count">{items.length - archivedCount}</span>
          {archivedCount > 0 && <span className="muted count-note"> · 已归档 {archivedCount}</span>}
        </h2>
        <span className="project-filter">
          <input
            type="search"
            aria-label="搜索项目"
            placeholder="搜索名称、编号或所有者"
            value={q}
            onChange={(e) => setQ(e.target.value)}
          />
        </span>
      </header>
      {shown.length === 0 ? (
        <Empty title={items.length ? '没有符合条件的项目' : '还没有项目'} />
      ) : (
        <ul className="members">
          {shown.slice(0, 50).map((p) => (
            <li key={p.project_id} className="member" data-disabled={p.archived || undefined}>
              <div className="member-text">
                <span className="member-name">
                  {p.name}
                  {p.archived && <span className="tag tag-off">已归档</span>}
                  {p.joined && <span className="tag">我在项目里</span>}
                </span>
                <span className="muted member-account">
                  <span className="mono">{p.project_id}</span> · 所有者 {p.owners.map((o) => o.name).join('、') || '无'} ·{' '}
                  {p.member_count} 人 · {p.task_count} 个任务 · 今日 {formatTokens(p.tokens_used_today)}/
                  {formatTokens(p.daily_token_budget)}
                  {p.last_activity_at ? ` · ${timeAgo(p.last_activity_at)}有动静` : ''}
                </span>
              </div>
              <div className="member-actions">
                {confirm?.id === p.project_id ? (
                  <>
                    <button
                      type="button"
                      className={`btn ${confirm.kind === 'archive' ? 'danger' : 'primary'}`}
                      disabled={busy}
                      onClick={() =>
                        void (confirm.kind === 'archive'
                          ? act(() => cloudApi.adminArchiveProject(p.project_id), `已归档 ${p.name}`)
                          : act(() => cloudApi.adminJoinProject(p.project_id), `已加入 ${p.name}`, onJoined))
                      }
                    >
                      {confirm.kind === 'archive' ? '确认归档' : '确认加入'}
                    </button>
                    <button type="button" className="btn ghost" onClick={() => setConfirm(null)}>
                      取消
                    </button>
                  </>
                ) : (
                  <>
                    {!p.joined && (
                      <button
                        type="button"
                        className="btn ghost"
                        disabled={busy}
                        title="以所有者身份加入，会记录在项目的操作记录里"
                        onClick={() => setConfirm({ id: p.project_id, kind: 'join' })}
                      >
                        加入
                      </button>
                    )}
                    {p.archived ? (
                      <button
                        type="button"
                        className="btn ghost"
                        disabled={busy}
                        onClick={() => void act(() => cloudApi.adminUnarchiveProject(p.project_id), `已恢复 ${p.name}`)}
                      >
                        恢复
                      </button>
                    ) : (
                      <button
                        type="button"
                        className="btn ghost danger-text"
                        disabled={busy}
                        onClick={() => setConfirm({ id: p.project_id, kind: 'archive' })}
                      >
                        归档
                      </button>
                    )}
                  </>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}
      {shown.length > 50 && <p className="muted form-hint">只显示前 50 个，请用搜索缩小范围。</p>}
      <p className="muted form-hint">归档后项目只能查看：不能新建任务、审批、合并或改成员；随时可以恢复。</p>
    </section>
  );
}
