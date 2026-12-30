import { useEffect, useMemo, useRef, useState } from 'react';
import { ArrowUp, ChevronRight, Loader2 } from 'lucide-react';
import {
  ACTIVE_STATUSES,
  CLOSED_STATUSES,
  buildThread,
  blockers,
  can,
  clockTime,
  describeTool,
  displayStatus,
  doerOf,
  isFinished,
  needsSync,
  personName,
  summarizeSteps,
  timeAgo,
  verdictLabel,
  type ThreadItem,
} from './format';
import { BugPanel } from './BugPanel';
import { RichText } from './RichText';
import { CopyLink } from './CopyLink';
import { PlanCard } from './PlanCard';
import { ScheduleFields, ScheduleRow, type Schedule } from './Schedule';
import type { AgentTask, MemberItem, TaskEvent } from './types';
import { Picker } from './Picker';
import { useDraft } from './useDraft';
import { Avatar, StatusPill } from './ui';

type ToolItem = Extract<ThreadItem, { kind: 'tool' }>;

const MODE_LABEL: Record<string, string> = {
  steer: '执行中补充',
  revise: '修改意见',
  note: '留言',
  sync: '同步主干',
  brief: '补充说明',
};

function composerHint(status: string, conflict = false): string {
  if (conflict) return '和最新主干合不到一起：发一句“同步主干”，Agent 会把主干合进来并修好';
  if (status === 'ASSIGNED') return '补充或询问需求，开始时会一起交给 Agent';
  if (status === 'WAITING_INPUT') return '回答 Agent 的问题，它会接着做';
  if (status === 'PLANNING') return 'Agent 正在写方案，补充要求它下一步就会看到';
  if (status === 'PLAN_REVIEW') return '对方案有意见直接说，Agent 会改一版方案';
  if (status === 'QUEUED' || status === 'RUNNING') return '补充要求，Agent 下一步就会照做';
  if (status === 'WAITING_APPROVAL') return '提修改意见，Agent 会在同一分支上返工';
  if (status === 'FAILED') return '说明要怎么改，Agent 会重试';
  if (status === 'RESUMING' || status === 'VERIFYING') return '正在验收，可以留言';
  return '接着提需求，会在最新主干上开一个跟进任务';
}

function StepDetail({ item }: { item: ToolItem }) {
  const [open, setOpen] = useState(false);
  const { verb, target } = describeTool(item.tool, item.args);
  const r = item.result;
  const bad = r && r.status !== 'ok';
  const hasDetail = Boolean(r?.preview) || item.tool === 'replace_in_file';
  return (
    <li className={`step${bad ? ' bad' : ''}${item.sub ? ' sub' : ''}`}>
      <button type="button" className="step-head" disabled={!hasDetail} onClick={() => setOpen((v) => !v)}>
        <span className="step-verb">{verb}</span>
        {target && <span className="step-target mono">{target}</span>}
        {item.sub && <span className="step-who">{item.actor.replace('Investigator-', '调查员 ')}</span>}
        {bad && <span className="step-flag">{r?.status === 'denied' ? '被拦截' : '出错'}</span>}
      </button>
      {open && (
        <div className="step-body">
          {item.tool === 'replace_in_file' && (
            <>
              <pre className="snippet del">{String(item.args.old_text ?? '')}</pre>
              <pre className="snippet add">{String(item.args.new_text ?? '')}</pre>
            </>
          )}
          {r?.preview && item.tool !== 'submit_patch' && item.tool !== 'submit_plan' && item.tool !== 'replace_in_file' && (
            <pre className="snippet">
              {r.preview}
              {r.chars > r.preview.length ? '\n…' : ''}
            </pre>
          )}
        </div>
      )}
    </li>
  );
}

function Steps({ tools, live }: { tools: ToolItem[]; live: boolean }) {
  const [open, setOpen] = useState(false);
  const { text, blocked } = summarizeSteps(tools);
  const current = live ? tools[tools.length - 1] : null;
  const cur = current ? describeTool(current.tool, current.args) : null;
  return (
    <li className="steps">
      <button type="button" className="steps-head" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        <ChevronRight size={14} className={`chev${open ? ' open' : ''}`} />
        <span>{text}</span>
        {blocked > 0 && <span className="steps-flag">{blocked} 次被拦截</span>}
      </button>
      {cur && !open && (
        <div className="steps-now">
          <Loader2 size={13} className="spin" />
          {cur.verb} <span className="mono">{cur.target}</span>
        </div>
      )}
      {open && (
        <ul className="step-list">
          {tools.map((t) => (
            <StepDetail key={t.key} item={t} />
          ))}
        </ul>
      )}
    </li>
  );
}

