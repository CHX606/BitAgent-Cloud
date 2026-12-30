import { useEffect, useRef, useState } from 'react';
import { Building2, GitBranch, Loader2 } from 'lucide-react';
import { cloudApi, ssoStartUrl } from './api';
import type { AuthMethods, InviteInfo, Me } from './api';
import { ROLE_DOES, ROLE_LABEL } from './format';

const KEY = 'ba-invite';

/** 邀请令牌放在网址的 # 后面，不会发给服务器，也就不会留在访问日志里。 */
export function inviteUrl(token: string): string {
  return `${window.location.origin}/#invite=${token}`;
}

/** 取出网址里的令牌并从地址栏抹掉；去公司登录页绕一圈回来也还在。 */
export function takeInviteToken(): string | null {
  const m = /^#invite=([\w-]{10,100})$/.exec(window.location.hash);
  try {
    if (m) {
      sessionStorage.setItem(KEY, m[1]);
      window.history.replaceState(null, '', window.location.pathname + window.location.search);
    }
    return m?.[1] ?? sessionStorage.getItem(KEY);
  } catch {
    return m?.[1] ?? null;
  }
}

export function forgetInvite() {
  try {
    sessionStorage.removeItem(KEY);
  } catch {
    // 记不住也就不用清
  }
}

const errText = (e: unknown) => (e instanceof Error ? e.message : String(e));

export function InvitePage({
  token,
  account,
  methods,
  onLogin,
  onLogout,
  onJoined,
  onClose,
}: {
  token: string;
  account: Me | null;
  methods: AuthMethods;
  /** 返回失败原因 */
  onLogin: (username: string, password: string) => Promise<string | null>;
  onLogout: () => Promise<void>;
  onJoined: (projectId: string, me?: Me) => Promise<void> | void;
  /** 链接失效，或者不想加入 */
  onClose: () => void;
}) {
  const [info, setInfo] = useState<InviteInfo | null>(null);
  const [dead, setDead] = useState<string | null>(null);
  const [mode, setMode] = useState<'new' | 'login'>(methods.password ? 'new' : 'login');
  const [name, setName] = useState('');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let gone = false;
    cloudApi
      .lookInvite(token)
      .then((i) => !gone && setInfo(i))
      .catch((e) => !gone && setDead(errText(e)));
    return () => {
      gone = true;
    };
  }, [token]);

  const run = async (fn: () => Promise<string | null | void>) => {
    setBusy(true);
    setError(null);
    try {
      setError((await fn()) ?? null);
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  };
  const join = async () => {
    const r = await cloudApi.joinInvite(token);
    await onJoined(r.project_id);
  };

  // 在这一页登录的人就是来加入的，登录完直接加入，不用再点一次
  const joinAfterLogin = useRef(false);
  useEffect(() => {
    if (!account || !joinAfterLogin.current) return;
    joinAfterLogin.current = false;
    void run(join);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [account]);

  const brand = (
    <div className="login-brand">
      <span className="brand-mark" aria-hidden="true">
        <GitBranch size={15} strokeWidth={2.4} />
      </span>
      <span className="brand-name">BitAgent</span>
    </div>
  );

  if (dead) {
    return (
      <div className="login-page">
        <div className="login-card">
          {brand}
          <h1>链接用不了</h1>
          <p className="muted invite-lead">{dead}</p>
          <button type="button" className="btn primary login-submit" onClick={onClose}>
            {account ? '进入 BitAgent' : '去登录'}
          </button>
        </div>
      </div>
    );
  }
  if (!info) return <div className="login-page" aria-busy="true" />;

  const lead = (
    <>
      <h1>加入 {info.project_name}</h1>
      <p className="muted invite-lead">
        <strong>{info.inviter}</strong> 邀请你以<strong>{ROLE_LABEL[info.role]}</strong>的身份加入，{ROLE_DOES[info.role]}。
      </p>
    </>
  );
  const problem = error && (
    <p className="login-error" role="alert">
      {error}
    </p>
  );

  if (account) {
    return (
      <div className="login-page">
        <div className="login-card">
          {brand}
          {lead}
          {problem}
          <button type="button" className="btn primary login-submit" disabled={busy} onClick={() => void run(join)}>
            {busy && <Loader2 size={14} className="spin" />}以 {account.user.display_name || account.user.username} 加入
          </button>
          <div className="invite-switch">
            <button type="button" className="link" disabled={busy} onClick={() => void run(onLogout)}>
              不是我，换个账号
            </button>
            <button type="button" className="link" disabled={busy} onClick={onClose}>
              先不加入
            </button>
          </div>
        </div>
      </div>
    );
  }

  const isNew = mode === 'new';
  const ready = username.trim().length >= 2 && (isNew ? name.trim() && password.length >= 8 : password);
  return (
    <div className="login-page">
      <form
        className="login-card"
        onSubmit={(e) => {
          e.preventDefault();
          if (!ready) return;
          void run(async () => {
            if (isNew) {
              const r = await cloudApi.registerByInvite({ token, username: username.trim(), display_name: name.trim(), password });
              await onJoined(r.project_id, r);
              return null;
            }
            joinAfterLogin.current = true;
            const problemText = await onLogin(username.trim(), password);
            if (problemText) joinAfterLogin.current = false;
            return problemText;
          });
        }}
      >
        {brand}
        {lead}
        {methods.sso && (
          <a className="btn primary login-submit login-sso" href={ssoStartUrl('/')}>
            <Building2 size={14} />
            使用{methods.sso.name}登录后加入
          </a>
        )}
        {methods.sso && methods.password && (
          <div className="login-or" aria-hidden="true">
            <span>或用本地账号</span>
          </div>
        )}
        {methods.password && (
          <>
            {isNew && (
              <div className="field">
                <label htmlFor="iv-name">你的名字</label>
                <input id="iv-name" autoFocus autoComplete="name" maxLength={120} placeholder="同事看到的名字，例如 李娜" value={name} onChange={(e) => setName(e.target.value)} />
              </div>
            )}
            <div className="field">
              <label htmlFor="iv-user">{isNew ? '登录账号' : '账号'}</label>
              <input
                id="iv-user"
                autoComplete="username"
                maxLength={64}
                placeholder={isNew ? '字母或数字，例如 lina' : undefined}
                value={username}
                onChange={(e) => setUsername(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="iv-pass">{isNew ? '设一个密码（至少 8 位）' : '密码'}</label>
              <input id="iv-pass" type="password" autoComplete={isNew ? 'new-password' : 'current-password'} value={password} onChange={(e) => setPassword(e.target.value)} />
            </div>
            {problem}
            <button type="submit" className={`btn ${methods.sso ? '' : 'primary'} login-submit`} disabled={busy || !ready}>
              {busy && <Loader2 size={14} className="spin" />}
              {isNew ? '加入' : '登录并加入'}
            </button>
            <div className="invite-switch">
              <button
                type="button"
                className="link"
                onClick={() => {
                  setMode(isNew ? 'login' : 'new');
                  setError(null);
                  setPassword('');
                }}
              >
                {isNew ? '我已经有账号' : '我还没有账号'}
              </button>
            </div>
          </>
        )}
      </form>
    </div>
  );
}
