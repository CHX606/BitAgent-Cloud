import { useEffect, useRef, useState } from 'react';
import { Check, ChevronsUpDown, Plus } from 'lucide-react';
import { ROLE_LABEL } from './format';

export interface ProjectRef {
  project_id: string;
  name: string;
  role: string;
  archived_at?: string | null;
}

/** 顶栏的项目切换：列出我加入的项目；平台管理员可以新建项目。 */
export function ProjectSwitcher({
  projects,
  current,
  canCreate,
  onOpen,
  onSwitch,
  onCreate,
}: {
  projects: ProjectRef[];
  current: string | null;
  canCreate: boolean;
  onOpen: () => void;
  onSwitch: (projectId: string) => void;
  onCreate: () => void;
}) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const btnRef = useRef<HTMLButtonElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const items = listRef.current?.querySelectorAll<HTMLButtonElement>('[role^="menuitem"]');
    const cur = Array.from(items ?? []).find((b) => b.getAttribute('aria-checked') === 'true');
    (cur ?? items?.[0])?.focus();
    const onDown = (e: MouseEvent) => {
      if (!rootRef.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener('mousedown', onDown);
    return () => document.removeEventListener('mousedown', onDown);
  }, [open]);

  const close = () => {
    setOpen(false);
    btnRef.current?.focus();
  };
  const name = projects.find((p) => p.project_id === current)?.name ?? '选择项目';

  return (
    <div className="picker project-switch" ref={rootRef}>
      <button
        ref={btnRef}
        type="button"
        className="project-btn"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={`当前项目：${name}，切换项目`}
        onClick={() => {
          if (!open) onOpen();
          setOpen((v) => !v);
        }}
      >
        <span className="project-name">{name}</span>
        <ChevronsUpDown size={13} aria-hidden="true" />
      </button>
      {open && (
        <div
          ref={listRef}
          className="menu picker-menu project-menu"
          role="menu"
          aria-label="切换项目"
          onKeyDown={(e) => {
            if (e.key === 'Escape') {
              e.preventDefault();
              close();
            } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
              e.preventDefault();
              const all = Array.from(listRef.current?.querySelectorAll<HTMLButtonElement>('[role^="menuitem"]') ?? []);
              const i = all.indexOf(document.activeElement as HTMLButtonElement);
              all[(i + (e.key === 'ArrowDown' ? 1 : -1) + all.length) % all.length]?.focus();
            } else if (e.key === 'Tab') {
              setOpen(false);
            }
          }}
        >
          {projects.length === 0 && <div className="menu-note muted">还没有加入任何项目</div>}
          {projects.map((p) => (
            <button
              key={p.project_id}
              type="button"
              role="menuitemradio"
              aria-checked={p.project_id === current}
              className="menu-item"
              onClick={() => {
                close();
                if (p.project_id !== current) onSwitch(p.project_id);
              }}
            >
              <span className="user-text">
                <span className="user-name">{p.name}</span>
                <span className="user-role">
                  {ROLE_LABEL[p.role] ?? p.role}
                  {p.archived_at ? ' · 已归档' : ''}
                </span>
              </span>
              {p.project_id === current && <Check size={14} className="menu-check" aria-hidden="true" />}
            </button>
          ))}
          {canCreate && (
            <>
              <div className="menu-sep" role="separator" />
              <button
                type="button"
                role="menuitem"
                className="menu-item"
                onClick={() => {
                  close();
                  onCreate();
                }}
              >
                <Plus size={15} aria-hidden="true" />
                <span className="user-text">新建项目</span>
              </button>
            </>
          )}
        </div>
      )}
    </div>
  );
}

/** 从仓库地址或名称猜一个项目编号，省得自己想；中文名猜不出来就给一个随机的。 */
export function suggestId(name: string, source: string, fallback: string): string {
  const slug = (v: string) =>
    v
      .toLowerCase()
      .replace(/[^a-z0-9_-]+/g, '-')
      .replace(/^[-_]+|[-_]+$/g, '')
      .slice(0, 64);
  const own = slug(repoName(source)) || slug(name);
  return own.length >= 2 ? own : name.trim() ? fallback : '';
}

