import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  BookMarked,
  CheckCircle2,
  Cpu,
  GitBranch,
  GitMerge,
  GitPullRequest,
  Layers,
  Monitor,
  Moon,
  Plus,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  Sparkles,
  Sun,
  Terminal,
  X,
} from 'lucide-react';
import { cloudApi } from './api';
import type {
  AgentTask,
  ColorSchemeMode,
  PatchApproval,
  PlatformOverview,
  TaskEvent,
  TraceSpan,
} from './types';

type TabId = 'tasks' | 'timeline' | 'approvals' | 'sandbox' | 'memories';

const TABS: Array<{ id: TabId; label: string; icon: React.ReactNode }> = [
  { id: 'tasks', label: '并发任务与 Worktree 分支', icon: <GitBranch size={15} /> },
  { id: 'timeline', label: '游标回放与 Span 瀑布树', icon: <Activity size={15} /> },
  { id: 'approvals', label: '跨人接力 Diff 审批与差分验收', icon: <GitPullRequest size={15} /> },
  { id: 'sandbox', label: 'Docker 预热池与风控审计', icon: <Cpu size={15} /> },
  { id: 'memories', label: '三层团队记忆治理', icon: <BookMarked size={15} /> },
];

const PROJECT_ID = 'proj_commerce_core';

function applyTheme(mode: ColorSchemeMode) {
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) meta.setAttribute('content', mode);
  try {
    localStorage.setItem('ba-color-scheme', mode);
  } catch {
    // ignore
  }
}

function DiffBlock({ diff }: { diff: string }) {
  const lines = (diff || '').split('\n');
  return (
    <div className="diff-box" role="region" aria-label="多文件补丁 Unified Diff">
      {lines.map((ln, idx) => {
        let cls = 'diff-line';
        if (ln.startsWith('@@')) cls += ' diff-hunk';
        else if (ln.startsWith('+') && !ln.startsWith('+++')) cls += ' diff-add';
        else if (ln.startsWith('-') && !ln.startsWith('---')) cls += ' diff-del';
        return (
          <div key={idx} className={cls}>
            {ln || ' '}
          </div>
        );
      })}
    </div>
  );
}

