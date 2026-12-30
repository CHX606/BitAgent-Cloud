import { useCallback, useEffect, useState } from 'react';
import { cloudApi } from './api';
import { timeAgo } from './format';
import type { MailItem, NotifySettings } from './types';
import { Empty } from './ui';

const STATUS: Record<string, string> = { sent: '已发送', pending: '等待发送', failed: '发送失败' };

/** 改登录密码。改完别处的登录都会失效，当前页面不用重新登录。 */
function PasswordForm({ notify }: { notify: (text: string, tone?: 'danger') => void }) {
  const [old, setOld] = useState('');
  const [next, setNext] = useState('');
  const [again, setAgain] = useState('');
  const [busy, setBusy] = useState(false);
  const mismatch = Boolean(again) && next !== again;
  return (
    <section className="section">
      <h2>登录密码</h2>
      <form
        className="memory-form"
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          try {
            await cloudApi.changePassword(old, next);
            setOld('');
            setNext('');
            setAgain('');
            notify('密码已修改，其他设备需要重新登录');
          } catch (err) {
            notify((err as Error).message, 'danger');
          } finally {
            setBusy(false);
          }
        }}
      >
        <div className="field">
          <label htmlFor="pw-old">原密码</label>
          <input id="pw-old" type="password" autoComplete="current-password" required value={old} onChange={(e) => setOld(e.target.value)} />
        </div>
        <div className="field-row">
          <div className="field grow">
            <label htmlFor="pw-new">新密码（至少 8 位）</label>
            <input id="pw-new" type="password" autoComplete="new-password" required minLength={8} maxLength={200} value={next} onChange={(e) => setNext(e.target.value)} />
          </div>
          <div className="field grow">
            <label htmlFor="pw-again">再输一次</label>
            <input id="pw-again" type="password" autoComplete="new-password" required value={again} onChange={(e) => setAgain(e.target.value)} />
          </div>
        </div>
        {mismatch && <p className="login-error">两次输入的新密码不一样</p>}
        <div className="form-actions">
          <button type="submit" className="btn primary" disabled={busy || !old || next.length < 8 || next !== again}>
            修改密码
          </button>
        </div>
      </form>
    </section>
  );
}

