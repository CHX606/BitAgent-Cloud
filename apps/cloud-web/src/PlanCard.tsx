import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Check, ChevronDown, ChevronRight, Loader2, MessageSquare } from 'lucide-react';
import { personName, timeAgo } from './format';
import { plansApi, type TaskPlan, type TaskPlans } from './plansApi';
import type { AgentTask, MemberItem } from './types';
import { RichText } from './RichText';
import { useDraft } from './useDraft';
import './plans.css';

const STATUS_TEXT: Record<string, string> = {
  PENDING: '待审',
  APPROVED: '已同意',
  CHANGES: '要求修改',
  CLOSED: '任务已关闭',
};

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

export function PlanCard({
  task,
  members,
  viewerId,
  onChanged,
}: {
  task: AgentTask;
  members: MemberItem[];
  viewerId: string;
  /** 能不能审以接口返回的为准（和审补丁同一套规则），这里不用 */
  canReview: boolean;
  onChanged?: () => Promise<void> | void;
}) {
  const taskId = task.task_id;
  const wanted = Boolean(task.plan_first);
  const [data, setData] = useState<(TaskPlans & { taskId: string }) | null>(null);
  const [error, setError] = useState('');
  // 正在看第几版、是否展开：空表示按默认（最新一版；已同意的收起）
  const [picked, setPicked] = useState<number | null>(null);
  const [toggled, setToggled] = useState<boolean | null>(null);
  // 别人先审了、出了新一版：写了一半的意见留着，对着新一版接着写
  const [comment, setComment] = useDraft(`${viewerId}:${taskId}:plan-comment`);
  const [closing, setClosing] = useState(false);
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const seq = useRef(0);

  const load = useCallback(async () => {
    const mine = ++seq.current; // 只认最后一次请求，切任务后旧的结果作废
    try {
      const res = await plansApi.list(taskId);
      if (mine === seq.current) setData({ ...res, taskId });
      return true;
    } catch (e) {
      if (mine === seq.current) setError(`方案没加载出来：${message(e)}`);
      return false;
    }
  }, [taskId]);

  useEffect(() => {
    if (!wanted) return;
    setError('');
    void load();
    return () => {
      seq.current += 1;
    };
  }, [wanted, load, task.status, task.version]);

  const plans = data?.taskId === taskId ? data.plans : [];
  const latest: TaskPlan | undefined = plans[plans.length - 1];

  // 换了任务、出了新一版或有了结论：回到默认显示。要赶在画面出来之前，不然会把用户刚点的“上一版”又弹回去
  useLayoutEffect(() => {
    setPicked(null);
    setToggled(null);
    setClosing(false);
    setReason('');
  }, [taskId, latest?.plan_id, latest?.status]);

  if (!wanted) return null;
  if (!latest) {
    return error ? (
      <p className="plan-error">
        {error}{' '}
        <button type="button" className="link" onClick={() => (setError(''), void load())}>
          重试
        </button>
      </p>
    ) : null;
  }

  const idx = picked ?? plans.length - 1;
  const plan = plans[idx] ?? latest;
  const open = toggled ?? latest.status !== 'APPROVED';
  const viewer = data!.viewer;
  const deciding = plan === latest && latest.status === 'PENDING' && task.status === 'PLAN_REVIEW';
  const mine = (task.assignee_id || task.creator_id) === viewerId;

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError('');
    try {
      await fn();
      setComment('');
      await load();
    } catch (e) {
      setError(message(e));
      // 多半是别人刚处理过：拉一次最新的，免得对着旧方案继续点
      await load();
    } finally {
      setBusy(false);
    }
    await onChanged?.();
  };

  return (
    <section className="plan-card" aria-label="技术方案">
      <header className="plan-head">
        <button type="button" className="plan-toggle" aria-expanded={open} onClick={() => setToggled(!open)}>
          {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
          技术方案
        </button>
        <span className={`plan-status plan-${plan.status.toLowerCase()}`}>{STATUS_TEXT[plan.status] ?? plan.status}</span>
        <span className="plan-meta">
          第 {plan.version} 版 · {timeAgo(plan.created_at)}
        </span>
        {open && plans.length > 1 && (
          <span className="plan-nav">
            <button type="button" className="link" disabled={idx === 0} onClick={() => setPicked(idx - 1)}>
              上一版
            </button>
            <button type="button" className="link" disabled={idx === plans.length - 1} onClick={() => setPicked(idx + 1)}>
              下一版
            </button>
          </span>
        )}
      </header>

      {open && <RichText text={plan.content} />}
      {open && plan.comment && (
        <p className="plan-comment">
          {personName(plan.reviewer_id, members)}：{plan.comment}
        </p>
      )}

      {deciding && viewer.reason && (
        <p className="plan-note">
          {viewer.reason}。{mine ? '有意见直接在下面发消息，Agent 会改一版。' : '有人同意后 Agent 才会开始写代码。'}
        </p>
      )}
      {deciding && viewer.can_review && !closing && (
        <div className="plan-form">
          <label htmlFor="plan-comment">意见（要求修改时必填；同意时可以补充一句，会一起交给 Agent）</label>
          <textarea id="plan-comment" rows={2} maxLength={4000} value={comment} onChange={(e) => setComment(e.target.value)} />
        </div>
      )}
      {deciding && !closing && (viewer.can_review || viewer.can_close) && (
        <div className="review-actions">
          {viewer.can_review && (
            <>
              <button
                type="button"
                className="btn primary"
                disabled={busy}
                onClick={() => void run(() => plansApi.decide(latest.plan_id, 'APPROVED', comment.trim()))}
              >
                {busy ? <Loader2 size={14} className="spin" /> : <Check size={14} />}
                同意，开始写代码
              </button>
              <button
                type="button"
                className="btn"
                disabled={busy || !comment.trim()}
                title={comment.trim() ? 'Agent 按意见重写一版方案' : '先写清楚要改什么'}
                onClick={() => void run(() => plansApi.decide(latest.plan_id, 'CHANGES', comment.trim()))}
              >
                <MessageSquare size={14} />
                要求修改
              </button>
            </>
          )}
          {viewer.can_close && (
            <button type="button" className="btn ghost" disabled={busy} onClick={() => setClosing(true)}>
              关闭任务
            </button>
          )}
        </div>
      )}
      {deciding && closing && viewer.can_close && (
        <form
          className="reject-form"
          onSubmit={(e) => {
            e.preventDefault();
            if (reason.trim()) void run(() => plansApi.close(taskId, reason.trim()));
          }}
        >
          <p className="plan-note">关闭后任务结束，不能再继续。只是想改方案的话，请用“要求修改”。</p>
          <label htmlFor="plan-close-reason" className="sr-only">
            关闭原因
          </label>
          <input
            id="plan-close-reason"
            autoFocus
            maxLength={500}
            placeholder="关闭原因（必填）"
            value={reason}
            onChange={(e) => setReason(e.target.value)}
          />
          <button type="submit" className="btn danger" disabled={busy || !reason.trim()}>
            确认关闭任务
          </button>
          <button type="button" className="btn ghost" onClick={() => setClosing(false)}>
            取消
          </button>
        </form>
      )}
      {error && (
        <p className="plan-error" role="alert">
          {error}
        </p>
      )}
    </section>
  );
}
