import { useCallback, useEffect, useRef, useState } from 'react';
import { Bug as BugIcon } from 'lucide-react';
import { BUG_STATUS, SEVERITIES, bugsApi, severityLabel, type Bug, type BugSeverity } from './bugsApi';
import { STATUS, displayStatus, personName, timeAgo } from './format';
import { Picker } from './Picker';
import type { AgentTask, MemberItem } from './types';
import { useDraft } from './useDraft';
import './bugs.css';

const REFRESH_MS = 30_000;
const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

interface Props {
  task: AgentTask;
  members: MemberItem[];
  viewerId: string;
  canWrite: boolean;
  onChanged?: () => Promise<void> | void;
  onOpenTask?: (taskId: string) => void;
}

/** 缺陷：已合并的任务可以提，修复任务上显示它修的是哪个；其他任务什么都不显示，也不发请求 */
export function BugPanel(props: Props) {
  const merged = displayStatus(props.task) === 'MERGED';
  if (!merged && props.task.kind !== 'bug') return null;
  // 换任务时重新来过，不带着上一个任务没填完的表单
  return <Panel key={props.task.task_id} {...props} merged={merged} />;
}

function Panel({ task, members, viewerId, canWrite, onChanged, onOpenTask, merged }: Props & { merged: boolean }) {
  const [data, setData] = useState<{ bugs: Bug[]; fixFor: Bug | null } | null>(null);
  const [loadError, setLoadError] = useState('');
  const [adding, setAdding] = useState(false);
  const latest = useRef(0);

  const load = useCallback(async () => {
    const mine = ++latest.current;
    try {
      const r = await bugsApi.onTask(task.task_id);
      if (mine !== latest.current) return;
      setData({ bugs: r.bugs ?? [], fixFor: r.fix_for ?? null });
      setLoadError('');
    } catch (e) {
      if (mine === latest.current) setLoadError(message(e));
    }
  }, [task.task_id]);

  // 修复任务合并时这个任务本身没有变化，所以还要定时看一眼
  useEffect(() => {
    void load();
    const id = window.setInterval(() => {
      if (!document.hidden) void load();
    }, REFRESH_MS);
    return () => {
      latest.current += 1;
      window.clearInterval(id);
    };
  }, [load, task.status, task.updated_at]);

  const changed = async () => {
    await load();
    await onChanged?.();
  };

  if (!data) {
    return loadError ? (
      <section className="bug-panel" aria-label="缺陷">
        <p className="bug-error">
          缺陷没加载出来：{loadError}{' '}
          <button type="button" className="link" onClick={() => void load()}>
            重试
          </button>
        </p>
      </section>
    ) : null;
  }
  const { bugs, fixFor } = data;
  const canReport = merged && canWrite;
  if (!fixFor && !bugs.length && !canReport) return null;

  return (
    <section className="bug-panel" aria-label="缺陷">
      {fixFor && (
        <>
          <h2>这个任务要修的缺陷</h2>
          <ul className="bug-list">
            <BugItem bug={fixFor} members={members} canWrite={canWrite} here={task.task_id} onChanged={changed} onOpenTask={onOpenTask} />
          </ul>
        </>
      )}
      {(bugs.length > 0 || canReport) && (
        <div className="bug-head">
          <h2>
            缺陷 {bugs.length > 0 && <span className="count">{bugs.length}</span>}
            {!bugs.length && <span className="bug-hint">合并后发现问题，在这里提，会自动派回负责人修</span>}
          </h2>
          {canReport && !adding && (
            <button type="button" className="btn" onClick={() => setAdding(true)}>
              <BugIcon size={14} aria-hidden="true" />
              提缺陷
            </button>
          )}
        </div>
      )}
      {adding && canReport && <ReportForm taskId={task.task_id} viewerId={viewerId} onClose={() => setAdding(false)} onDone={changed} />}
      {bugs.length > 0 && (
        <ul className="bug-list">
          {bugs.map((b) => (
            <BugItem key={b.bug_id} bug={b} members={members} canWrite={canWrite} here={task.task_id} onChanged={changed} onOpenTask={onOpenTask} />
          ))}
        </ul>
      )}
    </section>
  );
}