function Thread({ items, live, liveLabel }: { items: ThreadItem[]; live: boolean; liveLabel: string }) {
  const blocks: Array<
    | ThreadItem
    | { kind: 'tools'; key: string; tools: ToolItem[] }
    | { kind: 'findings'; key: string; items: Array<Extract<ThreadItem, { kind: 'agent' }>> }
  > = [];
  for (const it of items) {
    const last = blocks[blocks.length - 1];
    if (it.kind === 'tool') {
      if (last && last.kind === 'tools') last.tools.push(it);
      else blocks.push({ kind: 'tools', key: `g-${it.key}`, tools: [it] });
    } else if (it.kind === 'agent' && it.author.startsWith('Investigator')) {
      // 调查员的长篇结论是给主 Agent 看的过程材料，收成一行，免得把方案和结果挤到很下面
      if (last && last.kind === 'findings') last.items.push(it);
      else blocks.push({ kind: 'findings', key: `f-${it.key}`, items: [it] });
    } else {
      blocks.push(it);
    }
  }
  const lastBlock = blocks[blocks.length - 1];
  const stepsLive = live && lastBlock?.kind === 'tools';

  return (
    <ol className="thread">
      {blocks.map((b) => {
        switch (b.kind) {
          case 'goal':
          case 'user':
            return (
              <li key={b.key} className="msg">
                <Avatar name={b.author} size={28} />
                <div className="msg-body">
                  <div className="msg-head">
                    <span className="msg-name">{b.author}</span>
                    {b.kind === 'user' && MODE_LABEL[b.mode] && <span className="msg-kind">{MODE_LABEL[b.mode]}</span>}
                    <time dateTime={b.at} title={new Date(b.at).toLocaleString('zh-CN')}>{clockTime(b.at)}</time>
                  </div>
                  <p className="prose">{b.text}</p>
                </div>
              </li>
            );
          case 'agent':
            return (
              <li key={b.key} className="msg agent">
                <span className="agent-mark" aria-hidden="true">
                  A
                </span>
                <div className="msg-body">
                  <div className="msg-head">
                    <span className="msg-name">{b.author === 'MainAgent' ? 'Agent' : b.author}</span>
                    <time dateTime={b.at} title={new Date(b.at).toLocaleString('zh-CN')}>{clockTime(b.at)}</time>
                  </div>
                  <RichText text={b.text} />
                </div>
              </li>
            );
          case 'findings':
            return (
              <li key={b.key} className="findings">
                <details>
                  <summary>{b.items.length} 个调查员的结论</summary>
                  {b.items.map((f, i) => (
                    <div key={f.key} className="finding">
                      <strong>调查员 {i + 1}</strong>
                      <RichText text={f.text} />
                    </div>
                  ))}
                </details>
              </li>
            );
          case 'tools':
            return <Steps key={b.key} tools={b.tools} live={stepsLive && b === lastBlock} />;
          case 'system':
            return (
              <li key={b.key} className={`milestone tone-${b.tone}`}>
                <span>{b.text}</span>
                {b.detail && <span className="milestone-detail">{b.detail}</span>}
              </li>
            );
          case 'verify': {
            const r = b.report as {
              verdict?: string;
              pre_existing_failures?: string[];
              new_regressions?: string[];
              failure_output?: string;
              title?: string;
            };
            const v = verdictLabel(String(r.verdict ?? ''));
            const broken = r.new_regressions ?? [];
            const extra = broken.length
              ? `新增失败 ${broken.length} 个用例`
              : r.pre_existing_failures?.length
                ? `另有 ${r.pre_existing_failures.length} 项改动前就失败的用例`
                : '';
            return (
              <li key={b.key} className={`milestone tone-${v.tone}`}>
                <span>{r.title ?? `自动测试${v.tone === 'ok' ? '通过' : `未通过（${v.text}）`}`}</span>
                {extra && <span className="milestone-detail">{extra}</span>}
                {broken.length > 0 && <FailedTests names={broken} />}
                {v.tone !== 'ok' && r.failure_output && (
                  <details className="verify-output">
                    <summary>查看报错输出</summary>
                    <pre>{r.failure_output}</pre>
                  </details>
                )}
              </li>
            );
          }
          default:
            return null;
        }
      })}
      {live && !stepsLive && (
        <li className="working">
          <Loader2 size={14} className="spin" />
          {liveLabel}
        </li>
      )}
    </ol>
  );
}

