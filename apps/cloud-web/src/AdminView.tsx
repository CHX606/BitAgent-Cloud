import { useCallback, useEffect, useState } from 'react';
import { cloudApi } from './api';
import { timeAgo } from './format';
import type { AdminUser, ProjectAuditItem } from './types';
import { AdminProjects } from './AdminProjects';
import { BackupPanel } from './BackupPanel';
import { SecurityLog } from './SecurityLog';
import { Avatar, Empty } from './ui';

function auditText(a: ProjectAuditItem, users: AdminUser[]): string {
  const name = (id: string) => users.find((u) => u.user_id === id)?.display_name || id;
  const who = name(a.actor_id);
  const t = name(a.target);
  switch (a.action) {
    case 'user_disable':
      return `${who} 停用了 ${t}`;
    case 'user_enable':
      return `${who} 重新启用了 ${t}`;
    case 'admin_grant':
      return `${who} 把 ${t} 设为管理员`;
    case 'admin_revoke':
      return `${who} 取消了 ${t} 的管理员身份`;
    case 'password_reset':
      return `${who} 重置了 ${t} 的密码`;
    case 'project_archive':
      return `${who} 归档了项目 ${a.target}`;
    case 'project_unarchive':
      return `${who} 恢复了项目 ${a.target}`;
    case 'project_join':
      return `${who} 以所有者身份加入了项目 ${a.target}`;
    case 'backup_now':
      return `${who} 手动备份了一次`;
    default:
      return `${who} ${a.action} ${t}`;
  }
}

type Pending = { id: string; kind: 'disable' | 'password' } | null;

/** 平台账号管理（管理员）：停用/启用账号、管理员增减、重置本地账号密码。 */
export function AdminView({
  viewerId,
  notify,
  onProjectsChanged,
}: {
  viewerId: string;
  notify: (text: string, tone?: 'danger') => void;
  onProjectsChanged: () => void;
}) {
  const [users, setUsers] = useState<AdminUser[] | null>(null);
  const [audit, setAudit] = useState<ProjectAuditItem[]>([]);
  const [pending, setPending] = useState<Pending>(null);
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const [u, a] = await Promise.all([cloudApi.adminUsers(), cloudApi.adminAudit()]);
      setUsers(u.items ?? []);
      setAudit(a.items ?? []);
    } catch (e) {
      notify(`读取账号失败：${(e as Error).message}`, 'danger');
    }
  }, [notify]);

  useEffect(() => {
    void load();
  }, [load]);

  const act = async (fn: () => Promise<{ items: AdminUser[] }>, ok: string) => {
    setBusy(true);
    try {
      setUsers((await fn()).items ?? []);
      setPending(null);
      setPassword('');
      notify(ok);
      setAudit((await cloudApi.adminAudit()).items ?? []);
    } catch (e) {
      notify((e as Error).message, 'danger');
    } finally {
      setBusy(false);
    }
  };

  if (!users) return null;
  const active = users.filter((u) => !u.disabled).length;

  return (
    <div className="page">
      <header className="page-head">
        <h1>账号管理</h1>
      </header>

      <section className="section">
        <h2>
          账号 <span className="count">{active}</span>
          {users.length > active && <span className="muted count-note"> · 已停用 {users.length - active}</span>}
        </h2>
        <ul className="members">
          {users.map((u) => {
            const self = u.user_id === viewerId;
            return (
              <li key={u.user_id} className="member" data-disabled={u.disabled || undefined}>
                <Avatar name={u.display_name || u.username} size={30} />
                <div className="member-text">
                  <span className="member-name">
                    {u.display_name || u.username}
                    {self && <span className="muted"> · 我</span>}
                    {u.is_admin && <span className="tag">管理员</span>}
                    {u.disabled && <span className="tag tag-off">已停用</span>}
                  </span>
                  <span className="muted member-account">
                    <span className="mono">{u.username}</span> · {u.auth_source === 'sso' ? '公司账号' : '本地账号'} ·{' '}
                    {u.project_count} 个项目 · {u.last_login_at ? `${timeAgo(u.last_login_at)}登录` : '从未登录'}
                  </span>
                </div>
                <div className="member-actions">
                  {pending?.id === u.user_id && pending.kind === 'disable' ? (
                    <>
                      <button
                        type="button"
                        className="btn danger"
                        disabled={busy}
                        onClick={() => void act(() => cloudApi.adminDisable(u.user_id), `已停用 ${u.username}`)}
                      >
                        确认停用
                      </button>
                      <button type="button" className="btn ghost" onClick={() => setPending(null)}>
                        取消
                      </button>
                    </>
                  ) : pending?.id === u.user_id && pending.kind === 'password' ? (
                    <form
                      className="inline-form"
                      onSubmit={(e) => {
                        e.preventDefault();
                        void act(() => cloudApi.adminResetPassword(u.user_id, password), `已重置 ${u.username} 的密码`);
                      }}
                    >
                      <input
                        type="password"
                        aria-label={`${u.username} 的新密码`}
                        autoComplete="new-password"
                        minLength={8}
                        required
                        placeholder="新密码，至少 8 位"
                        value={password}
                        onChange={(e) => setPassword(e.target.value)}
                      />
                      <button type="submit" className="btn primary" disabled={busy || password.length < 8}>
                        重置
                      </button>
                      <button type="button" className="btn ghost" onClick={() => setPending(null)}>
                        取消
                      </button>
                    </form>
                  ) : u.disabled ? (
                    <button
                      type="button"
                      className="btn ghost"
                      disabled={busy}
                      onClick={() => void act(() => cloudApi.adminEnable(u.user_id), `已启用 ${u.username}`)}
                    >
                      启用
                    </button>
                  ) : (
                    !self && (
                      <>
                        <button
                          type="button"
                          className="btn ghost"
                          disabled={busy}
                          onClick={() =>
                            void act(
                              () => cloudApi.adminSetAdmin(u.user_id, !u.is_admin),
                              u.is_admin ? `已取消 ${u.username} 的管理员身份` : `已把 ${u.username} 设为管理员`
                            )
                          }
                        >
                          {u.is_admin ? '取消管理员' : '设为管理员'}
                        </button>
                        {u.auth_source === 'password' && (
                          <button
                            type="button"
                            className="btn ghost"
                            disabled={busy}
                            onClick={() => {
                              setPassword('');
                              setPending({ id: u.user_id, kind: 'password' });
                            }}
                          >
                            重置密码
                          </button>
                        )}
                        <button
                          type="button"
                          className="btn ghost danger-text"
                          disabled={busy}
                          onClick={() => setPending({ id: u.user_id, kind: 'disable' })}
                        >
                          停用
                        </button>
                      </>
                    )
                  )}
                </div>
              </li>
            );
          })}
        </ul>
        <p className="muted form-hint">停用后立即退出所有登录、不能再登录，在所有项目里都不再有权限；项目成员和历史记录保留，随时可以重新启用。</p>
      </section>

      <AdminProjects notify={notify} onJoined={onProjectsChanged} />

      <BackupPanel notify={notify} />

      <SecurityLog notify={notify} />

      <section className="section">
        <h2>账号操作记录</h2>
        {audit.length === 0 ? (
          <Empty title="还没有账号变动" />
        ) : (
          <ul className="audit">
            {audit.map((a) => (
              <li key={a.audit_id}>
                <span>{auditText(a, users)}</span>
                <span className="muted num">{timeAgo(a.created_at)}</span>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