/** 个人账号设置：收件邮箱（先验证）、要用邮件接收哪些提醒、最近发出的邮件。 */
export function SettingsView({ notify, passwordLogin = true }: { notify: (text: string, tone?: 'danger') => void; passwordLogin?: boolean }) {
  const [s, setS] = useState<NotifySettings | null>(null);
  const [mails, setMails] = useState<MailItem[]>([]);
  const [editing, setEditing] = useState(false);
  const [email, setEmail] = useState('');
  const [code, setCode] = useState('');
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const [settings, recent] = await Promise.all([cloudApi.getNotifySettings(), cloudApi.getMyEmails()]);
      setS(settings);
      setMails(recent.items ?? []);
    } catch (e) {
      notify(`读取设置失败：${(e as Error).message}`, 'danger');
    }
  }, [notify]);

  useEffect(() => {
    void load();
  }, [load]);

  const run = async (key: string, fn: () => Promise<NotifySettings | void>, ok?: string) => {
    setBusy(key);
    try {
      const next = await fn();
      if (next) setS(next);
      if (ok) notify(ok);
      return true;
    } catch (e) {
      notify((e as Error).message, 'danger');
      return false;
    } finally {
      setBusy(null);
    }
  };

  if (!s) return null;

  const showForm = editing || (!s.email && !s.pending_email);
  const save = (patch: Partial<Pick<NotifySettings, 'email_enabled' | 'kinds'>>) =>
    void run('save', () =>
      cloudApi.putNotifySettings({
        email_enabled: patch.email_enabled ?? s.email_enabled,
        kinds: patch.kinds ?? s.kinds,
      })
    );

  return (
    <div className="page">
      <header className="page-head">
        <h1>账号设置</h1>
      </header>

      <section className="section">
        <h2>邮件提醒</h2>
        {!s.mail_available ? (
          <Empty title="还没有开通邮件提醒">管理员配置好发信服务后，这里可以设置收件邮箱。目前只有站内提醒。</Empty>
        ) : (
          <div className="settings">
            <div className="setting-row">
              <span className="setting-label">收件邮箱</span>
              {s.email && !editing ? (
                <div className="setting-value">
                  <span className="mono">{s.email}</span>
                  <button type="button" className="btn ghost" onClick={() => setEditing(true)}>
                    更换
                  </button>
                  <button
                    type="button"
                    className="btn ghost"
                    disabled={busy === 'test'}
                    onClick={() =>
                      void run('test', async () => {
                        await cloudApi.sendTestEmail();
                        void load();
                      }, '测试邮件已发出')
                    }
                  >
                    发测试邮件
                  </button>
                </div>
              ) : s.pending_email && !editing ? (
                <form
                  className="setting-value"
                  onSubmit={async (e) => {
                    e.preventDefault();
                    if (await run('verify', () => cloudApi.verifyEmailCode(code.trim()), '邮箱已验证')) setCode('');
                  }}
                >
                  <span className="muted">
                    验证码已发到 <span className="mono">{s.pending_email}</span>
                  </span>
                  <input
                    aria-label="验证码"
                    className="mono code-input"
                    inputMode="numeric"
                    autoComplete="one-time-code"
                    maxLength={6}
                    placeholder="6 位验证码"
                    value={code}
                    onChange={(e) => setCode(e.target.value.replace(/\D/g, ''))}
                  />
                  <button type="submit" className="btn primary" disabled={code.length !== 6 || busy === 'verify'}>
                    确认
                  </button>
                  <button type="button" className="btn ghost" onClick={() => setEditing(true)}>
                    换个地址
                  </button>
                </form>
              ) : null}
              {showForm && (
                <form
                  className="setting-value"
                  onSubmit={async (e) => {
                    e.preventDefault();
                    if (await run('code', () => cloudApi.requestEmailCode(email.trim()), '验证码已发送')) {
                      setEditing(false);
                      setEmail('');
                    }
                  }}
                >
                  <input
                    aria-label="邮箱地址"
                    type="email"
                    required
                    autoComplete="email"
                    placeholder={s.allowed_domains[0] ? `name@${s.allowed_domains[0]}` : 'name@company.com'}
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                  />
                  <button type="submit" className="btn primary" disabled={!email.trim() || busy === 'code'}>
                    发送验证码
                  </button>
                  {(s.email || s.pending_email) && (
                    <button type="button" className="btn ghost" onClick={() => setEditing(false)}>
                      取消
                    </button>
                  )}
                </form>
              )}
            </div>

            <div className="setting-row">
              <span className="setting-label">接收</span>
              <div className="setting-kinds">
                <span className="check pick">
                  <input
                    id="mail-on"
                    type="checkbox"
                    checked={s.email_enabled}
                    disabled={!s.email || busy === 'save'}
                    onChange={(e) => save({ email_enabled: e.target.checked })}
                  />
                  <label htmlFor="mail-on">用邮件接收提醒</label>
                </span>
                <div className="pick-list kinds" aria-disabled={!s.email || !s.email_enabled || undefined}>
                  {s.all_kinds.map((k) => (
                    <span key={k.kind} className="check pick">
                      <input
                        id={`kind-${k.kind}`}
                        type="checkbox"
                        checked={s.kinds.includes(k.kind)}
                        disabled={!s.email || !s.email_enabled || busy === 'save'}
                        onChange={(e) =>
                          save({
                            kinds: e.target.checked ? [...s.kinds, k.kind] : s.kinds.filter((x) => x !== k.kind),
                          })
                        }
                      />
                      <label htmlFor={`kind-${k.kind}`}>{k.label}</label>
                    </span>
                  ))}
                </div>
              </div>
            </div>
          </div>
        )}
      </section>

      {s.mail_available && mails.length > 0 && (
        <section className="section">
          <h2>最近的邮件</h2>
          <ul className="audit">
            {mails.map((m) => (
              <li key={m.outbox_id}>
                <span>{m.subject}</span>
                <span className="muted num" data-status={m.status}>
                  {STATUS[m.status] ?? m.status} · {timeAgo(m.sent_at || m.created_at)}
                </span>
              </li>
            ))}
          </ul>
        </section>
      )}

      {passwordLogin && <PasswordForm notify={notify} />}
    </div>
  );
}
