import { useCallback, useEffect, useState } from 'react';
import { Check, Copy } from 'lucide-react';
import { cloudApi } from './api';
import type { InviteItem, InviteRole } from './api';
import { copyText } from './CopyLink';
import { ROLE_DOES, ROLE_LABEL, personName, timeAgo } from './format';
import { inviteUrl } from './InvitePage';
import { Picker } from './Picker';
import type { MemberItem } from './types';

const ROLES = (['developer', 'maintainer', 'viewer'] as const).map((value) => ({ value: value as InviteRole, label: ROLE_LABEL[value] }));
const DAYS = [
  { value: '1', label: '1 天' },
  { value: '7', label: '7 天' },
  { value: '30', label: '30 天' },
];
const USES = [
  { value: '0', label: '不限人数' },
  { value: '1', label: '只能 1 个人用' },
];

function left(iso: string): string {
  const h = (Date.parse(iso) - Date.now()) / 3_600_000;
  return h >= 24 ? `${Math.round(h / 24)} 天后过期` : h >= 1 ? `${Math.round(h)} 小时后过期` : '不到 1 小时过期';
}

/** 生成邀请链接，发给同事自己注册加入。 */
export function InvitePanel({
  projectId,
  members,
  notify,
  onClose,
  onManual,
}: {
  projectId: string;
  members: MemberItem[];
  notify: (text: string, tone?: 'danger') => void;
  onClose: () => void;
  /** 改成手动加人 */
  onManual: () => void;
}) {
  const [role, setRole] = useState<InviteRole>('developer');
  const [days, setDays] = useState('7');
  const [uses, setUses] = useState('0');
  const [items, setItems] = useState<InviteItem[]>([]);
  const [made, setMade] = useState<{ id: string; url: string } | null>(null);
  const [copied, setCopied] = useState(false);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setItems((await cloudApi.listInvites(projectId)).items);
    } catch {
      // 列表读不出来不影响生成新链接
    }
  }, [projectId]);
  useEffect(() => void load(), [load]);

  const copy = async (url: string) => {
    if (await copyText(url)) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } else notify('没能复制，请选中链接手动复制', 'danger');
  };
  const create = async () => {
    setBusy(true);
    try {
      const r = await cloudApi.createInvite(projectId, { role, days: Number(days), max_uses: Number(uses) });
      const url = inviteUrl(r.token);
      setMade({ id: r.invite_id, url });
      await load();
    } catch (e) {
      notify(`没有生成：${(e as Error).message}`, 'danger');
    } finally {
      setBusy(false);
    }
  };
  const revoke = async (i: InviteItem) => {
    setBusy(true);
    try {
      setItems((await cloudApi.revokeInvite(projectId, i.invite_id)).items);
      if (made?.id === i.invite_id) setMade(null);
      notify('链接已作废，已经加入的人不受影响');
    } catch (e) {
      notify((e as Error).message, 'danger');
      await load();
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="memory-form invite-panel">
      <div>
        <strong>发个链接，让同事自己加入</strong>
        <p className="muted form-hint">对方点开后自己填名字、设密码，直接进到这个项目。已经有账号的登录一下就行。</p>
      </div>
      <div className="invite-options">
        <Picker label="加入后的角色" value={role} options={ROLES} onChange={setRole} />
        <Picker label="有效期" value={days} options={DAYS} onChange={setDays} />
        <Picker label="可用人数" value={uses} options={USES} onChange={setUses} />
        <button type="button" className="btn primary" disabled={busy} onClick={() => void create()}>
          生成链接
        </button>
      </div>
      <p className="muted form-hint">
        {ROLE_LABEL[role]}：{ROLE_DOES[role]}。
      </p>
      {made && (
        <div className="invite-made">
          <input aria-label="邀请链接" readOnly className="mono" value={made.url} onFocus={(e) => e.target.select()} />
          <button type="button" className="btn" onClick={() => void copy(made.url)}>
            {copied ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
            <span aria-live="polite">{copied ? '已复制' : '复制'}</span>
          </button>
          <p className="muted form-hint">离开这一页后就看不到完整链接了，忘了复制可以再生成一个。</p>
        </div>
      )}
      {items.length > 0 && (
        <ul className="invite-list" aria-label="还能用的链接">
          {items.map((i) => (
            <li key={i.invite_id}>
              <span>
                {ROLE_LABEL[i.role]}
                <span className="muted">
                  {' '}
                  · {i.uses ? `${i.uses} 人已加入` : '还没人用'}
                  {i.max_uses === 1 && '，只能 1 个人用'} · {left(i.expires_at)} · {personName(i.created_by, members)} {timeAgo(i.created_at)}生成
                </span>
              </span>
              <button type="button" className="link" disabled={busy} onClick={() => void revoke(i)}>
                作废
              </button>
            </li>
          ))}
        </ul>
      )}
      <div className="form-actions">
        <button type="button" className="link invite-manual" onClick={onManual}>
          改为手动添加
        </button>
        <button type="button" className="btn ghost" onClick={onClose}>
          收起
        </button>
      </div>
    </div>
  );
}
