import { useState } from 'react';
import { Loader2, Undo2 } from 'lucide-react';
import { personName, shortSha, timeAgo } from './format';
import { reviewApi, revertProblem, type RevertInfo, type RevertProblem } from './reviewApi';
import type { AgentTask, MemberItem } from './types';
import './review.css';

/** 已合并的任务：撤回这次合并（先跑测试，再在主干上加一个反向提交），或显示撤回记录。 */
export function RevertBox({
  task,
  members,
  canRevert,
  sourceRepo,
  notify,
  onChanged,
}: {
  task: AgentTask;
  members: MemberItem[];
  canRevert: boolean;
  sourceRepo: string;
  notify: (text: string, tone?: 'ok' | 'danger') => void;
  onChanged?: () => Promise<void> | void;
}) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<RevertProblem | null>(null);

  const done = task.merge_result?.reverted as RevertInfo | undefined;
  if (done) {
    return (
      <div className="rv-reverted">
        <p>
          <Undo2 size={14} aria-hidden="true" /> {personName(done.by, members)}{' '}
          <time title={new Date(done.at).toLocaleString('zh-CN')}>{timeAgo(done.at)}</time>撤回了这次合并 <span className="mono">{shortSha(done.commit)}</span>
        </p>
        <p className="prose">原因：{done.reason}</p>
        {done.pushed_branch ? (
          <p className="review-note">
            改动之前推到过原仓库的分支 <span className="mono">{done.pushed_branch}</span>，那边不会跟着撤回，需要自己处理。
          </p>
        ) : (
          sourceRepo && <p className="review-note">如果改动已经进了原仓库，那边不会跟着撤回，需要自己处理。</p>
        )}
      </div>
    );
  }
  if (!canRevert) return null;
  if (!open) {
    return (
      <button type="button" className="link" onClick={() => setOpen(true)}>
        撤回这次合并
      </button>
    );
  }

  const run = async (force: boolean) => {
    if (!reason.trim() || busy) return;
    setBusy(true);
    setProblem(null);
    try {
      await reviewApi.revert(task.task_id, reason.trim(), force);
      notify('已从主干撤回，负责人和发起人会收到提醒');
      await onChanged?.();
    } catch (e) {
      const p = revertProblem(e);
      setProblem(p);
      if (p.code === 'already_reverted') await onChanged?.();
    } finally {
      setBusy(false);
    }
  };
  const canForce = problem?.code === 'tests_failed' || problem?.code === 'tests_unavailable';

  return (
    <form
      className="rv-revert"
      onSubmit={(e) => {
        e.preventDefault();
        void run(false);
      }}
    >
      <label htmlFor="revert-reason">撤回原因（必填，负责人和发起人会看到）</label>
      <textarea
        id="revert-reason"
        autoFocus
        rows={2}
        maxLength={500}
        placeholder="例如：上线后满减金额算错"
        value={reason}
        disabled={busy}
        onChange={(e) => setReason(e.target.value)}
      />
      <p className="review-note">
        会在主干上加一个反向提交，历史记录都在。撤回前先跑一遍项目测试，可能要几十秒。
        {sourceRepo && '已经推到原仓库的改动不会跟着撤回。'}
      </p>
      {busy && (
        <p className="review-note" role="status">
          <Loader2 size={13} className="spin" aria-hidden="true" /> 正在处理：先在临时目录里试着撤回并跑测试，没问题才动主干…
        </p>
      )}
      {problem && (
        <div className="rv-problem" role="alert">
          <p>
            {problem.code === 'error' ? '不确定有没有撤回，请刷新后看任务状态再决定。' : problem.code !== 'conflict' ? '没有撤回，主干没变。' : ''}
            {problem.message}
          </p>
          {Boolean(problem.files?.length) && (
            <ul aria-label="冲突的文件">
              {problem.files!.map((f) => (
                <li key={f} className="mono">
                  {f}
                </li>
              ))}
            </ul>
          )}
          {Boolean(problem.failed_tests?.length) && (
            <ul aria-label="撤回后会失败的测试">
              {problem.failed_tests!.map((t) => (
                <li key={t} className="mono">
                  {t}
                </li>
              ))}
            </ul>
          )}
          {problem.output && (
            <details>
              <summary>报错输出</summary>
              <pre className="mono">{problem.output}</pre>
            </details>
          )}
        </div>
      )}
      <div className="review-actions">
        {canForce ? (
          <button type="button" className="btn danger" disabled={busy || !reason.trim()} onClick={() => void run(true)}>
            仍要撤回
          </button>
        ) : null}
        <button type="submit" className={canForce ? 'btn' : 'btn danger'} disabled={busy || !reason.trim()}>
          {problem ? '再试一次' : '确认撤回'}
        </button>
        <button
          type="button"
          className="btn ghost"
          disabled={busy}
          onClick={() => {
            setOpen(false);
            setProblem(null);
          }}
        >
          取消
        </button>
      </div>
    </form>
  );
}
