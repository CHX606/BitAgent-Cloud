import { useId, useState } from 'react';
import { Check } from 'lucide-react';
import { personName, timeAgo } from './format';
import { errorText, type ReviewComment } from './reviewApi';
import type { MemberItem } from './types';
import './review.css';

interface ComposeProps {
  label: string;
  /** 上次没写完的 */
  initial?: string;
  onDraft?: (text: string) => void;
  onSubmit: (text: string) => Promise<void>;
  onClose: () => void;
}

/** 某一行代码下面的意见，以及正在写的那一条。 */
export function LineThread({
  comments,
  members,
  viewerId,
  canWrite,
  onResolve,
  onRemove,
  compose,
}: {
  comments: ReviewComment[];
  members: MemberItem[];
  viewerId: string;
  canWrite: boolean;
  onResolve: (id: string, resolved: boolean) => Promise<void>;
  onRemove: (id: string) => Promise<void>;
  /** 有值表示正在这一行写意见 */
  compose?: ComposeProps;
}) {
  return (
    <div className="rv-thread">
      {comments.map((c) => (
        <CommentItem
          key={c.comment_id}
          comment={c}
          members={members}
          canResolve={canWrite}
          canRemove={canWrite && c.author_id === viewerId && !c.resolved_at}
          onResolve={onResolve}
          onRemove={onRemove}
        />
      ))}
      {compose && <CommentForm {...compose} />}
    </div>
  );
}

function CommentItem({
  comment: c,
  members,
  canResolve,
  canRemove,
  onResolve,
  onRemove,
}: {
  comment: ReviewComment;
  members: MemberItem[];
  canResolve: boolean;
  canRemove: boolean;
  onResolve: (id: string, resolved: boolean) => Promise<void>;
  onRemove: (id: string) => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [asking, setAsking] = useState(false);
  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    await fn();
    setBusy(false);
  };
  return (
    <article className="rv-comment" data-resolved={c.resolved_at ? true : undefined}>
      <header>
        <strong>{personName(c.author_id, members)}</strong>
        <time title={new Date(c.created_at).toLocaleString('zh-CN')}>{timeAgo(c.created_at)}</time>
        {c.resolved_at && (
          <span className="rv-done">
            <Check size={12} aria-hidden="true" /> {personName(c.resolved_by, members)} 标为已解决
          </span>
        )}
      </header>
      <p>{c.body}</p>
      {(canResolve || canRemove) && (
        <div className="rv-actions">
          {canResolve && !asking && (
            <button type="button" className="link" disabled={busy} onClick={() => void run(() => onResolve(c.comment_id, !c.resolved_at))}>
              {c.resolved_at ? '取消已解决' : '标为已解决'}
            </button>
          )}
          {canRemove && !asking && (
            <button type="button" className="link" disabled={busy} onClick={() => setAsking(true)}>
              删除
            </button>
          )}
          {canRemove && asking && (
            <>
              <button type="button" className="link rv-danger" autoFocus disabled={busy} onClick={() => void run(() => onRemove(c.comment_id))}>
                确认删除
              </button>
              <button type="button" className="link" onClick={() => setAsking(false)}>
                不删了
              </button>
            </>
          )}
        </div>
      )}
    </article>
  );
}

function CommentForm({ label, initial = '', onDraft, onSubmit, onClose }: ComposeProps) {
  const id = useId();
  const [text, setText] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const submit = async () => {
    if (!text.trim() || busy) return;
    setBusy(true);
    setError('');
    try {
      await onSubmit(text.trim()); // 成功后由上层收起
    } catch (e) {
      setError(errorText(e)); // 写好的字留着，不用重打
      setBusy(false);
    }
  };
  return (
    <form
      className="rv-form"
      onSubmit={(e) => {
        e.preventDefault();
        void submit();
      }}
    >
      <label htmlFor={id}>{label}</label>
      <textarea
        id={id}
        autoFocus={!initial}
        rows={2}
        maxLength={1000}
        value={text}
        onChange={(e) => {
          setText(e.target.value);
          onDraft?.(e.target.value);
        }}
        onKeyDown={(e) => {
          if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) void submit();
          if (e.key === 'Escape' && !text.trim()) onClose();
        }}
      />
      {error && (
        <p className="rv-error" role="alert">
          没保存上：{error}
        </p>
      )}
      <div className="rv-actions">
        <button type="submit" className="btn primary" disabled={!text.trim() || busy}>
          添加意见
        </button>
        <button type="button" className="btn ghost" onClick={onClose}>
          取消
        </button>
      </div>
    </form>
  );
}