function fitHeight(el: HTMLTextAreaElement | null): void {
  if (!el) return;
  el.style.height = 'auto';
  // 隐藏时 scrollHeight 是 0，写进去会把输入框压扁，保持 auto
  if (el.scrollHeight > 0) el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
}

const NUDGEABLE = new Set(['ASSIGNED', 'WAITING_INPUT', 'PLAN_REVIEW', 'WAITING_APPROVAL', 'SUCCEEDED', 'NEEDS_SYNC', 'FAILED']);
const REASSIGNABLE = new Set(['ASSIGNED', 'WAITING_INPUT', 'PLAN_REVIEW', 'WAITING_APPROVAL', 'FAILED']);

/** 能派活的人：开发者及以上。自己排第一个，当前负责人即使已不够格也保留，免得下拉框显示空白 */
export function assignOptions(members: MemberItem[], viewerId: string, current = ''): Array<{ value: string; label: string }> {
  const label = (m: MemberItem) => (m.user_id === viewerId ? `我自己（${personName(m.user_id, members)}）` : m.display_name || m.user_id);
  const ok = members.filter((m) => (can(m.role, 'developer') && !m.disabled) || m.user_id === current);
  const out = [...ok.filter((m) => m.user_id === viewerId), ...ok.filter((m) => m.user_id !== viewerId)].map((m) => ({
    value: m.user_id,
    label: label(m),
  }));
  if (current && !out.some((o) => o.value === current)) out.push({ value: current, label: `${personName(current, members)}（已离开项目）` });
  return out;
}

/** 派出去、还没开始的任务：负责人看到“开始”，其他人看到在等谁；派活的人可以撤回 */
function AssignedCard({
  task,
  members,
  isMine,
  canWithdraw,
  onStart,
  onWithdraw,
}: {
  task: AgentTask;
  members: MemberItem[];
  isMine: boolean;
  canWithdraw: boolean;
  onStart?: () => Promise<void>;
  onWithdraw?: (reason: string) => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const waiting = blockers(task);
  const [confirming, setConfirming] = useState(false);
  const [reason, setReason] = useState('');
  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    try {
      await fn();
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="assigned-card">
      <p>
        {isMine
          ? `${task.creator_id === doerOf(task) ? '这个任务由你负责' : `${personName(task.creator_id, members)} 派给你的任务`}。看清要求后点“开始”，Agent 会从最新主干动手；要补充的先写在下面，会一起交给它。`
          : `等 ${personName(doerOf(task), members)} 开始。开始前可以在下面补充要求。`}
      </p>
      {waiting.length > 0 && <p className="warn-text">要等前置任务合并后才能开始：{waiting.map((d) => d.title).join('、')}</p>}
      {confirming ? (
        <form
          className="reject-form"
          onSubmit={(e) => {
            e.preventDefault();
            if (onWithdraw) void run(() => onWithdraw(reason.trim()));
          }}
        >
          <label htmlFor="withdraw-reason" className="sr-only">
            撤回原因
          </label>
          <input id="withdraw-reason" autoFocus placeholder="撤回原因（可不填）" value={reason} onChange={(e) => setReason(e.target.value)} />
          <button type="submit" className="btn danger" disabled={busy}>
            确认撤回
          </button>
          <button type="button" className="btn ghost" onClick={() => setConfirming(false)}>
            取消
          </button>
        </form>
      ) : (
        <div className="review-actions">
          {isMine && onStart && (
            <button
              type="button"
              className="btn primary"
              disabled={busy || waiting.length > 0}
              title={waiting.length ? '前置任务合并后才能开始' : undefined}
              onClick={() => void run(onStart)}
            >
              {busy && <Loader2 size={14} className="spin" />}
              开始
            </button>
          )}
          {canWithdraw && onWithdraw && (
            <button type="button" className="btn ghost" disabled={busy} onClick={() => setConfirming(true)}>
              撤回任务
            </button>
          )}
        </div>
      )}
    </div>
  );
}

/** 失败或在等回答、又决定不做了的任务：低调的关闭入口，要确认 */
function CloseBox({ onClose }: { onClose: (reason: string) => Promise<void> }) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  if (!open) {
    return (
      <p className="close-box">
        <button type="button" className="link" onClick={() => setOpen(true)}>
          不做了，关闭任务
        </button>
      </p>
    );
  }
  return (
    <form
      className="reject-form close-box"
      onSubmit={async (e) => {
        e.preventDefault();
        setBusy(true);
        try {
          await onClose(reason.trim());
        } finally {
          setBusy(false);
        }
      }}
    >
      <label htmlFor="close-reason" className="sr-only">
        关闭原因
      </label>
      <input id="close-reason" autoFocus required maxLength={500} placeholder="关闭原因（必填，改动会作废）" value={reason} onChange={(e) => setReason(e.target.value)} />
      <button type="submit" className="btn danger" disabled={busy || !reason.trim()}>
        确认关闭任务
      </button>
      <button type="button" className="btn ghost" onClick={() => setOpen(false)}>
        取消
      </button>
    </form>
  );
}

