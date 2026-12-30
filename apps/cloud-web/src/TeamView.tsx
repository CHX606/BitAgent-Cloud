import { useState } from 'react';
import { Check, Pencil, Plus, X } from 'lucide-react';
import { personName, timeAgo } from './format';
import type { MemberItem, TeamMemory } from './types';
import { Empty } from './ui';

/** 哪些任务碰到过这件事：审核的人点进去就能看到当时的情况 */
function SeenIn({ m, onOpenTask }: { m: TeamMemory; onOpenTask?: (id: string) => void }) {
  const [all, setAll] = useState(false);
  const tasks = m.seen_in ?? [];
  if (!tasks.length) return null;
  const shown = all ? tasks : tasks.slice(0, 3);
  return (
    <ul className="seen-in" aria-label="碰到过的任务">
      {shown.map((t) => (
        <li key={t.task_id}>
          <button type="button" className="link" onClick={() => onOpenTask?.(t.task_id)}>
            {t.title}
          </button>
        </li>
      ))}
      {tasks.length > shown.length && (
        <li>
          <button type="button" className="link" onClick={() => setAll(true)}>
            还有 {tasks.length - shown.length} 个
          </button>
        </li>
      )}
    </ul>
  );
}

/** 发布前把措辞改好：AI 总结的话往往不够直接 */
function EditForm({
  m,
  busy,
  onSave,
  onCancel,
}: {
  m: TeamMemory;
  busy: boolean;
  onSave: (title: string, content: string) => void;
  onCancel: () => void;
}) {
  const [title, setTitle] = useState(m.title);
  const [content, setContent] = useState(m.content);
  return (
    <form
      className="memory-form memory-edit"
      onSubmit={(e) => {
        e.preventDefault();
        onSave(title.trim(), content.trim());
      }}
    >
      <div className="field">
        <label htmlFor={`edit-title-${m.memory_id}`}>标题</label>
        <input id={`edit-title-${m.memory_id}`} autoFocus required minLength={2} maxLength={160} value={title} onChange={(e) => setTitle(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor={`edit-content-${m.memory_id}`}>内容</label>
        <textarea id={`edit-content-${m.memory_id}`} required minLength={4} maxLength={3000} rows={4} value={content} onChange={(e) => setContent(e.target.value)} />
      </div>
      <div className="form-actions">
        <button type="button" className="btn ghost" onClick={onCancel}>
          取消
        </button>
        <button type="submit" className="btn primary" disabled={busy}>
          发布
        </button>
      </div>
    </form>
  );
}

export function TeamView({
  memories,
  members,
  viewerId,
  canReview,
  canDraft,
  busy,
  onReview,
  onRejectAll,
  onCreate,
  onOpenTask,
}: {
  memories: TeamMemory[];
  members: MemberItem[];
  viewerId: string;
  canReview: boolean;
  canDraft: boolean;
  busy: string | null;
  onReview: (m: TeamMemory, action: 'approve' | 'reject', edit?: { title: string; content: string }) => Promise<void> | void;
  /** 一次清掉剩下的 */
  onRejectAll?: (items: TeamMemory[]) => Promise<void>;
  onCreate: (title: string, content: string, moduleTag: string) => Promise<boolean>;
  onOpenTask?: (taskId: string) => void;
}) {
  const [editing, setEditing] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [clearing, setClearing] = useState(false);
  const [title, setTitle] = useState('');
  const [content, setContent] = useState('');
  const [tag, setTag] = useState('');

  // 碰到的次数多的排前面：最值得先看
  const pending = memories.filter((m) => m.status === 'PENDING_REVIEW').sort((a, b) => (b.seen ?? 0) - (a.seen ?? 0));
  const observed = memories.filter((m) => m.status === 'OBSERVED');
  const live = memories.filter((m) => m.status === 'PUBLISHED' || m.status === 'ACTIVE');
  // 项目里没有别的维护者时，自己提交的规范自己发布，否则一个人的项目永远发布不了
  const soleReviewer = !members.some(
    (m) => m.user_id !== viewerId && !m.disabled && (m.role === 'owner' || m.role === 'maintainer')
  );
  const selfBlocked = (m: TeamMemory) => (m.origin ?? 'human') === 'human' && m.author_id === viewerId && !soleReviewer;
  const rejected = memories.filter((m) => m.status === 'REJECTED');
  const reviewHint = canReview ? undefined : '需要维护者或所有者权限';

  const from = (m: TeamMemory) => {
    if (m.origin === 'incident') return `事故记录 · ${personName(m.author_id, members)} 撤回合并时留下`;
    if (m.origin === 'agent') return m.from_feedback ? 'AI 根据审批意见总结' : 'AI 总结';
    return personName(m.author_id, members);
  };

  const row = (m: TeamMemory, actions: React.ReactNode) => (
    <li key={m.memory_id} className="memory">
      {editing === m.memory_id ? (
        <EditForm
          m={m}
          busy={Boolean(busy)}
          onCancel={() => setEditing(null)}
          onSave={async (title, content) => {
            await onReview(m, 'approve', { title, content });
            setEditing(null);
          }}
        />
      ) : (
        <>
          <div className="memory-main">
            <div className="memory-title">
              <strong>{m.title}</strong>
              {(m.seen ?? 0) > 1 && <span className="tag">{m.seen} 个任务碰到过</span>}
              {!['core', 'general'].includes(m.module_tag) && <span className="tag subtle">{m.module_tag}</span>}
            </div>
            <p className="prose">{m.content}</p>
            <div className="memory-meta muted">
              {from(m)} · {timeAgo(m.updated_at)}
            </div>
            <SeenIn m={m} onOpenTask={onOpenTask} />
            {m.status === 'PUBLISHED' && m.applied === false && (
              <p className="warn-text">生效的规范太多，这条没有交给 Agent。停用几条不需要的，它就会生效。</p>
            )}
          </div>
          {actions && <div className="memory-actions">{actions}</div>}
        </>
      )}
    </li>
  );

  const publishBlocked = (m: TeamMemory) => !canReview || selfBlocked(m) || Boolean(busy);
  const publishHint = (m: TeamMemory) => (selfBlocked(m) ? '不能发布自己提交的规范，需要另一位维护者审核' : reviewHint);

  return (
    <div className="page">
      <header className="page-head">
        <h1>团队规范</h1>
        <button
          type="button"
          className="btn"
          data-guide="team-head"
          disabled={!canDraft}
          title={canDraft ? undefined : '只读成员不能提交规范'}
          onClick={() => setAdding((v) => !v)}
        >
          <Plus size={14} />
          提交新规范
        </button>
      </header>

      {adding && (
        <form
          className="memory-form"
          onSubmit={async (e) => {
            e.preventDefault();
            if (await onCreate(title.trim(), content.trim(), tag.trim() || 'general')) {
              setTitle('');
              setContent('');
              setAdding(false);
            }
          }}
        >
          <div className="field-row">
            <div className="field grow">
              <label htmlFor="mem-title">标题</label>
              <input
                id="mem-title"
                required
                minLength={2}
                value={title}
                placeholder="金额计算统一保留两位小数"
                onChange={(e) => setTitle(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="mem-tag">模块</label>
              <input id="mem-tag" placeholder="general" value={tag} onChange={(e) => setTag(e.target.value)} />
            </div>
          </div>
          <div className="field">
            <label htmlFor="mem-content">内容</label>
            <textarea
              id="mem-content"
              required
              minLength={4}
              rows={3}
              value={content}
              placeholder="所有返回金额的函数在出口处 round(x, 2)，中间计算不做舍入。"
              onChange={(e) => setContent(e.target.value)}
            />
          </div>
          <div className="form-actions">
            <button type="button" className="btn ghost" onClick={() => setAdding(false)}>
              取消
            </button>
            <button type="submit" className="btn primary" disabled={busy === 'memory-create'}>
              提交审核
            </button>
          </div>
        </form>
      )}

      <section className="section">
        <h2>
          待审核 <span className="count">{pending.length}</span>
        </h2>
        {pending.length > 0 && (
          <p className="review-note">
            {canReview ? '发布后，Agent 每次写代码前都会先读一遍。' : '维护者审核后才会对之后的任务生效。'}
          </p>
        )}
        {canReview && onRejectAll && pending.length > 3 && (
          <div className="review-actions">
            {clearing ? (
              <>
                <button
                  type="button"
                  className="btn danger"
                  disabled={Boolean(busy)}
                  onClick={async () => {
                    await onRejectAll(pending);
                    setClearing(false);
                  }}
                >
                  确认：{pending.length} 条都不采纳
                </button>
                <button type="button" className="btn ghost" onClick={() => setClearing(false)}>
                  取消
                </button>
              </>
            ) : (
              <button type="button" className="btn ghost" disabled={Boolean(busy)} onClick={() => setClearing(true)}>
                剩下的全部不采纳
              </button>
            )}
          </div>
        )}
        {pending.length === 0 ? (
          <Empty title="没有待审核的规范">AI 在两个以上任务里碰到同一件事，或者审批人指出了团队约定，会在这里提出来。</Empty>
        ) : (
          <ul className="memories">
            {pending.map((m) =>
              row(
                m,
                <>
                  {/* 事故底稿里还留着“请补充”，要写完才能发布 */}
                  {m.origin !== 'incident' && (
                    <button
                      type="button"
                      className="btn primary"
                      disabled={publishBlocked(m)}
                      title={publishHint(m)}
                      onClick={() => void onReview(m, 'approve')}
                    >
                      <Check size={14} />
                      发布
                    </button>
                  )}
                  <button type="button" className="btn" disabled={publishBlocked(m)} title={publishHint(m)} onClick={() => setEditing(m.memory_id)}>
                    <Pencil size={14} />
                    {m.origin === 'incident' ? '补写后发布' : '改一改'}
                  </button>
                  <button
                    type="button"
                    className="btn ghost"
                    disabled={!canReview || Boolean(busy)}
                    title={reviewHint}
                    onClick={() => void onReview(m, 'reject')}
                  >
                    <X size={14} />
                    不采纳
                  </button>
                </>
              )
            )}
          </ul>
        )}
      </section>

      <section className="section">
        <h2>
          生效中 <span className="count">{live.length}</span>
        </h2>
        {live.length === 0 ? (
          <Empty title="还没有生效的规范" />
        ) : (
          <ul className="memories">
            {live.map((m) =>
              row(
                m,
                <button type="button" className="btn ghost" disabled={!canReview || Boolean(busy)} title={reviewHint} onClick={() => void onReview(m, 'reject')}>
                  停用
                </button>
              )
            )}
          </ul>
        )}
      </section>

      {observed.length > 0 && (
        <details className="section more-memories">
          <summary>
            还在观察 <span className="count">{observed.length}</span>
          </summary>
          <p className="review-note">只在一个任务里出现过。别的任务也碰到时会自动移到待审核，60 天没再出现就清掉，不用管。</p>
          <ul className="memories">
            {observed.map((m) =>
              row(
                m,
                <button type="button" className="btn ghost" disabled={publishBlocked(m)} title={publishHint(m)} onClick={() => setEditing(m.memory_id)}>
                  现在就发布
                </button>
              )
            )}
          </ul>
        </details>
      )}

      {rejected.length > 0 && (
        <details className="section more-memories">
          <summary>
            未采纳或已停用 <span className="count">{rejected.length}</span>
          </summary>
          <ul className="memories dim">
            {rejected.map((m) =>
              row(
                m,
                <button type="button" className="btn ghost" disabled={publishBlocked(m)} title={publishHint(m)} onClick={() => void onReview(m, 'approve')}>
                  重新启用
                </button>
              )
            )}
          </ul>
        </details>
      )}
    </div>
  );
}