export function repoName(source: string): string {
  return (source.trim().replace(/[\\/]+$/, '').split(/[\\/:]/).pop() ?? '').replace(/\.git$/, '');
}

/** 新建项目（平台管理员）。创建人自动成为项目所有者。 */
export function NewProjectView({
  onCreate,
  onExample,
  onCancel,
}: {
  onCreate: (projectId: string, name: string, sourceRepo: string, repoToken: string) => Promise<boolean>;
  /** 建一个带代码的练手项目 */
  onExample: () => Promise<void>;
  onCancel: () => void;
}) {
  // null 表示还没手动改过：跟着仓库地址和名称自动填
  const [typedId, setPid] = useState<string | null>(null);
  const [typedName, setName] = useState<string | null>(null);
  const [fallbackId] = useState(() => `project-${Math.random().toString(36).slice(2, 6).padEnd(4, '0')}`);
  const [source, setSource] = useState('');
  const [token, setToken] = useState('');
  const [busy, setBusy] = useState(false);
  const name = typedName ?? repoName(source);
  const pid = typedId ?? suggestId(name, source, fallbackId);
  return (
    <div className="page">
      <header className="page-head">
        <h1>新建项目</h1>
      </header>
      <p className="muted np-lead">一个项目就是一份代码。AI 在里面改代码，你和同事在里面派活、审核。</p>
      <div className="np-example">
        <div>
          <strong>手上没有合适的代码？</strong>
          <p className="muted form-hint">用示例项目：一个很小的商店结算程序，里面留了个真毛病，第一个任务也写好了，点一下就能看 AI 把它修好。</p>
        </div>
        <button
          type="button"
          className="btn"
          disabled={busy}
          onClick={async () => {
            setBusy(true);
            await onExample();
            setBusy(false);
          }}
        >
          用示例项目
        </button>
      </div>
      <form
        className="memory-form"
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          await onCreate(pid.trim(), name.trim(), source.trim(), token.trim());
          setBusy(false);
        }}
      >
        <div className="field">
          <label htmlFor="np-source">代码在哪里（没有就空着）</label>
          <input
            id="np-source"
            data-guide="np-source"
            className="mono"
            maxLength={500}
            placeholder="https://github.com/…，或服务器上的仓库路径"
            value={source}
            onChange={(e) => setSource(e.target.value)}
          />
        </div>
        {source.trim().startsWith('https://') && (
          <div className="field">
            <label htmlFor="np-token">访问令牌（私有仓库才需要）</label>
            <input
              id="np-token"
              type="password"
              autoComplete="off"
              maxLength={500}
              placeholder="GitHub / GitLab 的个人访问令牌，要有读写代码的权限"
              value={token}
              onChange={(e) => setToken(e.target.value)}
            />
          </div>
        )}
        <p className="muted form-hint">
          会复制一份进来，不会动你原来的仓库；改好后可以一键推回去。空着就从零开始。
          {source.trim().startsWith('https://') && ' 令牌只存在服务器上，页面上看不到，也不会写进仓库。'}
        </p>
        <div className="field-row" data-guide="np-name">
          <div className="field grow">
            <label htmlFor="np-name">名称</label>
            <input id="np-name" required minLength={2} maxLength={120} value={name} onChange={(e) => setName(e.target.value)} />
          </div>
          <div className="field grow">
            <label htmlFor="np-id">编号（自动填好，用在网址里）</label>
            <input
              id="np-id"
              className="mono"
              required
              minLength={2}
              maxLength={64}
              pattern="[a-z0-9_\-]+"
              value={pid}
              onChange={(e) => setPid(e.target.value.toLowerCase())}
            />
          </div>
        </div>
        <p className="muted form-hint">编号只能用小写字母、数字、下划线和短横线，建好后不能改；名称以后随时能改。</p>
        <div className="form-actions">
          <button type="button" className="btn ghost" onClick={onCancel}>
            取消
          </button>
          <button type="submit" className="btn primary" data-guide="np-submit" disabled={busy}>
            {busy ? (source.trim() ? '正在复制仓库…' : '正在创建…') : '创建'}
          </button>
        </div>
      </form>
    </div>
  );
}