const SHOWN_FAILURES = 5;

/** 新增失败的用例：默认列前几个，其余折叠，名字再长也在栏内换行 */
function FailedTests({ names }: { names: string[] }) {
  const [all, setAll] = useState(false);
  const shown = all ? names : names.slice(0, SHOWN_FAILURES);
  return (
    <div className="failed-tests">
      <ul className="mono">
        {shown.map((n) => (
          <li key={n}>{n}</li>
        ))}
      </ul>
      {names.length > SHOWN_FAILURES && (
        <button type="button" className="link" onClick={() => setAll((v) => !v)}>
          {all ? '收起' : `还有 ${names.length - SHOWN_FAILURES} 个`}
        </button>
      )}
    </div>
  );
}

/** 失败用例的名单上面的验收记录里已经有了，这里只说个数，不再整串重复一遍 */
function shortFailReason(task: AgentTask): string {
  const msg = task.error_message ?? '';
  const n = (task.baseline_diff as { new_regressions?: string[] } | null | undefined)?.new_regressions?.length ?? 0;
  return n > 0 && msg.startsWith('验收未通过：新增失败：') ? `验收未通过：改动让 ${n} 个原来能过的用例失败了` : msg;
}

export function TaskThread({
  task,
  events,
  members,
  canWrite,
  blockedHint,
  sending,
  onSend,
  onReverify,
  viewerId = '',
  canAssign = false,
  onStart,
  onAssign,
  onWithdraw,
  onChanged,
  onOpenTask,
  onOpenRequirement,
  onNudge,
  shareLink,
  projectTasks = [],
}: {
  task: AgentTask;
  events: TaskEvent[];
  members: MemberItem[];
  canWrite: boolean;
  blockedHint?: string;
  sending: boolean;
  onSend: (text: string) => Promise<boolean>;
  /** 验收失败（环境出错、用例不稳定）时不改代码重跑验收 */
  onReverify?: () => Promise<void>;
  viewerId?: string;
  /** 维护者及以上：可以改派、撤回 */
  canAssign?: boolean;
  onStart?: () => Promise<void>;
  onAssign?: (userId: string) => Promise<void>;
  onWithdraw?: (reason: string) => Promise<void>;
  /** 子面板改了数据后，让外层刷新概览和任务详情 */
  onChanged?: () => Promise<void> | void;
  onOpenTask?: (taskId: string) => void;
  onOpenRequirement?: (id: string) => void;
  onNudge?: () => Promise<void>;
  shareLink?: string;
  projectTasks?: AgentTask[];
}) {
  const [draft, setDraft] = useDraft(`${viewerId}:task:${task.task_id}`);
  const [reverifying, setReverifying] = useState(false);
  const verifyFailed =
    task.status === 'FAILED' && /^验收(未通过|出错)：/.test(task.error_message ?? '');
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  const items = useMemo(() => buildThread(task, events, members), [task, events, members]);
  const doer = doerOf(task);
  const canFileBug = can(members.find((m) => m.user_id === viewerId)?.role, 'developer');
  const live = ACTIVE_STATUSES.has(task.status);
  const liveLabel = task.status === 'PLANNING' ? 'Agent 正在读代码、写方案' : task.status === 'RESUMING' || task.status === 'VERIFYING' ? '正在自动跑测试' : 'Agent 正在工作';
  // 验收通过但合并时和主干冲突：还能让 Agent 同步主干、解决冲突，不算结束
  const conflict = needsSync(task);
  const closed = CLOSED_STATUSES.has(task.status) && !conflict;
  const disabled = !canWrite;

  // 打开任务先看到最新进展（方案、结果、要处理的事都在最下面）；人往上翻了就不再拽回来
  const stick = useRef(true);
  const contentRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    stick.current = true;
    el.scrollTop = el.scrollHeight;
    const onScroll = () => {
      stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
    };
    el.addEventListener('scroll', onScroll, { passive: true });
    // 事件流、方案、缺陷是陆续加载出来的：内容变高时跟着走
    const ro =
      typeof ResizeObserver === 'undefined'
        ? null
        : new ResizeObserver(() => {
            if (stick.current) el.scrollTop = el.scrollHeight;
          });
    if (contentRef.current) ro?.observe(contentRef.current);
    return () => {
      el.removeEventListener('scroll', onScroll);
      ro?.disconnect();
    };
  }, [task.task_id]);

  // 输入框随内容长高，最多 8 行
  useEffect(() => fitHeight(inputRef.current), [draft]);

  // 窄窗口切到“改动”时这一栏是隐藏的，量不出高度；重新显示或宽度变了（换行变了）要再量一次
  useEffect(() => {
    const el = inputRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    let width = el.clientWidth;
    const ro = new ResizeObserver(() => {
      if (el.clientWidth === width) return;
      width = el.clientWidth;
      fitHeight(el);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const draftRef = useRef(draft);
  draftRef.current = draft;
  const submit = async () => {
    const text = draft.trim();
    if (!text || disabled || sending) return;
    // 慢网发送时接着打的字不能被清掉
    if ((await onSend(text)) && draftRef.current.trim() === text) setDraft('');
  };

  return (
    <section className="thread-pane" aria-label="任务对话">
      <header className="thread-head">
        <div className="thread-title-row">
          <h1>{task.title}</h1>
          <StatusPill status={displayStatus(task)} />
        </div>
        <div className="thread-meta">
          {task.worktree_path && <span className="mono">{task.branch_name}</span>}
          {canAssign && onAssign && REASSIGNABLE.has(task.status) ? (
            <span className="doer">
              负责人
              <Picker
                value={doer}
                label="负责人"
                title="改派给别人"
                options={assignOptions(members, viewerId, doer)}
                onChange={(u) => void onAssign(u)}
              />
            </span>
          ) : (
            doer !== task.creator_id && <span>{personName(doer, members)} 负责</span>
          )}
          <span>
            {personName(task.creator_id, members)} {doer === task.creator_id ? '发起于' : '派发于'} {timeAgo(task.created_at)}
          </span>
          {task.requirement_id && onOpenRequirement && (
            <button type="button" className="link" onClick={() => onOpenRequirement(task.requirement_id!)}>
              查看所属需求
            </button>
          )}
          {shareLink && <CopyLink url={shareLink} />}
          {onNudge && NUDGEABLE.has(displayStatus(task)) && (
            <button type="button" className="link" title="提醒现在该处理这个任务的人" onClick={() => void onNudge()}>
              催一下
            </button>
          )}
        </div>
        <ScheduleRow
          key={task.task_id}
          task={task}
          projectTasks={projectTasks}
          canEdit={canAssign || task.creator_id === viewerId}
          onChanged={onChanged}
          onOpenTask={onOpenTask}
        />
      </header>

      <div className="thread-scroll" ref={scrollRef}>
        <div ref={contentRef}>
        <Thread items={items} live={live} liveLabel={liveLabel} />
        <PlanCard task={task} members={members} viewerId={viewerId} canReview={canAssign} onChanged={onChanged} />
        <BugPanel task={task} members={members} viewerId={viewerId} canWrite={canFileBug} onChanged={onChanged} onOpenTask={onOpenTask} />
        {task.status === 'ASSIGNED' && (
          <AssignedCard
            key={task.task_id}
            task={task}
            members={members}
            isMine={doer === viewerId}
            canWithdraw={canAssign || task.creator_id === viewerId}
            onStart={onStart}
            onWithdraw={onWithdraw}
          />
        )}
        {task.status === 'FAILED' && task.error_message && (
          <div className="fail-reason">
            <p>{shortFailReason(task)}</p>
            {verifyFailed && onReverify && canWrite && (
              <p className="fail-actions">
                <button
                  type="button"
                  className="btn"
                  disabled={reverifying}
                  title="代码不变，再跑一遍自动测试（验收环境出错或测试偶尔失败时用）"
                  onClick={async () => {
                    setReverifying(true);
                    try {
                      await onReverify();
                    } finally {
                      setReverifying(false);
                    }
                  }}
                >
                  {reverifying ? <Loader2 size={14} className="spin" /> : null}
                  重跑验收
                </button>
                <span className="muted">代码确实有问题的话，直接在下面发消息让 Agent 改。</span>
              </p>
            )}
          </div>
        )}
        {(((task.status === 'FAILED' || task.status === 'WAITING_INPUT') && (canAssign || task.creator_id === viewerId)) ||
          (task.status === 'SUCCEEDED' && !isFinished(task) && canAssign)) &&
          onWithdraw && (
          <CloseBox key={task.task_id} onClose={onWithdraw} />
        )}
        </div>
      </div>

      <form
        className="composer"
        data-guide="composer"
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <label htmlFor="composer-input" className="sr-only">
          给 Agent 发消息
        </label>
        <textarea
          id="composer-input"
          ref={inputRef}
          rows={1}
          value={draft}
          disabled={disabled}
          placeholder={canWrite ? composerHint(task.status, conflict) : blockedHint ?? '只读成员不能给 Agent 发消息'}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              void submit();
            }
          }}
        />
        <button
          type="submit"
          className="send"
          disabled={disabled || sending || !draft.trim()}
          aria-label={closed ? '新建跟进任务' : task.status === 'WAITING_APPROVAL' || task.status === 'FAILED' ? '发送并返工' : '发送'}
          title="Enter 发送，Shift + Enter 换行"
        >
          {sending ? <Loader2 size={16} className="spin" /> : <ArrowUp size={16} />}
        </button>
      </form>
    </section>
  );
}