export default function App() {
  const [activeTab, setActiveTab] = useState<TabId>('tasks');
  const [theme, setTheme] = useState<ColorSchemeMode>('light dark');
  const [viewerId, setViewerId] = useState<string>('bob_maintainer');
  const [toast, setToast] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const [overview, setOverview] = useState<PlatformOverview | null>(null);
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [taskEvents, setTaskEvents] = useState<TaskEvent[]>([]);
  const [taskSpans, setTaskSpans] = useState<TraceSpan[]>([]);
  const [taskApprovals, setTaskApprovals] = useState<PatchApproval[]>([]);
  const [lastCursorSeq, setLastCursorSeq] = useState<number>(0);

  const newTaskDialogRef = useRef<HTMLDialogElement | null>(null);
  const [newTitle, setNewTitle] = useState<string>('补充订单运费满额免邮规则');
  const [newGoal, setNewGoal] = useState<string>(
    '在 src/pricing.py 中检验金额非负约束并保持现有计价单测通过，不触碰 legacy_report。'
  );

  const notify = useCallback((msg: string) => {
    setToast(msg);
    window.setTimeout(() => {
      setToast((c) => (c === msg ? null : c));
    }, 4200);
  }, []);

  const loadTaskInspector = useCallback(
    async (taskId: string) => {
      try {
        const detail = await cloudApi.getTaskDetail(taskId, viewerId);
        setTaskEvents(detail.events);
        setTaskSpans(detail.spans);
        setTaskApprovals(detail.approvals);
        setLastCursorSeq(detail.events.length ? detail.events[detail.events.length - 1].seq : 0);
      } catch (err) {
        notify(`加载任务详情失败：${err instanceof Error ? err.message : String(err)}`);
      }
    },
    [notify, viewerId]
  );

  const loadOverview = useCallback(async () => {
    try {
      const ov = await cloudApi.getOverview(PROJECT_ID, viewerId);
      setOverview(ov);
      const targetId = selectedTaskId ?? ov.tasks[0]?.task_id ?? null;
      if (targetId) {
        setSelectedTaskId(targetId);
        await loadTaskInspector(targetId);
      }
    } catch (err) {
      notify(`加载平台数据失败：${err instanceof Error ? err.message : String(err)}`);
    }
  }, [loadTaskInspector, notify, selectedTaskId, viewerId]);

  useEffect(() => {
    void loadOverview();
  }, [loadOverview]);

  const handleResumeCursorPoll = async () => {
    if (!selectedTaskId) return;
    try {
      const delta = await cloudApi.getTaskEventsCursor(selectedTaskId, lastCursorSeq);
      if (delta.events.length > 0) {
        setTaskEvents((prev) => [...prev, ...delta.events]);
        setLastCursorSeq(delta.last_seq);
        notify(`按游标 after_seq=${delta.after_seq} 增量拉取 ${delta.events.length} 条新事件`);
      } else {
        notify(`游标 seq=${lastCursorSeq} 已是最新，零事件丢失`);
      }
    } catch (err) {
      notify(`游标增量拉取失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleDecideApproval = async (approval: PatchApproval, decision: 'APPROVED' | 'REJECTED') => {
    setBusy(`decide:${approval.approval_id}`);
    try {
      const res = await cloudApi.decideApproval(approval.approval_id, {
        reviewer_id: viewerId,
        expected_version: approval.version,
        decision,
        comment: decision === 'APPROVED' ? 'Maintainer 跨会话审阅通过，执行热池基线差分验证' : '驳回重改',
      });
      notify(
        decision === 'APPROVED'
          ? `CAS 批准并完成热池差分验收：任务状态 ${res.task.status}`
          : '已驳回该补丁提案'
      );
      await loadOverview();
    } catch (err) {
      notify(`RBAC / CAS 拦截：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(null);
    }
  };

  const handleMergeTask = async (task: AgentTask) => {
    setBusy(`merge:${task.task_id}`);
    try {
      const res = await cloudApi.mergeTask(task.task_id, viewerId);
      const mr = res.merge_report as { merged?: boolean; message?: string };
      notify(mr.merged ? `分支已合入主干：${mr.message}` : `检测到三方合并冲突：${mr.message}`);
      await loadOverview();
    } catch (err) {
      notify(`合并操作拦截：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(null);
    }
  };

  const handleCreateTask = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy('create-task');
    try {
      const res = await cloudApi.createTask({
        project_id: PROJECT_ID,
        creator_id: viewerId,
        title: newTitle,
        goal: newGoal,
        auto_run_phase1: true,
        use_live_llm: true,
      });
      newTaskDialogRef.current?.close();
      notify(`已派生独立分支 ${res.task.branch_name} 并挂起等待审批 (${res.task.status})`);
      setSelectedTaskId(res.task.task_id);
      await loadOverview();
      setActiveTab('approvals');
    } catch (err) {
      notify(`创建任务拦截：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(null);
    }
  };

  const handleTabKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    e.preventDefault();
    const i = TABS.findIndex((t) => t.id === activeTab);
    const next = e.key === 'ArrowRight' ? (i + 1) % TABS.length : (i - 1 + TABS.length) % TABS.length;
    setActiveTab(TABS[next].id);
  };

  const handleDialogBackdrop = (e: React.MouseEvent<HTMLDialogElement>) => {
    const dlg = newTaskDialogRef.current;
    if (!dlg || e.target !== dlg) return;
    const r = dlg.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) {
      dlg.close();
    }
  };

  const activeTask = overview?.tasks.find((t) => t.task_id === selectedTaskId) ?? overview?.tasks[0] ?? null;
  const p1 = overview?.benchmarks.phase1_worktree_handoff;
  const p2 = overview?.benchmarks.phase2_sandbox_pool;
  const pool = overview?.sandbox_pool;
  const maxSpanMs = Math.max(1, ...taskSpans.map((s) => s.duration_ms));

  return (
    <div className="app-shell">
      <header className="top-header">
        <div className="brand-row">
          <div className="brand-icon" aria-hidden="true">
            BA
          </div>
          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <strong style={{ fontSize: 15 }}>BitAgent Cloud</strong>
              <span className="badge badge-accent">云端多人协同研发 Agent 平台</span>
            </div>
            <div style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
              Git Worktree 同仓并发 · PostgreSQL 游标接力状态机 · Docker 禁网热池差分验收 · 动静分离 MCP
            </div>
          </div>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
          <label htmlFor="rbac-user-select" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
            当前登录成员 (RBAC)
          </label>
          <select
            id="rbac-user-select"
            value={viewerId}
            onChange={(e) => setViewerId(e.target.value)}
            style={{
              padding: '5px 10px',
              borderRadius: 8,
              border: '1px solid var(--border-hairline)',
              background: 'var(--bg-surface)',
              color: 'var(--text-primary)',
              fontSize: 12.5,
            }}
          >
            <option value="bob_maintainer">bob_maintainer (Maintainer · 可审批/合并)</option>
            <option value="carol_owner">carol_owner (Owner · 全量权限)</option>
            <option value="alice_dev">alice_dev (Developer · 可建分支任务/禁批主干)</option>
            <option value="dave_viewer">dave_viewer (Viewer · 仅只读回放)</option>
          </select>

          <div className="theme-group" role="group" aria-label="配色主题">
            <button
              type="button"
              aria-pressed={theme === 'light dark'}
              onClick={() => {
                setTheme('light dark');
                applyTheme('light dark');
              }}
            >
              <Monitor size={13} />
              <span>系统</span>
            </button>
            <button
              type="button"
              aria-pressed={theme === 'light'}
              onClick={() => {
                setTheme('light');
                applyTheme('light');
              }}
            >
              <Sun size={13} />
              <span>浅色</span>
            </button>
            <button
              type="button"
              aria-pressed={theme === 'dark'}
              onClick={() => {
                setTheme('dark');
                applyTheme('dark');
              }}
            >
              <Moon size={13} />
              <span>深色</span>
            </button>
          </div>
        </div>
      </header>

      <div className="nav-bar">
        <div role="tablist" aria-label="BitAgent Cloud 核心协同模块" onKeyDown={handleTabKeyDown}>
          {TABS.map((t) => (
            <button
              key={t.id}
              id={`tab-${t.id}`}
              role="tab"
              type="button"
              aria-selected={activeTab === t.id}
              aria-controls={`panel-${t.id}`}
              tabIndex={activeTab === t.id ? 0 : -1}
              onClick={() => setActiveTab(t.id)}
            >
              {t.icon}
              <span>{t.label}</span>
            </button>
          ))}
        </div>

        <div style={{ display: 'flex', gap: 8, paddingBlock: 6 }}>
          <button type="button" className="btn" onClick={() => void loadOverview()}>
            <RefreshCw size={13} />
            <span>同步状态</span>
          </button>
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => newTaskDialogRef.current?.showModal()}
          >
            <Plus size={14} />
            <span>新建并发分支任务</span>
          </button>
        </div>
      </div>

      <main className="workspace-container">
        {activeTab === 'tasks' && (
          <section id="panel-tasks" role="tabpanel" aria-labelledby="tab-tasks" style={{ display: 'grid', gap: 18 }}>
            <div className="kpi-row">
              <article className="card">
                <div className="eyebrow">Worktree 同仓并发隔离节省磁盘</div>
                <div className="kpi-big">
                  {p1
                    ? `${(p1.worktree_vs_full_clone.incremental_disk_saved_ratio * 100).toFixed(1)}%`
                    : '—'}
                </div>
                <div className="mono" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                  平均派生 {p1?.worktree_vs_full_clone.worktree_mean_ms ?? 0} ms vs 全量克隆{' '}
                  {p1?.worktree_vs_full_clone.full_clone_mean_ms ?? 0} ms
                </div>
              </article>

              <article className="card">
                <div className="eyebrow">Docker 禁网预热池端到端提速</div>
                <div className="kpi-big">
                  {p2 ? `${p2.comparison.end_to_end_speedup_mean.toFixed(2)}x` : '—'}
                </div>
                <div className="mono" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                  热池领用 {p2?.warm_pool_exec.lease_acquire_mean_ms ?? 0} ms vs 冷启容器{' '}
                  {p2?.cold_docker_run.container_boot_mean_ms ?? 0} ms
                </div>
              </article>

              <article className="card">
                <div className="eyebrow">跨会话 CAS 乐观锁防并发重复审批</div>
                <div className="kpi-big">
                  {p1?.cross_user_handoff_and_cas.single_winner_enforced ? '100% 唯一下发' : '已就绪'}
                </div>
                <div className="mono" style={{ fontSize: 12, color: 'var(--pass)' }}>
                  并发结果：{p1?.cross_user_handoff_and_cas.cas_outcomes.join(' / ') ?? '200 OK + 409 Conflict'}
                </div>
              </article>

              <article className="card">
                <div className="eyebrow">项目每日 Token 预算与熔断监控</div>
                <div className="kpi-big mono">
                  {overview?.project?.tokens_used_today ?? 0}{' '}
                  <span style={{ fontSize: 14, fontWeight: 500, color: 'var(--text-secondary)' }}>
                    / {overview?.project?.daily_token_budget ?? 300000}
                  </span>
                </div>
                <div className="mono" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                  单任务步数硬熔断上限：{overview?.project?.max_steps_per_task ?? 20} 步
                </div>
              </article>
            </div>

            <div className="card">
              <div className="card-header">
                <div>
                  <div className="eyebrow">项目仓库：{overview?.project?.name ?? PROJECT_ID}</div>
                  <h2 style={{ margin: '2px 0 0', fontSize: 15.5 }}>
                    多人同仓并发任务列表与异步状态机节点
                  </h2>
                </div>
                <span className="badge badge-accent mono">
                  活跃 Worktree：{overview?.active_worktrees.length ?? 0}
                </span>
              </div>

              <div tabIndex={0} role="region" aria-label="多人并发任务列表" className="table-wrapper">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>任务 ID / 隔离分支</th>
                      <th>任务标题</th>
                      <th>发起人</th>
                      <th>状态机节点</th>
                      <th>步数 / Token</th>
                      <th>基线差分结论</th>
                      <th>协同操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(overview?.tasks ?? []).map((t) => (
                      <tr
                        key={t.task_id}
                        data-selected={String(activeTask?.task_id === t.task_id)}
                        onClick={() => {
                          setSelectedTaskId(t.task_id);
                          void loadTaskInspector(t.task_id);
                        }}
                      >
                        <td className="mono">
                          <div style={{ fontWeight: 600 }}>{t.task_id}</div>
                          <div style={{ fontSize: 11.5, color: 'var(--text-secondary)' }}>{t.branch_name}</div>
                        </td>
                        <td style={{ fontWeight: 600 }}>{t.title}</td>
                        <td className="mono">{t.creator_id}</td>
                        <td>
                          <span
                            className={`badge ${
                              t.status === 'SUCCEEDED'
                                ? 'badge-pass'
                                : t.status === 'WAITING_APPROVAL'
                                  ? 'badge-warn'
                                  : t.status === 'FAILED'
                                    ? 'badge-danger'
                                    : 'badge-accent'
                            }`}
                          >
                            {t.status}
                          </span>
                        </td>
                        <td className="mono">
                          {t.steps_used}/{t.max_steps} · {t.tokens_used} tok
                        </td>
                        <td className="mono" style={{ fontSize: 12 }}>
                          {t.baseline_diff?.verdict ?? '待验收'}
                        </td>
                        <td onClick={(e) => e.stopPropagation()}>
                          {t.status === 'WAITING_APPROVAL' && (
                            <button
                              type="button"
                              className="btn btn-primary"
                              style={{ padding: '4px 9px', fontSize: 12 }}
                              onClick={() => {
                                setSelectedTaskId(t.task_id);
                                void loadTaskInspector(t.task_id);
                                setActiveTab('approvals');
                              }}
                            >
                              接力审阅 Diff
                            </button>
                          )}
                          {t.status === 'SUCCEEDED' && !t.merge_result?.merged && (
                            <button
                              type="button"
                              className="btn btn-pass"
                              style={{ padding: '4px 9px', fontSize: 12 }}
                              disabled={busy === `merge:${t.task_id}`}
                              onClick={() => void handleMergeTask(t)}
                            >
                              <GitMerge size={12} />
                              <span>合并入 main</span>
                            </button>
                          )}
                          {t.merge_result?.merged && (
                            <span className="badge badge-pass">已合入主干</span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          </section>
        )}

        {activeTab === 'timeline' && (
          <section id="panel-timeline" role="tabpanel" aria-labelledby="tab-timeline" className="split-grid">
            <div className="card" style={{ display: 'grid', gap: 12 }}>
              <div className="card-header" style={{ marginBottom: 0 }}>
                <div>
                  <div className="eyebrow">SSE / 游标断点续传事件流</div>
                  <h2 style={{ margin: '2px 0 0', fontSize: 15.5 }}>
                    任务 {activeTask?.task_id ?? ''} 单调递增游标 (seq={lastCursorSeq})
                  </h2>
                </div>
                <button type="button" className="btn" onClick={() => void handleResumeCursorPoll()}>
                  <Terminal size={13} />
                  <span>按 after_seq={lastCursorSeq} 续传</span>
                </button>
              </div>

              <div style={{ display: 'grid', gap: 8, maxHeight: 520, overflowY: 'auto' }}>
                {taskEvents.map((ev) => (
                  <div
                    key={ev.seq}
                    style={{
                      padding: '10px 12px',
                      borderRadius: 9,
                      border: '1px solid var(--border-hairline)',
                      background: 'var(--bg-subtle)',
                    }}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12 }}>
                      <span className="badge badge-accent mono">
                        seq #{ev.seq} · {ev.event_type}
                      </span>
                      <span className="mono" style={{ color: 'var(--text-secondary)' }}>
                        actor: {ev.actor_id}
                      </span>
                    </div>
                    <pre
                      className="mono"
                      style={{
                        margin: '6px 0 0',
                        fontSize: 11.8,
                        whiteSpace: 'pre-wrap',
                        color: 'var(--text-secondary)',
                      }}
                    >
                      {JSON.stringify(ev.payload, null, 2)}
                    </pre>
                  </div>
                ))}
              </div>
            </div>

            <div className="card" style={{ display: 'grid', gap: 12 }}>
              <div>
                <div className="eyebrow">Trace ID: {activeTask?.trace_id ?? '—'}</div>
                <h2 style={{ margin: '2px 0 0', fontSize: 15.5 }}>
                  全链路父子 Span 瀑布流（Orchestrator → 只读并发子 Agent ×3 → MCP → 热池沙箱）
                </h2>
              </div>

              <div style={{ display: 'grid', gap: 10 }}>
                {taskSpans.map((sp) => (
                  <div
                    key={sp.span_id}
                    style={{
                      padding: '10px 12px',
                      borderRadius: 9,
                      border: '1px solid var(--border-hairline)',
                      marginLeft: sp.parent_span_id ? 18 : 0,
                    }}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                      <div>
                        <span className="badge badge-neutral mono" style={{ marginRight: 6 }}>
                          {sp.span_kind}
                        </span>
                        <strong>{sp.name}</strong>
                      </div>
                      <span className="mono" style={{ fontSize: 12 }}>
                        {sp.duration_ms.toFixed(1)} ms
                        {sp.tokens_used > 0 ? ` · ${sp.tokens_used} tok` : ''}
                      </span>
                    </div>
                    <div className="span-bar-wrap">
                      <div
                        className="span-bar-fill"
                        style={{ width: `${Math.max(4, (sp.duration_ms / maxSpanMs) * 100)}%` }}
                      />
                    </div>
                  </div>
                ))}
              </div>
            </div>
          </section>
        )}

        {activeTab === 'approvals' && (
          <section id="panel-approvals" role="tabpanel" aria-labelledby="tab-approvals" className="split-grid">
            <div className="card" style={{ display: 'grid', gap: 14 }}>
              <div className="card-header" style={{ marginBottom: 0 }}>
                <div>
                  <div className="eyebrow">WAITING_APPROVAL 挂起释放与跨人接力</div>
                  <h2 style={{ margin: '2px 0 0', fontSize: 15.5 }}>
                    多文件 Unified Diff 逐项审阅与乐观锁 CAS 审批台
                  </h2>
                </div>
                {activeTask && (
                  <button
                    type="button"
                    className="btn"
                    onClick={async () => {
                      await cloudApi.rollbackTask(activeTask.task_id, viewerId);
                      notify('已回滚该任务工作区改动');
                      await loadOverview();
                    }}
                  >
                    <RotateCcw size={13} />
                    <span>一键回滚本轮改动</span>
                  </button>
                )}
              </div>

              {taskApprovals.map((ap) => (
                <div key={ap.approval_id} style={{ display: 'grid', gap: 12 }}>
                  <div
                    style={{
                      padding: '10px 12px',
                      borderRadius: 9,
                      background: 'var(--bg-subtle)',
                      border: '1px solid var(--border-hairline)',
                    }}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                      <strong>{ap.summary}</strong>
                      <span className="badge badge-warn mono">
                        {ap.status} · v{ap.version}
                      </span>
                    </div>
                    <div style={{ fontSize: 12, color: 'var(--text-secondary)', marginTop: 4 }}>
                      提交人：{ap.proposer_id}{' '}
                      {ap.reviewer_id ? `· 接力审批人：${ap.reviewer_id}` : '· 等待 Maintainer 接力审批'}
                    </div>
                  </div>

                  {ap.file_diffs.map((fd) => (
                    <div key={fd.path}>
                      <div className="mono" style={{ fontSize: 12, marginBottom: 4 }}>
                        <strong>{fd.path}</strong>{' '}
                        <span style={{ color: 'var(--pass)' }}>+{fd.added_lines}</span>{' '}
                        <span style={{ color: 'var(--danger)' }}>-{fd.removed_lines}</span>
                      </div>
                      <DiffBlock diff={fd.unified_diff} />
                    </div>
                  ))}

                  {ap.status === 'PENDING' && (
                    <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
                      <button
                        type="button"
                        className="btn btn-danger"
                        disabled={busy === `decide:${ap.approval_id}`}
                        onClick={() => void handleDecideApproval(ap, 'REJECTED')}
                      >
                        驳回补丁
                      </button>
                      <button
                        type="button"
                        className="btn btn-pass"
                        disabled={busy === `decide:${ap.approval_id}`}
                        onClick={() => void handleDecideApproval(ap, 'APPROVED')}
                      >
                        <CheckCircle2 size={14} />
                        <span>CAS 批准并触发 Docker 热池差分验收</span>
                      </button>
                    </div>
                  )}
                </div>
              ))}
            </div>

            <div className="card" style={{ display: 'grid', gap: 14 }}>
              <div>
                <div className="eyebrow">Incremental Baseline Diff Diagnosis</div>
                <h2 style={{ margin: '2px 0 0', fontSize: 15.5 }}>
                  增量基线差分验收报告（对比 base_commit 与补丁分支）
                </h2>
              </div>

              {activeTask?.baseline_diff?.verdict ? (
                <div style={{ display: 'grid', gap: 12 }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    <span
                      className={`badge ${
                        activeTask.baseline_diff.verdict.startsWith('PASSED')
                          ? 'badge-pass'
                          : 'badge-danger'
                      }`}
                    >
                      验收结论：{activeTask.baseline_diff.verdict}
                    </span>
                    <span className="mono" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                      基线耗时 {activeTask.baseline_diff.baseline_duration_ms?.toFixed(0)} ms · 补丁耗时{' '}
                      {activeTask.baseline_diff.patched_duration_ms?.toFixed(0)} ms
                    </span>
                  </div>

                  <div
                    style={{
                      padding: 12,
                      borderRadius: 9,
                      background: 'var(--pass-soft)',
                      border: '1px solid color-mix(in oklab, var(--pass) 35%, transparent)',
                    }}
                  >
                    <strong>本轮补丁成功修复项 ({activeTask.baseline_diff.fixed_failures?.length ?? 0})：</strong>
                    <ul className="mono" style={{ margin: '6px 0 0', paddingLeft: 18, fontSize: 12 }}>
                      {(activeTask.baseline_diff.fixed_failures ?? []).map((f) => (
                        <li key={f}>{f}</li>
                      ))}
                    </ul>
                  </div>

                  <div
                    style={{
                      padding: 12,
                      borderRadius: 9,
                      background: 'var(--warn-soft)',
                      border: '1px solid color-mix(in oklab, var(--warn) 35%, transparent)',
                    }}
                  >
                    <strong>
                      识别并豁免的仓库历史存量破损 ({activeTask.baseline_diff.pre_existing_failures?.length ?? 0})：
                    </strong>
                    <ul className="mono" style={{ margin: '6px 0 0', paddingLeft: 18, fontSize: 12 }}>
                      {(activeTask.baseline_diff.pre_existing_failures ?? []).map((f) => (
                        <li key={f}>{f}</li>
                      ))}
                    </ul>
                  </div>

                  <div
                    style={{
                      padding: 12,
                      borderRadius: 9,
                      background: 'var(--bg-subtle)',
                      border: '1px solid var(--border-hairline)',
                    }}
                  >
                    <strong>本轮新引入回归破损 ({activeTask.baseline_diff.new_regressions?.length ?? 0})：</strong>
                    <span className="mono" style={{ marginLeft: 8, color: 'var(--pass)' }}>
                      {(activeTask.baseline_diff.new_regressions?.length ?? 0) === 0
                        ? '0 项（零回归破损）'
                        : activeTask.baseline_diff.new_regressions?.join(', ')}
                    </span>
                  </div>
                </div>
              ) : (
                <p style={{ color: 'var(--text-secondary)' }}>
                  当前任务正在等待 Maintainer 审批 Diff，批准后将自动在 Docker 禁网热池运行基线与补丁双跑差分诊断。
                </p>
              )}
            </div>
          </section>
        )}

        {activeTab === 'sandbox' && (
          <section id="panel-sandbox" role="tabpanel" aria-labelledby="tab-sandbox" style={{ display: 'grid', gap: 18 }}>
            <div className="kpi-row">
              <div className="card">
                <div className="eyebrow">热池待命空闲容器</div>
                <div className="kpi-big mono">
                  {pool?.warm_idle_count ?? 0} / {pool?.target_pool_size ?? 3}
                </div>
                <div className="mono" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                  镜像：{pool?.image ?? 'bitagent-sandbox:py-node'}
                </div>
              </div>
              <div className="card">
                <div className="eyebrow">用完即毁累计回收</div>
                <div className="kpi-big mono">{pool?.total_destroyed ?? 0}</div>
                <div className="mono" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                  超时孤儿巡检清理：{pool?.orphans_reaped ?? 0}
                </div>
              </div>
              <div className="card">
                <div className="eyebrow">内核网络与特权边界</div>
                <div className="kpi-big mono">--network {pool?.limits.network ?? 'none'}</div>
                <div className="mono" style={{ fontSize: 12, color: 'var(--pass)' }}>
                  非 root UID {pool?.limits.user ?? '10001:10001'} · 只读 RootFS
                </div>
              </div>
              <div className="card">
                <div className="eyebrow">资源配额硬上限</div>
                <div className="kpi-big mono">
                  {pool?.limits.memory ?? '512m'} · PIDs {pool?.limits.pids_limit ?? 64}
                </div>
                <div className="mono" style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                  .git 与 pyproject/pytest/ruff 强制 0444 只读锁
                </div>
              </div>
            </div>

            <div className="card">
              <div className="card-header">
                <div>
                  <div className="eyebrow">Three-Tier Risk Gate Audit</div>
                  <h2 style={{ margin: '2px 0 0', fontSize: 15.5 }}>
                    动静分离 MCP 网关与三级风险门禁实时安全审计日志
                  </h2>
                </div>
                <ShieldAlert size={18} style={{ color: 'var(--danger)' }} />
              </div>

              <div tabIndex={0} role="region" aria-label="安全审计流水表" className="table-wrapper">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>审计 ID</th>
                      <th>操作者</th>
                      <th>MCP / 工具名</th>
                      <th>风险等级</th>
                      <th>网关裁决</th>
                      <th>目标资源 / 拦截原因</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(overview?.security_audits ?? []).map((a) => (
                      <tr key={a.audit_id}>
                        <td className="mono">{a.audit_id}</td>
                        <td className="mono">{a.actor_id}</td>
                        <td className="mono">{a.tool_name}</td>
                        <td>
                          <span
                            className={`badge ${
                              a.risk_level === 'LEVEL_3_FORBIDDEN' ? 'badge-danger' : 'badge-warn'
                            }`}
                          >
                            {a.risk_level}
                          </span>
                        </td>
                        <td className="mono">{a.decision}</td>
                        <td style={{ fontSize: 12.2 }}>
                          <span className="mono">{a.target_resource}</span> — {a.reason}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          </section>
        )}

        {activeTab === 'memories' && (
          <section id="panel-memories" role="tabpanel" aria-labelledby="tab-memories" className="card">
            <div className="card-header">
              <div>
                <div className="eyebrow">personal → task → project_shared</div>
                <h2 style={{ margin: '2px 0 0', fontSize: 15.5 }}>
                  三层团队记忆治理（Maintainer CAS 审批与按版本一键回滚）
                </h2>
              </div>
              <Layers size={18} style={{ color: 'var(--accent)' }} />
            </div>

            <div style={{ display: 'grid', gap: 10 }}>
              {(overview?.memories ?? []).map((m) => (
                <div
                  key={m.memory_id}
                  style={{
                    padding: '12px 14px',
                    borderRadius: 9,
                    border: '1px solid var(--border-hairline)',
                    background: 'var(--bg-subtle)',
                  }}
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                    <div>
                      <span className="badge badge-accent mono" style={{ marginRight: 6 }}>
                        {m.tier} · {m.module_tag}
                      </span>
                      <strong>{m.title}</strong>
                    </div>
                    <span className={`badge ${m.status === 'PUBLISHED' ? 'badge-pass' : 'badge-warn'}`}>
                      {m.status} (v{m.version})
                    </span>
                  </div>
                  <p style={{ margin: '6px 0', fontSize: 12.8, color: 'var(--text-secondary)' }}>{m.content}</p>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontSize: 12 }}>
                    <span className="mono" style={{ color: 'var(--text-muted)' }}>
                      提交人：{m.author_id} {m.reviewer_id ? `· 审批人：${m.reviewer_id}` : ''}
                    </span>
                    <div style={{ display: 'flex', gap: 8 }}>
                      {m.status === 'PENDING_REVIEW' && (
                        <button
                          type="button"
                          className="btn btn-pass"
                          style={{ padding: '3px 9px', fontSize: 12 }}
                          onClick={async () => {
                            try {
                              await cloudApi.reviewMemory(m.memory_id, {
                                reviewer_id: viewerId,
                                expected_version: m.version,
                                action: 'approve',
                                module_tag: m.module_tag,
                              });
                              notify('已批准并发布至项目共享经验池');
                              await loadOverview();
                            } catch (err) {
                              notify(`记忆审批拦截：${err instanceof Error ? err.message : String(err)}`);
                            }
                          }}
                        >
                          CAS 批准共享
                        </button>
                      )}
                      {m.version > 1 && (
                        <button
                          type="button"
                          className="btn"
                          style={{ padding: '3px 9px', fontSize: 12 }}
                          onClick={async () => {
                            try {
                              await cloudApi.rollbackMemory(m.memory_id, 1, viewerId);
                              notify('已按版本号一键回滚至 v1');
                              await loadOverview();
                            } catch (err) {
                              notify(`回滚拦截：${err instanceof Error ? err.message : String(err)}`);
                            }
                          }}
                        >
                          <RotateCcw size={11} />
                          <span>回滚至 v1</span>
                        </button>
                      )}
                    </div>
                  </div>
                </div>
              ))}
            </div>
          </section>
        )}
      </main>

      <dialog
        ref={newTaskDialogRef}
        className="ba-dialog"
        aria-labelledby="new-task-dlg-title"
        closedby="any"
        onClick={handleDialogBackdrop}
      >
        <form style={{ padding: 20, display: 'grid', gap: 12 }} onSubmit={(e) => void handleCreateTask(e)}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <div>
              <div className="eyebrow">Git Worktree 秒级分支派生</div>
              <h2 id="new-task-dlg-title" style={{ margin: '2px 0 0', fontSize: 16 }}>
                发起同仓并发研发任务（自动挂起等待 Diff 审批）
              </h2>
            </div>
            <button
              type="button"
              className="btn"
              style={{ padding: 6 }}
              aria-label="关闭弹窗"
              onClick={() => newTaskDialogRef.current?.close()}
            >
              <X size={15} />
            </button>
          </div>

          <div style={{ display: 'grid', gap: 5 }}>
            <label htmlFor="task-title-in" style={{ fontSize: 12.5, fontWeight: 600 }}>
              任务标题
            </label>
            <input
              id="task-title-in"
              required
              value={newTitle}
              onChange={(e) => setNewTitle(e.target.value)}
              style={{
                padding: '8px 10px',
                borderRadius: 8,
                border: '1px solid var(--border-hairline)',
                background: 'var(--bg-canvas)',
                color: 'var(--text-primary)',
              }}
            />
          </div>

          <div style={{ display: 'grid', gap: 5 }}>
            <label htmlFor="task-goal-in" style={{ fontSize: 12.5, fontWeight: 600 }}>
              研发任务目标描述
            </label>
            <textarea
              id="task-goal-in"
              rows={4}
              required
              value={newGoal}
              onChange={(e) => setNewGoal(e.target.value)}
              style={{
                padding: '8px 10px',
                borderRadius: 8,
                border: '1px solid var(--border-hairline)',
                background: 'var(--bg-canvas)',
                color: 'var(--text-primary)',
              }}
            />
          </div>

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
            <button type="button" className="btn" onClick={() => newTaskDialogRef.current?.close()}>
              取消
            </button>
            <button type="submit" className="btn btn-primary" disabled={busy === 'create-task'}>
              <Sparkles size={14} />
              <span>{busy === 'create-task' ? '派生分支并并发调查中…' : '立即创建并启动调查'}</span>
            </button>
          </div>
        </form>
      </dialog>

      {toast && (
        <div className="toast" role="status" aria-live="polite">
          <AlertTriangle size={15} style={{ color: 'var(--accent)' }} />
          <span>{toast}</span>
        </div>
      )}
    </div>
  );
}
