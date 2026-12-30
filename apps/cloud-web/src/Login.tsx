import { useEffect, useState } from 'react';
import { Building2, GitBranch, Loader2 } from 'lucide-react';
import { ssoStartUrl } from './api';
import type { AuthMethods } from './api';

export function Login({
  methods,
  initialError = null,
  onLogin,
  onSetup,
}: {
  methods: AuthMethods;
  initialError?: string | null;
  onLogin: (username: string, password: string) => Promise<string | null>;
  /** 全新安装时创建第一个管理员账号 */
  onSetup?: (username: string, displayName: string, password: string) => Promise<string | null>;
}) {
  const [username, setUsername] = useState('');
  const [displayName, setDisplayName] = useState('');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [error, setError] = useState<string | null>(initialError);
  const [busy, setBusy] = useState(false);
  const [leaving, setLeaving] = useState(false);

  useEffect(() => setError(initialError), [initialError]);

  const sso = methods.sso;
  // 一个账号都没有时谁也登录不了：直接让第一个人建管理员账号
  const setup = Boolean(methods.needs_setup && onSetup);
  const canSubmit = setup
    ? username.trim().length >= 2 && password.length >= 8 && password === confirm
    : Boolean(username.trim() && password);

  return (
    <div className="login-page">
      <form
        className="login-card"
        onSubmit={async (e) => {
          e.preventDefault();
          if (!canSubmit) return;
          setBusy(true);
          setError(
            setup && onSetup
              ? await onSetup(username.trim(), displayName.trim(), password)
              : await onLogin(username.trim(), password)
          );
          setBusy(false);
        }}
      >
        <div className="login-brand">
          <span className="brand-mark" aria-hidden="true">
            <GitBranch size={15} strokeWidth={2.4} />
          </span>
          <span className="brand-name">BitAgent</span>
        </div>
        <h1>{setup ? '创建管理员账号' : '登录'}</h1>
        {setup && (
          <p className="muted form-hint">
            这是全新安装，还没有任何账号。先建第一个账号：它是平台管理员，之后用它新建项目、添加成员。
          </p>
        )}
        {sso && !setup && (
          <a
            className="btn primary login-submit login-sso"
            href={ssoStartUrl(window.location.pathname + window.location.search)}
            aria-disabled={leaving || undefined}
            onClick={() => setLeaving(true)}
          >
            {leaving ? <Loader2 size={14} className="spin" /> : <Building2 size={14} />}
            使用{sso.name}登录
          </a>
        )}
        {sso && methods.password && !setup && (
          <div className="login-or" aria-hidden="true">
            <span>或用本地账号</span>
          </div>
        )}
        {methods.password && (
          <>
            <div className="field">
              <label htmlFor="login-user">用户名</label>
              <input
                id="login-user"
                autoComplete="username"
                autoFocus={!sso || setup}
                placeholder={setup ? '字母、数字、下划线，例如 admin' : undefined}
                value={username}
                onChange={(e) => setUsername(e.target.value)}
              />
            </div>
            {setup && (
              <div className="field">
                <label htmlFor="login-name">名字（可选）</label>
                <input id="login-name" value={displayName} onChange={(e) => setDisplayName(e.target.value)} />
              </div>
            )}
            <div className="field">
              <label htmlFor="login-pass">密码{setup ? '（至少 8 位）' : ''}</label>
              <input
                id="login-pass"
                type="password"
                autoComplete={setup ? 'new-password' : 'current-password'}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </div>
            {setup && (
              <div className="field">
                <label htmlFor="login-pass2">再输一次密码</label>
                <input
                  id="login-pass2"
                  type="password"
                  autoComplete="new-password"
                  value={confirm}
                  onChange={(e) => setConfirm(e.target.value)}
                />
              </div>
            )}
          </>
        )}
        {setup && confirm && password !== confirm && <p className="login-error">两次输入的密码不一样</p>}
        {error && (
          <p className="login-error" role="alert">
            {error}
          </p>
        )}
        {methods.password && (
          <button
            type="submit"
            className={`btn ${sso && !setup ? 'ghost' : 'primary'} login-submit`}
            disabled={busy || !canSubmit}
          >
            {busy && <Loader2 size={14} className="spin" />}
            {setup ? '创建并进入' : '登录'}
          </button>
        )}
      </form>
    </div>
  );
}
