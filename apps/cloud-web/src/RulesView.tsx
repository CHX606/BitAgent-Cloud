import { useState } from 'react';
import { Plus, Trash2 } from 'lucide-react';
import { personName } from './format';
import type { ApprovalRule, MemberItem } from './types';

export function RulesView({
  rules,
  members,
  canManage,
  busy,
  onCreate,
  onDelete,
}: {
  rules: ApprovalRule[];
  members: MemberItem[];
  canManage: boolean;
  busy: string | null;
  onCreate: (pattern: string, approverIds: string[], required: number) => Promise<boolean>;
  onDelete: (rule: ApprovalRule) => void;
}) {
  const [adding, setAdding] = useState(false);
  const [pattern, setPattern] = useState('');
  const [picked, setPicked] = useState<string[]>([]);
  const [required, setRequired] = useState(1);

  // 只读成员不能做审批人
  const candidates = members.filter((m) => m.role !== 'viewer');
  const maxRequired = Math.max(1, Math.min(5, picked.length || 3));
  const names = (ids: string[]) => ids.map((u) => personName(u, members)).join('、');

  const toggle = (id: string) => {
    setPicked((cur) => {
      const next = cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id];
      setRequired((r) => Math.min(r, Math.max(1, next.length || 3)));
      return next;
    });
  };

  const reset = () => {
    setPattern('');
    setPicked([]);
    setRequired(1);
    setAdding(false);
  };

  return (
    <section className="section">
      <header className="section-head">
        <h2>审批规则</h2>
        <button
          type="button"
          className="btn ghost"
          disabled={!canManage}
          title={canManage ? undefined : '只有项目所有者可以修改审批规则'}
          onClick={() => setAdding((v) => !v)}
        >
          <Plus size={14} />
          新增规则
        </button>
      </header>

      {adding && (
        <form
          className="memory-form"
          onSubmit={async (e) => {
            e.preventDefault();
            if (await onCreate(pattern.trim(), picked, required)) reset();
          }}
        >
          <div className="field">
            <label htmlFor="rule-pattern">目录或文件</label>
            <input
              id="rule-pattern"
              required
              className="mono"
              value={pattern}
              placeholder="src/payments/"
              onChange={(e) => setPattern(e.target.value)}
            />
          </div>
          <fieldset className="field">
            <legend>审批人</legend>
            <div className="pick-list">
              <span className="check pick">
                <input
                  id="rule-any"
                  type="checkbox"
                  checked={picked.length === 0}
                  onChange={() => setPicked([])}
                />
                <label htmlFor="rule-any">任意维护者</label>
              </span>
              {candidates.map((m) => (
                <span key={m.user_id} className="check pick">
                  <input
                    id={`rule-${m.user_id}`}
                    type="checkbox"
                    checked={picked.includes(m.user_id)}
                    onChange={() => toggle(m.user_id)}
                  />
                  <label htmlFor={`rule-${m.user_id}`}>{personName(m.user_id, members)}</label>
                </span>
              ))}
            </div>
          </fieldset>
          <fieldset className="field">
            <legend>需要几人批准</legend>
            <span className="versions stepper" role="group" aria-label="需要几人批准">
              {Array.from({ length: maxRequired }, (_, i) => i + 1).map((n) => (
                <button key={n} type="button" aria-pressed={n === required} onClick={() => setRequired(n)}>
                  {n}
                </button>
              ))}
            </span>
          </fieldset>
          <div className="form-actions">
            <button type="button" className="btn ghost" onClick={reset}>
              取消
            </button>
            <button type="submit" className="btn primary" disabled={busy === 'rule'}>
              保存
            </button>
          </div>
        </form>
      )}

      <ul className="rules">
        {rules.map((r) => (
          <li key={r.rule_id} className="rule">
            <span className="mono rule-path">{r.pattern}</span>
            <span className="rule-who">
              {r.approver_ids.length ? names(r.approver_ids) : '任意维护者'}
              <span className="muted"> · {r.required_approvals} 人批准</span>
            </span>
            {canManage && (
              <button
                type="button"
                className="icon-btn"
                aria-label={`删除规则 ${r.pattern}`}
                disabled={Boolean(busy)}
                onClick={() => onDelete(r)}
              >
                <Trash2 size={14} />
              </button>
            )}
          </li>
        ))}
        <li className="rule rule-default">
          <span className="rule-path">{rules.length ? '其他文件' : '所有文件'}</span>
          <span className="rule-who">
            任意维护者<span className="muted"> · 1 人批准</span>
          </span>
        </li>
      </ul>
    </section>
  );
}
