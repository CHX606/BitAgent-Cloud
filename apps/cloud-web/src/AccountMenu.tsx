import { useEffect, useRef, useState } from 'react';
import { Bell, ChevronDown, LogOut, ShieldCheck } from 'lucide-react';
import { Avatar } from './ui';

/** 顶栏账号菜单：显示当前登录的人和角色，提供退出登录。 */
export function AccountMenu({
  name,
  role,
  detail,
  onSettings,
  onAdmin,
  onLogout,
}: {
  name: string;
  role: string;
  detail?: string;
  onSettings: () => void;
  /** 平台管理员才有 */
  onAdmin?: () => void;
  onLogout: () => void;
}) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const btnRef = useRef<HTMLButtonElement | null>(null);
  const itemRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    if (!open) return;
    itemRef.current?.focus();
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

  return (
    <div className="user-menu" ref={rootRef}>
      <button
        ref={btnRef}
        type="button"
        className="user-btn"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={`${name}，${role}`}
        onClick={() => setOpen((v) => !v)}
      >
        <Avatar name={name} size={26} />
        <span className="user-text">
          <span className="user-name">{name}</span>
          <span className="user-role">{role}</span>
        </span>
        <ChevronDown size={14} className={`user-chev${open ? ' open' : ''}`} aria-hidden="true" />
      </button>
      {open && (
        <div
          className="menu"
          role="menu"
          aria-label="账号"
          onKeyDown={(e) => {
            if (e.key === 'Escape') {
              e.preventDefault();
              close();
            } else if (e.key === 'Tab') {
              setOpen(false);
            } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
              e.preventDefault();
              const all = Array.from(
                (e.currentTarget as HTMLElement).querySelectorAll<HTMLButtonElement>('[role="menuitem"]')
              );
              const i = all.indexOf(document.activeElement as HTMLButtonElement);
              all[(i + (e.key === 'ArrowDown' ? 1 : -1) + all.length) % all.length]?.focus();
            }
          }}
        >
          <div className="menu-account">
            <Avatar name={name} size={32} />
            <div className="menu-account-text">
              <div className="user-name">{name}</div>
              <div className="user-role">{role}</div>
              {detail && (
                <div className="menu-account-detail" title={detail}>
                  {detail}
                </div>
              )}
            </div>
          </div>
          <div className="menu-sep" role="separator" />
          <button
            ref={itemRef}
            type="button"
            role="menuitem"
            className="menu-item"
            onClick={() => {
              setOpen(false);
              onSettings();
            }}
          >
            <Bell size={15} aria-hidden="true" />
            <span className="user-text">账号设置</span>
          </button>
          {onAdmin && (
            <button
              type="button"
              role="menuitem"
              className="menu-item"
              onClick={() => {
                setOpen(false);
                onAdmin();
              }}
            >
              <ShieldCheck size={15} aria-hidden="true" />
              <span className="user-text">账号管理</span>
            </button>
          )}
          <button
            type="button"
            role="menuitem"
            className="menu-item"
            onClick={() => {
              setOpen(false);
              onLogout();
            }}
          >
            <LogOut size={15} aria-hidden="true" />
            <span className="user-text">退出登录</span>
          </button>
        </div>
      )}
    </div>
  );
}
