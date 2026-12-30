import { useState } from 'react';
import { Check, Loader2, Undo2 } from 'lucide-react';
import { personName, timeAgo } from './format';
import { Picker } from './Picker';
import { requirementsApi, type Requirement } from './requirementsApi';
import type { MemberItem } from './types';
import { useDraft } from './useDraft';

/** 需求做完后的验收：对照当初写的要求看一遍，通过才算完成，不通过就派人改。 */
export function AcceptBox({
  req,
  members,
  viewerId,
  canReview,
  notify,
  act,
  onOpenTask,
}: {
  req: Requirement;
  members: MemberItem[];
  viewerId: string;
  canReview: boolean;
  notify: (text: string, tone?: 'ok' | 'danger') => void;
  act: (fn: () => Promise<Requirement>, done: string) => Promise<boolean>;
  onOpenTask: (taskId: string) => void;
}) {
  const [mode, setMode] = useState<'' | 'pass' | 'back'>('');
  const [note, setNote] = useState('');
  // 没派出去之前记在本机：别人刚好也在操作、要重看一遍时，写好的话还在
  const [reason, setReason] = useDraft(`${viewerId}:req-back:${req.requirement_id}`);
  const [busy, setBusy] = useState(false);
  const devs = members.filter((m) => m.role !== 'viewer' && !m.disabled);
  // 默认交给原来做的人：他最清楚
  const doer = req.tasks.map((t) => t.assignee_id).find((u) => devs.some((d) => d.user_id === u)) ?? devs[0]?.user_id ?? '';
  const [who, setWho] = useState(doer);

  const isAuthor = req.author_id === viewerId;
  const author = personName(req.author_id, members);
  const authorHere = members.some((m) => m.user_id === req.author_id && !m.disabled);
  const merged = req.tasks.filter((t) => t.merged);
  const go = async (fn: () => Promise<Requirement>, done: string) => {
    setBusy(true);
    const ok = await act(fn, done);
    setBusy(false);
    return ok;
  };

  return (
    <section className="accept-box" aria-labelledby="accept-title">
      <div>
        <h2 id="accept-title">{isAuthor || (!authorHere && canReview) ? '做完了，等你验收' : `做完了，等 ${authorHere ? author : '维护者'} 验收`}</h2>
        <p className="muted form-hint">
          任务都合并了，但合起来是不是你要的，得有人看一遍。先在最新版本上实际用一用，再对照上面的要求。
        </p>
      </div>
      {merged.length > 0 && (
        <ul className="accept-tasks" aria-label="实际改了什么">
          {merged.map((t) => (
            <li key={t.task_id}>
              <Check size={14} aria-hidden="true" />
              <div>
                <button type="button" className="link" onClick={() => onOpenTask(t.task_id)}>
                  {t.title}
                </button>
                {t.change && <p className="muted" title={t.change}>{t.change}</p>}
              </div>
            </li>
          ))}
        </ul>
      )}

      {(isAuthor || canReview) && mode === '' && (
        <div className="rq-actions">
          <button type="button" className="btn primary" onClick={() => setMode('pass')}>
            <Check size={14} />
            验收通过
          </button>
          <button type="button" className="btn" onClick={() => setMode('back')}>
            <Undo2 size={14} />
            不对，还要改
          </button>
          {!isAuthor && authorHere && (
            <button
              type="button"
              className="link"
              onClick={async () => {
                try {
                  await requirementsApi.nudge(req.requirement_id);
                  notify(`已提醒 ${author} 来验收`);
                } catch (e) {
                  notify((e as Error).message, 'danger');
                }
              }}
            >
              催 {author} 验收
            </button>
          )}
        </div>
      )}

      {mode === 'pass' && (
        <form
          className="accept-form"
          onSubmit={(e) => {
            e.preventDefault();
            void go(() => requirementsApi.accept(req.requirement_id, req.version, note.trim()), '验收通过，这个需求完成了');
          }}
        >
          <div className="field">
            <label htmlFor="accept-note">怎么验的（可不填）</label>
            <input id="accept-note" autoFocus maxLength={500} placeholder="例如：用过期的券试了，选不了" value={note} onChange={(e) => setNote(e.target.value)} />
          </div>
          <div className="form-actions">
            <button type="button" className="btn ghost" onClick={() => setMode('')}>
              取消
            </button>
            <button type="submit" className="btn primary" disabled={busy}>
              {busy && <Loader2 size={14} className="spin" />}
              确认通过
            </button>
          </div>
        </form>
      )}

      {mode === 'back' && (
        <form
          className="accept-form"
          onSubmit={async (e) => {
            e.preventDefault();
            const sent = await go(
              () => requirementsApi.sendBack(req.requirement_id, req.version, reason.trim(), who),
              `已派给 ${personName(who, members)} 修改，改完合并后会再请人验收`
            );
            if (sent) setReason('');
          }}
        >
          <div className="field">
            <label htmlFor="accept-reason">哪里不对，应该是什么样</label>
            <textarea
              id="accept-reason"
              rows={3}
              autoFocus
              maxLength={2000}
              placeholder="例如：过期的券还能选。应该变灰，点了没反应，并写上“已过期”"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
            />
          </div>
          <div className="rq-inline">
            <span className="muted">交给谁改</span>
            <Picker label="交给谁改" value={who} options={devs.map((m) => ({ value: m.user_id, label: personName(m.user_id, members) }))} onChange={setWho} />
          </div>
          <div className="form-actions">
            <button type="button" className="btn ghost" onClick={() => setMode('')}>
              取消
            </button>
            <button type="submit" className="btn primary" disabled={busy || !who || reason.trim().length < 4}>
              {busy && <Loader2 size={14} className="spin" />}
              派出去改
            </button>
          </div>
        </form>
      )}
    </section>
  );
}

/** 已经验收过：谁、什么时候 */
export function acceptedText(req: Requirement, members: MemberItem[]): string {
  if (req.stage !== 'ACCEPTED' || !req.accepted_by) return '';
  return `${personName(req.accepted_by, members)} ${timeAgo(req.accepted_at ?? '')}验收通过`;
}
