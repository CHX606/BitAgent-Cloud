import { useCallback, useEffect, useMemo, useState } from 'react';
import { Check, Circle, GitMerge, Loader2, MessageSquare, RotateCcw } from 'lucide-react';
import { formatTokens, personName, shortSha, needsSync } from './format';
import { LineThread } from './LineComments';
import { lineDrafts, type LineDraft } from './lineDrafts';
import { buildFeedback, commentPlace, reviewApi, type ReviewComment } from './reviewApi';
import { DisclosureBox } from './DisclosureBox';
import { RevertBox } from './RevertBox';
import type { AgentTask, ApprovalFacts, ApprovalReview, MemberItem, PatchApproval, TraceSpan } from './types';
import { inline } from './RichText';
import { useDraft } from './useDraft';
import { Empty, FileDiff, type DiffReview, type LineKey } from './ui';
import { useReviewComments } from './useReviewComments';

export type PanelTab = 'changes' | 'usage';

const APPROVAL_STATE: Record<string, string> = {
  PENDING: '待审批',
  APPROVED: '已批准',
  REJECTED: '已关闭',
  SUPERSEDED: '已被新版替代',
};

const SPAN_LABEL: Record<string, string> = {
  ORCHESTRATOR: '整轮执行',
  LLM_CALL: '模型调用',
  SUBAGENT_LLM_CALL: '调查员调用模型',
  SUBAGENT_READONLY: '调查员',
  MCP_PUBLIC: '读取 Issue 与规范',
  SANDBOX_VERIFICATION: '自动跑测试',
};