// 以前空着提交会用一段演示项目的示例任务，放到用户自己的仓库里就是让 Agent 去改一个不存在的函数；
// 现在只当提示文字，必须写了要做什么才能开始。
const TITLE_HINT = '一句话说清楚，例如：满 100 减 20 的券正好 100 元时没生效';
const GOAL_HINT =
  '说清楚现象和期望：哪里不对、怎么复现、应该是什么结果。知道相关文件或函数可以写上，不知道也没关系，Agent 会自己找。';

function titleFrom(goal: string): string {
  const first = goal.split(/[\n。！？!?]/)[0].trim();
  return first.length > 40 ? `${first.slice(0, 40)}…` : first;
}

// 第一次用的人常常卡在“写什么”：给几个任何项目都用得上的例子
const EXAMPLES = [
  {
    name: '看懂这个项目',
    title: '写一份项目说明',
    goal: '通读一遍代码，写一份 docs/overview.md：这个项目是做什么的、怎么跑起来、主要目录各管什么。只写文档，不改代码。',
  },
  {
    name: '补一个测试',
    title: '给重要的函数补上测试',
    goal: '找一个重要但还没有测试的函数，给它补上测试，正常情况和边界情况都要覆盖。不要改业务代码。',
  },
  {
    name: '修一个小毛病',
    title: '找一处小毛病并修好',
    goal: '找一处会让用户遇到错误的小毛病。先写一个能重现它的测试，再用最小的改动修好，并说明为什么会出错。',
  },
];