function ReportForm({ taskId, viewerId, onClose, onDone }: { taskId: string; viewerId: string; onClose: () => void; onDone: () => Promise<void> }) {
  // 写缺陷常要切出去复现、查日志：切任务或刷新都不丢，提交或点取消才清掉
  const [title, setTitle] = useDraft(`${viewerId}:${taskId}:bug-title`);
  const [detail, setDetail] = useDraft(`${viewerId}:${taskId}:bug-detail`);
  const [expected, setExpected] = useDraft(`${viewerId}:${taskId}:bug-expected`);
  const close = () => {
    setTitle('');
    setDetail('');
    setExpected('');
    onClose();
  };
  const [severity, setSeverity] = useState<BugSeverity>('normal');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const ready = title.trim().length >= 2 && detail.trim() && expected.trim();

  return (
    <form
      className="bug-form"
      onSubmit={async (e) => {
        e.preventDefault();
        if (!ready || busy) return;
        setBusy(true);
        setError('');
        try {
          await bugsApi.open(taskId, {
            title: title.trim(),
            detail: `现象和复现步骤：\n${detail.trim()}\n\n期望结果：\n${expected.trim()}`,
            severity,
          });
        } catch (err) {
          setError(message(err));
          setBusy(false);
          return;
        }
        close();
        await onDone();
      }}
    >
      <div className="field">
        <label htmlFor="bug-title">标题</label>
        <input id="bug-title" autoFocus maxLength={120} value={title} placeholder="一句话说清哪里不对" onChange={(e) => setTitle(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="bug-detail">现象和复现步骤</label>
        <textarea id="bug-detail" rows={3} maxLength={1200} value={detail} placeholder="怎么操作、看到了什么" onChange={(e) => setDetail(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="bug-expected">期望结果</label>
        <textarea id="bug-expected" rows={2} maxLength={700} value={expected} placeholder="正确的应该是什么样" onChange={(e) => setExpected(e.target.value)} />
      </div>
      <div className="bug-form-foot">
        <span className="bug-severity">
          <span className="muted">严重程度</span>
          <Picker value={severity} label="严重程度" options={SEVERITIES} onChange={setSeverity} />
        </span>
        <span className="bug-actions">
          <button type="button" className="btn ghost" disabled={busy} onClick={close}>
            取消
          </button>
          <button type="submit" className="btn primary" disabled={!ready || busy}>
            提交并派修
          </button>
        </span>
      </div>
      {error && <p className="bug-error" role="alert">{error}</p>}
    </form>
  );
}

type Action = 'pass' | 'fail' | 'refix' | 'close';

const ACTIONS: Record<Action, { label: string; note: string; required: boolean; submit: string; hint?: string }> = {
  pass: { label: '验证通过', note: '验证说明（可不填）', required: false, submit: '确认通过并关闭' },
  fail: { label: '还有问题', note: '还有什么问题', required: true, submit: '重新派修', hint: '会再建一个修复任务，带上之前的修复经过。' },
  refix: { label: '重新派修', note: '补充说明（可不填）', required: false, submit: '重新派修' },
  close: { label: '不修了', note: '为什么不修', required: true, submit: '确认不修，关闭' },
};

function BugItem({
  bug,
  members,
  canWrite,
  here,
  onChanged,
  onOpenTask,
}: {
  bug: Bug;
  members: MemberItem[];
  canWrite: boolean;
  /** 当前打开的任务：不用再放一个指向自己的链接 */
  here: string;
  onChanged: () => Promise<void>;
  onOpenTask?: (taskId: string) => void;
}) {
  const [action, setAction] = useState<Action | null>(null);
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const status = BUG_STATUS[bug.status];
  const fix = bug.fix_task;
  const available: Action[] =
    !canWrite || !bug.can_manage
      ? []
      : bug.status === 'TO_VERIFY'
        ? ['pass', 'fail']
        : [...(bug.can_refix ? (['refix'] as const) : []), ...(bug.can_close ? (['close'] as const) : [])];
  // 填到一半时状态被别人改了：收起表单
  const current = action && available.includes(action) ? action : null;
  const noteId = `bug-note-${bug.bug_id}`;

  const submit = async () => {
    if (!current || busy) return;
    const text = note.trim();
    setBusy(true);
    setError('');
    try {
      if (current === 'refix') await bugsApi.refix(bug.bug_id, text);
      else if (current === 'close') await bugsApi.close(bug.bug_id, text);
      else await bugsApi.verify(bug.bug_id, current === 'pass', text);
      setAction(null);
      setNote('');
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
    // 失败多半是别人刚处理过，也要刷新
    await onChanged();
  };

  const fixState = fix ? (fix.reverted ? '修复被撤回' : fix.merged ? '已合并' : (STATUS[fix.status]?.label ?? fix.status)) : '';

  return (
    <li className="bug-item">
      <div className="bug-title">
        <strong>{bug.title}</strong>
        <span className={`tag bug-sev-${bug.severity}`}>{severityLabel(bug.severity)}</span>
        <span className={`pill tone-${status.tone}`}>
          <span className="dot" aria-hidden="true" />
          {status.label}
        </span>
      </div>
      <p className="bug-meta">
        {personName(bug.reporter_id, members)} 提于 {timeAgo(bug.created_at)}
        {bug.reopen_count > 0 && ` · 重新打开过 ${bug.reopen_count} 次`}
      </p>
      <details className="bug-detail">
        <summary>现象和期望结果</summary>
        <p className="prose">{bug.detail}</p>
      </details>
      {bug.task_id !== here && (
        <p className="bug-meta">
          出问题的任务：
          <button type="button" className="link" onClick={() => onOpenTask?.(bug.task_id)}>
            {bug.task_title}
          </button>
        </p>
      )}
      {fix && fix.task_id !== here && (
        <p className="bug-meta">
          修复任务：
          <button type="button" className="link" onClick={() => onOpenTask?.(fix.task_id)}>
            {fix.title}
          </button>
          （{personName(fix.assignee_id, members)}，{fixState}）
        </p>
      )}
      {bug.status === 'OPEN' && bug.can_refix && <p className="bug-meta warn-text">现在没有人在修，需要提单人或维护者重新派修。</p>}
      {bug.status === 'CLOSED' && bug.close_note && <p className="bug-meta">关闭说明：{bug.close_note}</p>}
      {!current && available.length > 0 && (
        <div className="bug-actions">
          {available.map((a) => (
            <button
              key={a}
              type="button"
              className="btn"
              onClick={() => {
                setAction(a);
                setNote('');
                setError('');
              }}
            >
              {ACTIONS[a].label}
            </button>
          ))}
        </div>
      )}
      {current && (
        <form
          className="bug-act"
          onSubmit={(e) => {
            e.preventDefault();
            void submit();
          }}
        >
          <label htmlFor={noteId}>{ACTIONS[current].note}</label>
          <textarea id={noteId} autoFocus rows={2} maxLength={800} value={note} onChange={(e) => setNote(e.target.value)} />
          {ACTIONS[current].hint && <p className="bug-meta">{ACTIONS[current].hint}</p>}
          <div className="bug-actions">
            <button
              type="submit"
              className={`btn ${current === 'close' ? 'danger' : 'primary'}`}
              disabled={busy || (ACTIONS[current].required && !note.trim())}
            >
              {ACTIONS[current].submit}
            </button>
            <button type="button" className="btn ghost" disabled={busy} onClick={() => setAction(null)}>
              取消
            </button>
          </div>
        </form>
      )}
      {error && <p className="bug-error" role="alert">{error}</p>}
    </li>
  );
}