function duration(ms: number): string {
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)} s` : `${Math.round(ms)} ms`;
}

function Usage({ task, spans }: { task: AgentTask; spans: TraceSpan[] }) {
  // 同类环节合并成一行：次数、总耗时、总 Token
  const rows = useMemo(() => {
    const m = new Map<string, { label: string; count: number; ms: number; tokens: number }>();
    for (const s of spans) {
      const label = SPAN_LABEL[s.span_kind] ?? s.name;
      const r = m.get(label) ?? { label, count: 0, ms: 0, tokens: 0 };
      r.count += 1;
      r.ms += s.duration_ms || 0;
      r.tokens += s.tokens_used || 0;
      m.set(label, r);
    }
    return [...m.values()].sort((a, b) => b.ms - a.ms);
  }, [spans]);
  const max = Math.max(1, ...rows.map((r) => r.ms));

  return (
    <div className="usage">
      <dl className="usage-figures">
        <div>
          <dt>Tokens</dt>
          <dd>
            {formatTokens(task.tokens_used)}
            <span> / {formatTokens(task.token_budget)}</span>
          </dd>
        </div>
        <div>
          <dt>步数</dt>
          <dd>
            {task.steps_used}
            <span> / {task.max_steps}</span>
          </dd>
        </div>
      </dl>
      {rows.length === 0 ? (
        <Empty title="暂无耗时记录" />
      ) : (
        <ul className="usage-rows">
          {rows.map((r) => (
            <li key={r.label}>
              <div className="usage-line">
                <span>
                  {r.label}
                  {r.count > 1 && <span className="muted"> × {r.count}</span>}
                </span>
                <span className="num muted">
                  {r.tokens ? `${formatTokens(r.tokens)} · ` : ''}
                  {duration(r.ms)}
                </span>
              </div>
              <div className="usage-bar">
                <span style={{ width: `${Math.max(1, (r.ms / max) * 100)}%` }} />
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** 只有默认的“1 位维护者”时不显示进度，避免干扰 */
function needsProgress(review?: ApprovalReview): review is ApprovalReview {
  return Boolean(review && review.requirements.some((r) => r.rule_id !== 'default' || r.required > 1));
}

/** 我这一票投下去后，是否所有规则都满足（用来决定按钮叫“批准”还是“批准并验收”） */
function myVoteCompletes(review: ApprovalReview | undefined, viewerId: string, isMaintainer: boolean): boolean {
  if (!review) return true;
  return review.requirements.every((r) => {
    if (r.satisfied) return true;
    const counts = r.approver_ids.length ? r.approver_ids.includes(viewerId) : isMaintainer;
    return counts && r.approved_by.length + 1 >= r.required;
  });
}

function ReviewProgress({ review, members }: { review: ApprovalReview; members: MemberItem[] }) {
  return (
    <ul className="req-list" aria-label="审批进度">
      {review.requirements.map((r) => {
        const pool = r.approver_ids.length ? r.approver_ids : r.approved_by;
        return (
          <li key={r.rule_id} data-ok={r.satisfied || undefined}>
            <span className="req-mark" aria-hidden>
              {r.satisfied ? <Check size={13} /> : <Circle size={11} />}
            </span>
            <span className="req-what">
              {r.rule_id === 'default' ? (
                '维护者'
              ) : r.rule_id === 'existing_tests' ? (
                <span className="req-warn" title={r.files.join(', ')}>
                  改了 {r.files.length} 个已有测试文件
                </span>
              ) : (
                <span className="mono">{r.pattern}</span>
              )}
            </span>
            <span className="req-who">
              {pool.map((u) => (
                <span key={u} className={r.approved_by.includes(u) ? 'req-person done' : 'req-person'}>
                  {personName(u, members)}
                </span>
              ))}
              {!r.approver_ids.length && r.approved_by.length < r.required && (
                <span className="req-person">任意维护者</span>
              )}
            </span>
            <span className="req-count num" title={r.unreachable ? '名单里去掉发起人后人数不够，请所有者调整规则' : undefined}>
              {r.approved_by.length}/{r.required}
              {r.unreachable && ' !'}
            </span>
          </li>
        );
      })}
    </ul>
  );
}

const noop = () => {};

export function ChangesPanel({
  task,
  approvals,
  spans,
  members,
  canReview,
  busy,
  viewKey = 'none',
  onDecide,
  onMerge,
  mergeProblem = null,
  freeze = '',
  isOwner = false,
  onRollback,
  tab,
  onTab,
  selfAuthored = false,
  viewerId = '',
  repoPath = '',
  sourceRepo = '',
  onPush,
  onRequestChanges,
  notify = noop,
  onChanged,
}: {
  task: AgentTask;
  approvals: PatchApproval[];
  spans: TraceSpan[];
  members: MemberItem[];
  canReview: boolean;
  busy: string | null;
  /** 草稿按“谁 + 哪个任务”存 */
  viewKey?: string;
  onDecide: (a: PatchApproval, decision: 'APPROVED' | 'REJECTED', comment: string) => void;
  onMerge: (force?: boolean) => void;
  /** 合并前的测试没跑起来：说明原因，由人决定要不要仍然合并 */
  mergeProblem?: string | null;
  /** 封版原因；只有所有者还能合并 */
  freeze?: string;
  isOwner?: boolean;
  onRollback: () => void;
  tab: PanelTab;
  onTab: (t: PanelTab) => void;
  selfAuthored?: boolean;
  viewerId?: string;
  /** 项目主仓库在服务器上的位置：合并后告诉用户怎么把改动拿走 */
  repoPath?: string;
  /** 导入时的原仓库：合并后可以一键推回它的新分支 */
  sourceRepo?: string;
  onPush?: () => Promise<string | null>;
  /** 要求修改：意见发给 Agent，这版补丁作废、Agent 在原分支上返工（不关闭任务） */
  onRequestChanges?: (text: string) => Promise<boolean>;
  notify?: (text: string, tone?: 'ok' | 'danger') => void;
  onChanged?: () => Promise<void> | void;
}) {
  const [pushedBranch, setPushedBranch] = useState<string | null>(null);
  const [pushing, setPushing] = useState(false);
  // approvals 按创建时间倒序：反过来就是第 1 版、第 2 版……
  const versions = useMemo(() => [...approvals].reverse(), [approvals]);
  const [versionIdx, setVersionIdx] = useState(versions.length - 1);
  // 审批面板的三个动作：批准 / 要求修改（最常用）/ 关闭任务（成果作废，要二次确认）
  const [mode, setMode] = useState<'none' | 'changes' | 'close'>('none');
  const [changes, setChanges] = useDraft(`${viewKey}:changes`);
  const [reason, setReason] = useState('');
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    setVersionIdx(versions.length - 1);
    setMode('none');
    setReason('');
    setExpanded(false);
  }, [task.task_id, versions.length]);

  const current = versions[versionIdx];
  const isLatest = versionIdx === versions.length - 1;
  const merged = Boolean(task.merge_result?.merged);
  const reverted = Boolean(task.merge_result?.reverted);
  const reviewHint = canReview ? undefined : '需要维护者权限';
  const longSummary = (current?.summary.length ?? 0) > 120;
  // 后端会告诉我们当前登录的人能不能审这一版、为什么不能、已经投过什么票
  const viewer = current?.review?.viewer;
  const canApprove = viewer ? viewer.can_review : canReview && !selfAuthored;
  const approveHint = viewer
    ? viewer.reason || undefined
    : selfAuthored
      ? '不能批准自己负责的任务，需要另一位维护者审批'
      : reviewHint;
  const canReject = viewer ? !viewer.vote && (viewer.can_review || canReview) : canReview;
  const completes = !viewer?.vote && myVoteCompletes(current?.review, viewerId, canReview);

  // ===== 逐行评审意见 =====
  const rc = useReviewComments(task.task_id, approvals, notify);
  const currentId = current?.approval_id ?? '';
  const canComment = rc.canWrite && isLatest && current?.status === 'PENDING';
  const unresolved = useMemo(() => rc.items.filter((c) => !c.resolved_at), [rc.items]);
  const toSend = useMemo(() => unresolved.filter((c) => c.approval_id === currentId), [unresolved, currentId]);
  const feedback = useMemo(() => buildFeedback(toSend, changes), [toSend, changes]);
  // 当前这一版的意见：文件 -> 行 -> 几条
  const reviews = useMemo(() => {
    const byFile = new Map<string, Map<string, ReviewComment[]>>();
    for (const c of rc.items) {
      if (c.approval_id !== currentId) continue;
      const lines = byFile.get(c.path) ?? new Map<string, ReviewComment[]>();
      byFile.set(c.path, lines);
      const key = `${c.side}:${c.line}`;
      lines.set(key, [...(lines.get(key) ?? []), c]);
    }
    return byFile;
  }, [rc.items, currentId]);
  const { reload, resolve, remove } = rc;
  const renderThread = useCallback<DiffReview['renderThread']>(
    (path, line, writing, close) => {
      const [side, no] = line.split(':') as ['new' | 'old', string];
      return (
        <LineThread
          comments={reviews.get(path)?.get(line) ?? []}
          members={members}
          viewerId={viewerId}
          canWrite={rc.canWrite}
          onResolve={resolve}
          onRemove={remove}
          compose={
            writing
              ? {
                  label: `对${side === 'old' ? '删掉的' : ''}第 ${no} 行的意见`,
                  initial: lineDrafts.text(viewKey, currentId, path, line),
                  onDraft: (text) => lineDrafts.save(viewKey, currentId, path, line, text),
                  onSubmit: async (body) => {
                    await reviewApi.add(currentId, { path, line: Number(no), side, body });
                    lineDrafts.save(viewKey, currentId, path, line, '');
                    await reload();
                    close();
                  },
                  onClose: () => {
                    lineDrafts.save(viewKey, currentId, path, line, '');
                    close();
                  },
                }
              : undefined
          }
        />
      );
    },
    [reviews, members, viewerId, rc.canWrite, resolve, remove, reload, currentId, viewKey]
  );
  const diffReviews = useMemo(
    () =>
      new Map<string, DiffReview>(
        (current?.file_diffs ?? []).map((f) => [
          f.path,
          {
            canWrite: canComment,
            lines: new Map([...(reviews.get(f.path) ?? [])].map(([k, cs]) => [k as LineKey, cs.filter((c) => !c.resolved_at).length])),
            renderThread,
            drafts: lineDrafts.all(viewKey).filter((d) => d.approvalId === currentId && d.path === f.path).map((d) => d.line),
          },
        ])
      ),
    // 不依赖 file_diffs：每次刷新详情它都是新数组，内容只随版本变
    [currentId, canComment, reviews, renderThread]
  );
  // 正写着，别人先处理了这一版：没发出去的意见不能就这么没了
  const latest = versions[versions.length - 1];
  const openId = latest?.status === 'PENDING' ? latest.approval_id : '';
  const [dropped, setDropped] = useState(0);
  const stranded = useMemo(
    () => lineDrafts.all(viewKey).filter((d) => d.approvalId !== openId),
    // dropped 只用来在处理完之后重新读一遍
    [viewKey, openId, dropped]
  );
  const strandedText = stranded.map((d) => `${draftPlace(d)}：${d.text.trim()}`).join('\n');
  const clearStranded = () => {
    lineDrafts.drop(viewKey, stranded);
    setDropped((n) => n + 1);
  };

  return (
    <aside className="changes" data-guide="changes" aria-label="改动与审批">
      <h2 className="sr-only">改动与审批</h2>
      <div className="pane-tabs" role="tablist" aria-label="改动面板">
        <button type="button" role="tab" aria-selected={tab === 'changes'} onClick={() => onTab('changes')}>
          改动
        </button>
        <button type="button" role="tab" aria-selected={tab === 'usage'} onClick={() => onTab('usage')}>
          用量
        </button>
      </div>

      {/* 切到“用量”只是藏起来：正在写的行意见和修改意见还在 */}
        <div className="changes-body" hidden={tab !== 'changes'}>
          {!current ? (
            <Empty title="还没有改动">
              {task.status === 'ASSIGNED' ? '负责人开始后，Agent 提交的补丁会显示在这里。' : 'Agent 提交补丁后会显示在这里。'}
            </Empty>
          ) : (
            <>
              <section className="review" data-state={current.status}>
                <div className="review-head">
                  <span className="review-state">{APPROVAL_STATE[current.status] ?? current.status}</span>
                  {current.reviewer_id && current.status !== 'PENDING' && current.status !== 'SUPERSEDED' && (
                    <span className="muted">{personName(current.reviewer_id, members)}</span>
                  )}
                  {versions.length > 1 && (
                    <span className="versions" role="group" aria-label="补丁版本">
                      {versions.map((v, i) => (
                        <button
                          key={v.approval_id}
                          type="button"
                          aria-pressed={i === versionIdx}
                          title={APPROVAL_STATE[v.status] ?? v.status}
                          onClick={() => {
                            setVersionIdx(i);
                            setExpanded(false);
                          }}
                        >
                          v{i + 1}
                        </button>
                      ))}
                    </span>
                  )}
                </div>

                {current.summary && (
                  <>
                    <p className={`prose summary${longSummary && !expanded ? ' clamp' : ''}`}>{inline(current.summary)}</p>
                    {longSummary && (
                      <button type="button" className="link" onClick={() => setExpanded((v) => !v)}>
                        {expanded ? '收起' : '展开'}
                      </button>
                    )}
                  </>
                )}
                {current.review_comment && current.status === 'REJECTED' && (
                  <p className="prose muted">关闭原因：{current.review_comment}</p>
                )}

                {current.review?.facts && <PlatformFacts facts={merged && task.status === 'SUCCEEDED' ? { ...current.review.facts, overlaps: [] } : current.review.facts} />}

                {(current.status === 'PENDING' || current.status === 'APPROVED') && needsProgress(current.review) && (
                  <ReviewProgress review={current.review} members={members} />
                )}
                {current.status === 'PENDING' && isLatest && selfAuthored && !viewer?.vote && (
                  <p className="review-note">
                    {canApprove
                      ? '项目里除了你没有别人能审批，可以自己批准；这一票会记在操作记录里。'
                      : '这是你负责的任务，需要其他人审批。'}
                  </p>
                )}
                {/* 按钮不能点时，把原因直接写出来，不只藏在悬停提示里 */}
                {current.status === 'PENDING' && isLatest && !selfAuthored && !canApprove && !viewer?.vote && approveHint && (
                  <p className="review-note">{approveHint}</p>
                )}
                {current.status === 'PENDING' && isLatest && viewer?.vote === 'APPROVED' && (
                  <p className="review-note">你已批准，等待其他审批人。</p>
                )}
                {current.status === 'PENDING' && isLatest && (
                  <div className="review-actions" data-guide="review-actions">
                    {mode === 'none' && (
                      <>
                        <button
                          type="button"
                          className="btn primary"
                          disabled={!canApprove || Boolean(busy)}
                          title={approveHint}
                          onClick={() => onDecide(current, 'APPROVED', '')}
                        >
                          {busy === 'decide' ? <Loader2 size={14} className="spin" /> : <Check size={14} />}
                          {completes ? '批准并验收' : '批准'}
                        </button>
                        {onRequestChanges && (
                          <button
                            type="button"
                            className="btn"
                            disabled={!(canReview || selfAuthored) || Boolean(busy)}
                            title="把意见发给 Agent，它在原分支上改好后提交新一版，任务不会关闭"
                            onClick={() => {
                              setMode('changes');
                              void reload(); // 别人刚写的意见也要带上
                            }}
                          >
                            <MessageSquare size={14} />
                            要求修改
                          </button>
                        )}
                        <button
                          type="button"
                          className="btn ghost"
                          disabled={!canReject || Boolean(busy)}
                          title={canReject ? '不再需要这个任务：关闭后改动作废，不能再返工' : approveHint}
                          onClick={() => setMode('close')}
                        >
                          关闭任务
                        </button>
                        {unresolved.length > 0 && (
                          <p className="review-note rv-open-count">
                            还有 {unresolved.length} 条意见没解决
                            {unresolved.length > toSend.length && `（之前的版本 ${unresolved.length - toSend.length} 条）`}
                          </p>
                        )}
                      </>
                    )}
                    {mode === 'changes' && onRequestChanges && (
                      <form
                        className="changes-form"
                        onSubmit={async (e) => {
                          e.preventDefault();
                          if (!feedback.text || feedback.over) return;
                          if (await onRequestChanges(feedback.text)) {
                            setMode('none');
                            setChanges('');
                          }
                        }}
                      >
                        {toSend.length > 0 && (
                          <div className="rv-attached">
                            <p>会一起发给 Agent 的 {toSend.length} 条行意见：</p>
                            <ul>
                              {toSend.map((c) => (
                                <li key={c.comment_id}>
                                  <span className="mono">{commentPlace(c)}</span> {c.body}
                                </li>
                              ))}
                            </ul>
                          </div>
                        )}
                        <label htmlFor="changes-text">
                          {toSend.length > 0
                            ? '总体意见，可以不写（这版补丁作废，Agent 在原分支上接着改）'
                            : '要 Agent 改什么（这版补丁作废，Agent 在原分支上接着改）'}
                        </label>
                        <textarea
                          id="changes-text"
                          autoFocus
                          rows={3}
                          maxLength={4000}
                          placeholder="例如：错误码改成 409；补一条并发写入的测试"
                          value={changes}
                          onChange={(e) => setChanges(e.target.value)}
                        />
                        {feedback.over > 0 ? (
                          <p className="rv-error" role="alert">
                            一次最多发 4000 字，现在多了 {feedback.over} 字。请精简总体意见，或把不急的行意见先标为已解决。
                          </p>
                        ) : (
                          feedback.shortened && <p className="review-note">内容较多，引用的代码会截短，意见一条不少。</p>
                        )}
                        <div className="review-actions">
                          <button type="submit" className="btn primary" disabled={!feedback.text || feedback.over > 0 || Boolean(busy)}>
                            发给 Agent 返工
                          </button>
                          <button type="button" className="btn ghost" onClick={() => setMode('none')}>
                            取消
                          </button>
                        </div>
                      </form>
                    )}
                    {mode === 'close' && (
                      <form
                        className="reject-form"
                        onSubmit={(e) => {
                          e.preventDefault();
                          onDecide(current, 'REJECTED', reason.trim());
                        }}
                      >
                        <p className="review-note">
                          关闭后任务结束，Agent 已经做的改动全部作废，不能再返工。只是想让它改一改的话，请用“要求修改”。
                        </p>
                        <label htmlFor="reject-reason" className="sr-only">
                          关闭原因
                        </label>
                        <input
                          id="reject-reason"
                          autoFocus
                          placeholder="关闭原因（必填）"
                          value={reason}
                          onChange={(e) => setReason(e.target.value)}
                        />
                        <button type="submit" className="btn danger" disabled={!reason.trim() || Boolean(busy)}>
                          确认关闭任务
                        </button>
                        <button type="button" className="btn ghost" onClick={() => setMode('none')}>
                          取消
                        </button>
                      </form>
                    )}
                  </div>
                )}

                {isLatest && task.status === 'SUCCEEDED' && merged && !reverted && canReview && sourceRepo && onPush && (
                  <div className="pull-hint">
                    {pushedBranch ? (
                      <p className="review-note">
                        已推到原仓库的新分支 <span className="mono">{pushedBranch}</span>，到原仓库里合并它（或发起合并请求）就行。
                      </p>
                    ) : (
                      <>
                        <p className="review-note">改动已经合并进 BitAgent 的项目副本。推到原仓库的一个新分支，再在原仓库里决定要不要合并：</p>
                        <div className="review-actions">
                          <button
                            type="button"
                            className="btn primary"
                            disabled={pushing || !canReview}
                            title={reviewHint}
                            onClick={async () => {
                              setPushing(true);
                              setPushedBranch(await onPush());
                              setPushing(false);
                            }}
                          >
                            {pushing && <Loader2 size={14} className="spin" />}
                            推到原仓库
                          </button>
                        </div>
                      </>
                    )}
                  </div>
                )}
                {isLatest && task.status === 'SUCCEEDED' && merged && !reverted && repoPath && !sourceRepo && (
                  <div className="pull-hint">
                    <p className="review-note">改动已经在 BitAgent 的项目仓库里。要拿到你自己的代码目录，在那里运行：</p>
                    <code className="mono">git pull "{repoPath}" main</code>
                  </div>
                )}
                {isLatest && task.status === 'SUCCEEDED' && (
                  <div className="review-actions">
                    {merged ? (
                      <span className={reverted ? 'merged-note rv-merged-off' : 'merged-note'}>
                        <GitMerge size={14} /> {reverted ? '合并过' : '已合并'}
                        {task.merge_result?.merged_commit && (
                          <span className="mono">{shortSha(task.merge_result.merged_commit)}</span>
                        )}
                      </span>
                    ) : (
                      <>
                        {needsSync(task) && (
                          <div className="merge-note" role="status">
                            <p className="danger-text">{task.merge_result?.message || '和最新主干合不到一起'}</p>
                            {onRequestChanges && (canReview || selfAuthored) && (
                              <button type="button" className="btn primary" disabled={Boolean(busy)} onClick={() => void onRequestChanges('同步主干')}>
                                让 Agent 同步主干并修好
                              </button>
                            )}
                          </div>
                        )}
                        {mergeProblem && <p className="merge-note warn-text">{mergeProblem}</p>}
                        {freeze && <p className="merge-note warn-text">封版中：{freeze}{isOwner ? '。你是所有者，紧急修复仍可以合并。' : '，暂时不能合并。'}</p>}
                        <button
                          type="button"
                          className={needsSync(task) ? 'btn' : 'btn primary'}
                          disabled={!canReview || Boolean(busy) || (Boolean(freeze) && !isOwner)}
                          title={reviewHint}
                          onClick={() => onMerge(Boolean(mergeProblem))}
                        >
                          {busy === 'merge' ? <Loader2 size={14} className="spin" /> : <GitMerge size={14} />}
                          {mergeProblem ? '仍要合并' : needsSync(task) ? '再试一次合并' : '合并到主干'}
                        </button>
                        {busy === 'merge' && <span className="muted merge-note">主干有新改动时会先合在一起跑一遍测试，可能要几十秒…</span>}
                      </>
                    )}
                  </div>
                )}

                {isLatest && task.status === 'SUCCEEDED' && merged && (
                  <RevertBox
                    key={task.task_id}
                    task={task}
                    members={members}
                    canRevert={canReview}
                    sourceRepo={sourceRepo}
                    notify={notify}
                    onChanged={onChanged}
                  />
                )}

                {isLatest && task.status === 'FAILED' && current.status === 'APPROVED' && (
                  <div className="review-actions">
                    <button
                      type="button"
                      className="btn ghost"
                      disabled={!canReview || Boolean(busy)}
                      title={reviewHint}
                      onClick={onRollback}
                    >
                      <RotateCcw size={14} />
                      撤销这次改动
                    </button>
                  </div>
                )}
              </section>

              {stranded.length > 0 && (
                <section className="rv-stranded" aria-label="没发出去的行意见">
                  <p>你有 {stranded.length} 条行意见没发出去，那一版已经被处理了：</p>
                  <ul>
                    {stranded.map((d) => (
                      <li key={`${d.approvalId}:${d.path}:${d.line}`}>
                        <span className="mono">{draftPlace(d)}</span> {d.text}
                      </li>
                    ))}
                  </ul>
                  <div className="review-actions">
                    {openId && onRequestChanges && (canReview || selfAuthored) && (
                      <button
                        type="button"
                        className="btn"
                        onClick={() => {
                          setVersionIdx(versions.length - 1);
                          setChanges([changes.trim(), strandedText].filter(Boolean).join('\n'));
                          setMode('changes');
                          clearStranded();
                        }}
                      >
                        放进对新一版的修改意见
                      </button>
                    )}
                    <button
                      type="button"
                      className="btn ghost"
                      onClick={() =>
                        void navigator.clipboard
                          .writeText(strandedText)
                          .then(() => notify('已复制'))
                          .catch(() => notify('没复制成功，请手动选中文字复制', 'danger'))
                      }
                    >
                      复制
                    </button>
                    <button type="button" className="btn ghost" onClick={clearStranded}>
                      不要了
                    </button>
                  </div>
                </section>
              )}

              <div className="diff-list">
                {reviewOrder(current.file_diffs).map((f) => (
                  <FileDiff key={`${current.approval_id}:${f.path}`} file={f} review={diffReviews.get(f.path)} />
                ))}
              </div>
            </>
          )}
        </div>

      {tab === 'usage' && (
        <div className="changes-body">
          <Usage task={task} spans={spans} />
          <DisclosureBox taskId={task.task_id} stamp={`${task.status}:${task.steps_used}`} />
        </div>
      )}
    </aside>
  );
}

const OPEN_STATUS_LABEL: Record<string, string> = {
  QUEUED: '排队中',
  WAITING_INPUT: '等人回答',
  PLANNING: '写方案',
  PLAN_REVIEW: '方案待审',
  RUNNING: '执行中',
  WAITING_APPROVAL: '待审批',
  RESUMING: '验收中',
  VERIFYING: '验收中',
  SUCCEEDED: '验收通过、未合并',
};

const draftPlace = (d: LineDraft) => `${d.path} ${d.line.startsWith('old') ? '删掉的' : ''}第 ${d.line.split(':')[1]} 行`;

/** 评审顺序：先正式代码，再文档和配置，最后测试；同类里保持原来的顺序 */
function reviewOrder<T extends { path: string }>(files: T[]): T[] {
  const rank = (p: string) => (/(^|\/)(tests?|__tests__)\/|(^|\/)test_|[._]test\.|\.spec\./.test(p) ? 2 : /\.(md|rst|txt|json|ya?ml|toml|cfg|ini)$/i.test(p) ? 1 : 0);
  return [...files].sort((a, b) => rank(a.path) - rank(b.path));
}

/** 平台核对：从补丁里数出来的事实，审批人不用只看 Agent 的总结 */
function PlatformFacts({ facts }: { facts: ApprovalFacts }) {
  const short = (xs: string[]) => (xs.length > 3 ? `${xs.slice(0, 3).join('、')} 等 ${xs.length} 个` : xs.join('、'));
  return (
    <ul className="platform-facts" aria-label="平台核对">
      <li>
        改了 {facts.files} 个文件{facts.new_files.length ? `（新建 ${facts.new_files.length} 个）` : ''}，+{facts.added_lines} −
        {facts.removed_lines} 行
      </li>
      {facts.test_check?.status === 'passed' && <li className="ok">提交前已跑全部测试，通过</li>}
      {facts.test_check?.status === 'unavailable' && <li className="warn">提交前没能跑测试：{facts.test_check.message}</li>}
      {facts.test_check?.status === 'failed' && (
        <li className="danger">
          提交前的测试没过，直接批准的话验收多半也过不了
          {facts.test_check.failed_tests?.length ? `：弄坏了 ${short(facts.test_check.failed_tests)}` : ''}
          {facts.test_check.output && (
            <details>
              <summary>看输出</summary>
              <pre>{facts.test_check.output}</pre>
            </details>
          )}
        </li>
      )}
      <li>{facts.new_tests.length ? `新增测试文件：${short(facts.new_tests)}` : '没有新增测试文件'}</li>
      {(facts.dependency_files ?? []).length > 0 && <li className="warn">改了依赖：{short(facts.dependency_files!)}，合并后会装进项目，看一眼加的包是不是需要的</li>}
      {(facts.deleted_files ?? []).length > 0 && <li className="warn">删除了文件：{short(facts.deleted_files!)}</li>}
      {facts.modified_tests.length > 0 && <li className="warn">改了已有测试：{short(facts.modified_tests)}</li>}
      {facts.conflict_markers.length > 0 && <li className="danger">还留着冲突标记：{short(facts.conflict_markers)}</li>}
      {(facts.secrets ?? []).slice(0, 5).map((s) => (
        <li key={`${s.path}:${s.line}`} className={s.level === 'block' ? 'danger' : 'warn'}>
          {s.level === 'block' ? '疑似真实密钥' : '可能的硬编码密码'}：{s.path} 第 {s.line} 行（{s.kind}，{s.preview}）
        </li>
      ))}
      {facts.overlaps.map((o) => (
        <li key={o.task_id} className="warn">
          任务「{o.title}」（{OPEN_STATUS_LABEL[o.status] ?? o.status}）也改了 {short(o.files)}，先合并的一方之后另一方要同步主干
        </li>
      ))}
    </ul>
  );
}