export function NewTaskForm({
  busy,
  onCancel,
  onCreate,
  members = [],
  viewerId = '',
  canAssign = false,
  projectTasks = [],
  draftScope = '',
  onBigger,
  onInvite,
}: {
  busy: boolean;
  onCancel: () => void;
  /** 返回 true 表示建好了，清掉草稿 */
  onCreate: (title: string, goal: string, assigneeId: string, schedule: Schedule) => Promise<boolean> | void;
  projectTasks?: AgentTask[];
  /** 草稿按项目分开，免得在另一个项目里误建 */
  draftScope?: string;
  /** 事情比较大：去提需求 */
  onBigger?: () => void;
  /** 项目里还没有别人可派：去邀请同事 */
  onInvite?: () => void;
  members?: MemberItem[];
  viewerId?: string;
  /** 维护者及以上可以派给别人；开发者建的任务就是自己做 */
  canAssign?: boolean;
}) {
  const [assignee, setAssignee] = useState(viewerId);
  const [schedule, setSchedule] = useState<Schedule>({ priority: 2, due_on: '', plan_first: false, depends_on: [] });
  const toOther = canAssign && assignee !== viewerId;
  const soloReview = canAssign && !members.some((m) => m.user_id !== viewerId && can(m.role, 'maintainer'));
  const [title, setTitle] = useDraft(`${viewerId}:${draftScope}:new-task-title`);
  const [goal, setGoal] = useDraft(`${viewerId}:${draftScope}:new-task-goal`);
  return (
    <section className="thread-pane" aria-label="新建任务">
      <form
        className="new-task"
        onSubmit={(e) => {
          e.preventDefault();
          if (goal.trim().length < 4) return;
          void Promise.resolve(onCreate(title.trim() || titleFrom(goal), goal.trim(), toOther ? assignee : '', schedule)).then((ok) => {
            if (ok) {
              setTitle('');
              setGoal('');
            }
          });
        }}
      >
        <h1>新任务</h1>
        <p className="muted new-task-lead">
          一个人能做完的小改动写在这里，可以自己做，也可以派给同事。
          {onBigger && (
            <>
              {' '}
              事情比较大？去
              <button type="button" className="link" onClick={onBigger}>
                提需求
              </button>
              ，让 AI 拆成几个任务。
            </>
          )}
        </p>
        <label htmlFor="new-task-title" className="sr-only">
          标题
        </label>
        <input
          id="new-task-title"
          className="title-input"
          value={title}
          maxLength={160}
          placeholder={TITLE_HINT}
          onChange={(e) => setTitle(e.target.value)}
        />
        <label htmlFor="new-task-goal" className="sr-only">
          要 Agent 做什么
        </label>
        <textarea
          id="new-task-goal"
          className="goal-input"
          data-guide="nt-goal"
          rows={6}
          value={goal}
          maxLength={4000}
          placeholder={GOAL_HINT}
          onChange={(e) => setGoal(e.target.value)}
        />
        {!title.trim() && !goal.trim() && (
          <div className="examples" data-guide="nt-examples">
            <span className="muted">试试</span>
            {EXAMPLES.map((ex) => (
              <button
                key={ex.name}
                type="button"
                className="chip"
                onClick={() => {
                  setTitle(ex.title);
                  setGoal(ex.goal);
                  document.getElementById('new-task-goal')?.focus();
                }}
              >
                {ex.name}
              </button>
            ))}
          </div>
        )}
        {canAssign && (
          <div className="assign-row" data-guide="nt-assign">
            <span className="muted">派给谁</span>
            <Picker value={assignee} label="负责人" options={assignOptions(members, viewerId)} onChange={setAssignee} />
            <span className="muted form-hint">
              {toOther ? '对方会收到提醒，确认后启动 Agent；做完由你或其他审批人验收。' : soloReview ? '马上开始。项目里还没有别人能审批，做完由你自己验收。' : '自己负责的任务马上开始，做完要由其他人审批。'}
              {onInvite && members.length < 2 && (
                <>
                  {' '}
                  想派给别人？先
                  <button type="button" className="link" onClick={onInvite}>
                    邀请同事
                  </button>
                </>
              )}
            </span>
          </div>
        )}
        <ScheduleFields value={schedule} onChange={setSchedule} projectTasks={projectTasks} />
        <div className="form-actions">
          {goal.trim().length < 4 && <span className="muted form-hint">写下要做什么后就可以开始</span>}
          <button type="button" className="btn ghost" onClick={onCancel}>
            取消
          </button>
          <button type="submit" className="btn primary" data-guide="nt-submit" disabled={busy || goal.trim().length < 4}>
            {busy && <Loader2 size={14} className="spin" />}
            {toOther ? `派给 ${personName(assignee, members)}` : '开始'}
          </button>
        </div>
      </form>
    </section>
  );
}
