import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ArrowLeft, GitBranch, Monitor, Moon, Sun } from 'lucide-react';
import { SWITCHED_EVENT, UNAUTHORIZED_EVENT, clearLegacyToken, cloudApi, setShownUser, streamTask } from './api';
import type { AuthMethods, Me } from './api';
import { ChangesPanel, type PanelTab } from './ChangesPanel';
import { ACTIVE_STATUSES, ROLE_LABEL, blockers, can, doerOf, needsSync, personName, timeAgo } from './format';
import { SystemView } from './SystemView';
import { TaskList } from './TaskList';
import { NewTaskForm, TaskThread } from './TaskThread';
import { TeamView } from './TeamView';
import { RequirementsView } from './RequirementsView';
import { ProgressView } from './ProgressView';
import { ErrorBoundary } from './ErrorBoundary';
import { formatRoute, parseRoute, shareUrl, type View } from './route';
import type { Schedule } from './Schedule';
import { AccessView } from './AccessView';
import { NotificationBell } from './NotificationBell';
import type {
  ApprovalRule,
  AgentTask,
  MemberItem,
  NotificationItem,
  PatchApproval,
  PlatformOverview,
  ProjectAuditItem,
  TaskEvent,
  TeamMemory,
  TraceSpan,
} from './types';
import { Empty, useMediaQuery } from './ui';
import { AccountMenu } from './AccountMenu';
import { SettingsView } from './SettingsView';
import { AdminView } from './AdminView';
import { NewProjectView, ProjectSwitcher } from './ProjectSwitcher';
import { Login } from './Login';
import { InvitePage, forgetInvite, takeInviteToken } from './InvitePage';
import { hasDraft, writeDraft } from './useDraft';
import { Guide, HelpMenu } from './Guide';
import { pageTour, tourSteps, type GuideStep, type TourId } from './guideSteps';

// 这些页面不依赖当前项目，没有项目时也能打开
const PAGE_VIEWS: string[] = ['settings', 'admin', 'new-project'];

const CLOSED_TASK = new Set(['SUCCEEDED', 'CANCELLED']);
type Theme = 'system' | 'light' | 'dark';

function readPref(key: string, fallback: string): string {
  try {
    return localStorage.getItem(key) ?? fallback;
  } catch {
    return fallback;
  }
}
function writePref(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // 无痕模式等情况下忽略
  }
}

function applyTheme(t: Theme) {
  const root = document.documentElement;
  if (t === 'system') root.removeAttribute('data-theme');
  else root.setAttribute('data-theme', t);
}

const errText = (e: unknown) => (e instanceof Error ? e.message : String(e));

interface Detail {
  taskId: string;
  task: AgentTask;
  events: TaskEvent[];
  approvals: PatchApproval[];
  spans: TraceSpan[];
}

function Workspace({
  account,
  projectId,
  ssoName,
  onSwitchProject,
  onReloadAccount,
  onLogout,
  onGuide,
  linkDenied = false,
  notice = null,
}: {
  account: Me;
  projectId: string | null;
  ssoName?: string;
  onSwitchProject: (projectId: string, open?: { task?: string; req?: string }) => void;
  onReloadAccount: () => Promise<Me | null>;
  /** 退出失败时返回原因 */
  onLogout: () => Promise<string | null>;
  /** 记下教程看过哪几段；off 表示不再自动弹 */
  onGuide: (done: string[], off?: boolean) => void;
  /** 一打开就要告诉用户的事 */
  notice?: string | null;
  /** 打开的链接指向一个自己没加入的项目 */
  linkDenied?: boolean;
}) {
  const [linkNoteClosed, setLinkNoteClosed] = useState(false);
  const viewerId = account.user.user_id;
  const isAdmin = Boolean(account.user.is_admin);
  const PROJECT_ID = projectId ?? '';
  // 地址栏里带着打开的是哪一页、哪个任务或需求：刷新不丢，链接能直接发给同事
  const [initial] = useState(() => parseRoute(window.location.search));
  const [view, setView] = useState<View>(!isAdmin && (initial.view === 'admin' || initial.view === 'new-project') ? 'tasks' : initial.view);
  const [reqId, setReqId] = useState<string | null>(initial.req ?? null);
  // 从“新任务”里点“提需求”过来：直接打开表单
  const [reqCreating, setReqCreating] = useState(false);
  const [theme, setTheme] = useState<Theme>(() => readPref('ba-theme', 'system') as Theme);
  const [overview, setOverview] = useState<PlatformOverview | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [notMember, setNotMember] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(initial.task ?? null);
  const [notifs, setNotifs] = useState<{ items: NotificationItem[]; unread: number }>({ items: [], unread: 0 });
  const [audit, setAudit] = useState<ProjectAuditItem[] | null>(null);
  const [composing, setComposing] = useState(false);
  const [detail, setDetail] = useState<Detail | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [toast, setToast] = useState<{ text: string; tone: 'ok' | 'danger' } | null>(null);
  const [streamKick, setStreamKick] = useState(0);
  // 中等宽度下对话与改动二选一显示
  const [narrowView, setNarrowView] = useState<'thread' | 'changes'>(() =>
    initial.panel === 'changes' ? 'changes' : 'thread'
  );
  const [panelTab, setPanelTab] = useState<PanelTab>('changes');
  // 手机上列表和详情各占一屏：从链接进来直接看详情，否则先看列表
  const [mobileDetail, setMobileDetail] = useState(Boolean(initial.task));
  const isPhone = useMediaQuery('(max-width: 760px)');

  useEffect(() => {
    const next = formatRoute({
      p: PROJECT_ID || undefined,
      view,
      // 手机上停在列表时地址栏不带任务：点开才记一条历史，按后退回到列表
      task: (isPhone && !mobileDetail ? null : selectedId) ?? undefined,
      req: reqId ?? undefined,
      panel: narrowView === 'changes' ? 'changes' : undefined,
    });
    if (next === window.location.search) return;
    const now = parseRoute(window.location.search);
    // 换了页面、任务或需求才留一条历史；自动选中第一个任务、切换面板这些不留，免得后退要点很多次
    const moved = now.view !== view || ((Boolean(now.task) || (isPhone && mobileDetail)) && view === 'tasks' && now.task !== selectedId) || (view === 'requirements' && (now.req ?? null) !== reqId);
    window.history[now.p && moved ? 'pushState' : 'replaceState'](null, '', window.location.pathname + next);
  }, [PROJECT_ID, view, selectedId, reqId, narrowView, isPhone, mobileDetail]);

  useEffect(() => {
    const onPop = () => {
      const r = parseRoute(window.location.search);
      setView(r.view);
      setReqId(r.req ?? null);
      setComposing(false);
      setNarrowView(r.panel === 'changes' ? 'changes' : 'thread');
      if (r.task) setSelectedId(r.task);
      setMobileDetail(Boolean(r.task));
    };
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, []);

  const streamRef = useRef<{ taskId: string; ctrl: AbortController } | null>(null);
  const refreshTimer = useRef<number | null>(null);

  useEffect(() => applyTheme(theme), [theme]);

  const notify = useCallback((text: string, tone: 'ok' | 'danger' = 'ok') => {
    setToast({ text, tone });
    window.setTimeout(() => setToast((c) => (c?.text === text ? null : c)), 4500);
  }, []);

  useEffect(() => {
    if (notice) notify(notice);
  }, [notice, notify]);

  const overviewSeq = useRef(0);
  const [freshAt, setFreshAt] = useState(0);
  const loadOverview = useCallback(async () => {
    if (!PROJECT_ID) {
      setNotMember(true);
      return;
    }
    const mine = ++overviewSeq.current; // 只认最后一次：先发出、后回来的旧结果不能盖掉新的
    try {
      const ov = await cloudApi.getOverview(PROJECT_ID, viewerId);
      if (mine !== overviewSeq.current) return;
      setOverview(ov);
      setFreshAt(Date.now());
      setLoadError(null);
      setNotMember(false);
    } catch (e) {
      if (mine !== overviewSeq.current) return;
      // 已登录但还不是项目成员（比如刚用公司账号开通）：给出该找谁，而不是报错
      if ((e as { status?: number }).status === 403) setNotMember(true);
      else setLoadError(errText(e));
    }
  }, [viewerId, PROJECT_ID]);

  // 当前看的是哪个任务：慢回来的别的任务的数据不能顶掉它
  const selectedRef = useRef(selectedId);
  selectedRef.current = selectedId;
  const [missing, setMissing] = useState(false);
  const loadDetail = useCallback(
    async (taskId: string) => {
      try {
        const d = await cloudApi.getTaskDetail(taskId, viewerId);
        if (selectedRef.current !== taskId) return;
        setMissing(false);
        setDetail({ taskId, task: d.task, events: d.events, approvals: d.approvals, spans: d.spans });
      } catch (e) {
        if (selectedRef.current !== taskId) return;
        if ([403, 404].includes((e as { status?: number }).status ?? 0)) setMissing(true);
        else notify(`读取任务失败：${errText(e)}`, 'danger');
      }
    },
    [viewerId, notify]
  );

  const loadNotifications = useCallback(async () => {
    try {
      // 铃铛显示所有项目的提醒，点开别的项目的提醒会切过去
      const r = await cloudApi.getNotifications();
      setNotifs({ items: r.items ?? [], unread: r.unread ?? 0 });
    } catch {
      // 提醒拉取失败不打扰用户，下一轮再试
    }
  }, []);

  useEffect(() => {
    void loadOverview();
    void loadNotifications();
    const id = window.setInterval(() => {
      if (document.hidden) return; // 后台标签页不刷，切回来会马上补
      void loadOverview();
      void loadNotifications();
    }, 10_000);
    return () => window.clearInterval(id);
  }, [loadOverview, loadNotifications]);

  // 新人停在“还没有加入项目”：别人把他加进来后自动进去，不用刷新
  useEffect(() => {
    if (!notMember) return;
    const id = window.setInterval(() => void onReloadAccount(), 10_000);
    return () => window.clearInterval(id);
  }, [notMember, onReloadAccount]);

  useEffect(() => {
    setMissing(false);
    if (selectedId) void loadDetail(selectedId);
  }, [selectedId, loadDetail]);

  // 标签页切到后台就断开实时推送：同一浏览器对一个地址的连接数有限，开很多标签页时后面的会打不开
  const [shown, setShown] = useState(!document.hidden);
  useEffect(() => {
    const on = () => {
      setShown(!document.hidden);
      if (!document.hidden) {
        void loadOverview();
        void loadNotifications();
        if (selectedRef.current) void loadDetail(selectedRef.current);
      }
    };
    document.addEventListener('visibilitychange', on);
    return () => document.removeEventListener('visibilitychange', on);
  }, [loadOverview, loadNotifications, loadDetail]);

  const scheduleRefresh = useCallback(
    (taskId: string) => {
      if (refreshTimer.current) window.clearTimeout(refreshTimer.current);
      refreshTimer.current = window.setTimeout(() => {
        void loadOverview();
        void loadDetail(taskId);
      }, 300);
    },
    [loadOverview, loadDetail]
  );

  // 概览里只带最近的任务；更早的（从提醒或链接打开）用详情接口返回的
  const task =
    overview?.tasks.find((t) => t.task_id === selectedId) ??
    (detail && detail.taskId === selectedId ? detail.task : null);
  const taskStatus = task?.status;

  // 任务在跑时订阅事件流；服务端在 Agent 停下后发 end 并关闭连接
  useEffect(() => {
    if (typeof ReadableStream === 'undefined') return;
    const wantLive = Boolean(selectedId) && shown && view === 'tasks' && ((taskStatus && ACTIVE_STATUSES.has(taskStatus)) || streamKick > 0);
    if (wantLive && streamRef.current?.taskId === selectedId) return;
    // 换了任务、离开任务页或切到后台：先断开旧的，它的事件不能再影响现在看的任务
    streamRef.current?.ctrl.abort();
    streamRef.current = null;
    if (!wantLive || !selectedId) return;

    const lastSeq = detail?.taskId === selectedId && detail.events.length ? detail.events[detail.events.length - 1].seq : 0;
    const ctrl = new AbortController();
    streamRef.current = { taskId: selectedId, ctrl };
    const tid = selectedId;
    const done = () => {
      if (streamRef.current?.ctrl === ctrl) streamRef.current = null;
    };

    streamTask(
      tid,
      lastSeq,
      {
        onEvent: (ev) => {
          setDetail((d) => {
            if (!d || d.taskId !== tid) return d;
            const last = d.events.length ? d.events[d.events.length - 1].seq : 0;
            return ev.seq > last ? { ...d, events: [...d.events, ev] } : d;
          });
          if (ev.event_type.startsWith('STATE_') || ev.event_type.startsWith('PATCH_') || ev.event_type === 'AGENT_LOOP_FINISHED') {
            scheduleRefresh(tid);
          }
        },
        onEnd: () => {
          done();
          setStreamKick(0);
          scheduleRefresh(tid);
        },
      },
      ctrl.signal
    ).catch(() => {
      done();
      // 自己断开的不管；网络中断过几秒重连，并补上中间漏掉的内容
      if (ctrl.signal.aborted) return;
      window.setTimeout(() => {
        if (selectedRef.current !== tid) return;
        void loadDetail(tid);
        setStreamKick((k) => k + 1);
      }, 4000);
    });
  }, [selectedId, taskStatus, streamKick, detail, scheduleRefresh, shown, view, loadDetail]);

  // 别人批完、留言、合并后，概览里的版本会变：没有实时推送时据此重取详情，不停在旧的“待审批”
  const stamp = task ? `${task.task_id}:${task.status}:${task.version}:${ACTIVE_STATUSES.has(task.status) ? '' : task.updated_at}` : '';
  const seenStamp = useRef('');
  useEffect(() => {
    if (stamp && seenStamp.current && seenStamp.current !== stamp && seenStamp.current.split(':')[0] === stamp.split(':')[0]) {
      void loadDetail(stamp.split(':')[0]);
    }
    seenStamp.current = stamp;
  }, [stamp, loadDetail]);

  useEffect(
    () => () => {
      streamRef.current?.ctrl.abort();
    },
    []
  );

  const members = overview?.members ?? [];
  const me = members.find((m) => m.user_id === viewerId);
  const myRole = me?.role;
  const canWrite = can(myRole, 'developer');
  const canReview = can(myRole, 'maintainer');

  // 等我处理的任务和原因：列表里置顶，数量显示在“任务”和浏览器标题上
  const todoTasks = useMemo(() => {
    const out = new Map<string, string>();
    const review = new Set(
      overview?.approvals.filter((a) => a.status === 'PENDING' && (a.review?.viewer ? a.review.viewer.can_review : canReview)).map((a) => a.task_id)
    );
    for (const t of overview?.tasks ?? []) {
      const mineToDo = doerOf(t) === viewerId;
      if (t.status === 'ASSIGNED' && mineToDo && !blockers(t).length) out.set(t.task_id, '派给你的，等你开始');
      else if (t.status === 'WAITING_APPROVAL' && review.has(t.task_id)) out.set(t.task_id, '等你审批');
      else if (t.status === 'PLAN_REVIEW' && canReview && !mineToDo && t.started_by !== viewerId) out.set(t.task_id, '方案等你看');
      else if (t.status === 'WAITING_INPUT' && (mineToDo || t.creator_id === viewerId)) out.set(t.task_id, 'Agent 在等你回答');
      else if (t.status === 'FAILED' && mineToDo) out.set(t.task_id, '失败了，等你处理');
      else if (needsSync(t) && mineToDo) out.set(t.task_id, '要同步主干');
      else if (t.status === 'SUCCEEDED' && !t.merge_result?.merged && !needsSync(t) && canReview) out.set(t.task_id, '验收通过，可以合并');
    }
    for (const id of overview?.to_verify ?? []) out.set(id, '修好了，等你验证');
    return out;
  }, [overview, viewerId, canReview]);
  const todo = todoTasks.size;
  const toAccept = overview?.to_accept?.length ?? 0;
  // 没指定看哪个时，先打开等我处理的；没有待办就打开与我相关的最近一个
  useEffect(() => {
    if (selectedId || !overview?.tasks.length) return;
    const first = [...todoTasks.keys()].find((id) => overview.tasks.some((t) => t.task_id === id));
    // 用函数形式：用户手快、这时已经点了别的任务，就不能再抢回去
    const mine = first ?? overview.tasks.find((t) => t.mine !== false)?.task_id;
    if (mine) setSelectedId((cur) => cur ?? mine);
  }, [selectedId, overview, todoTasks]);
  const pendingMemories = useMemo(
    () => (canReview ? overview?.memories.filter((m) => m.status === 'PENDING_REVIEW').length ?? 0 : 0),
    [overview, canReview]
  );

  // 开着很多标签页时，从标题就能看出是哪个任务、有没有等我处理的事
  const pageName = view === 'tasks' ? (isPhone && !mobileDetail ? '任务' : task?.title) : { requirements: '需求', progress: '进度', team: '团队规范', access: '成员与权限', system: '运行环境', settings: '账号设置', admin: '账号管理', 'new-project': '新建项目' }[view];
  useEffect(() => {
    document.title = `${todo + toAccept > 0 ? `(${todo + toAccept}) ` : ''}${pageName ? `${pageName} · ` : ''}BitAgent`;
    return () => {
      document.title = 'BitAgent';
    };
  }, [todo, toAccept, pageName]);

  const selectTask = (id: string) => {
    setComposing(false);
    setMobileDetail(true);
    setNarrowView('thread');
    if (id !== selectedId) {
      setDetail(null);
      setSelectedId(id);
    } else void loadDetail(id); // 再点一次就是想看最新的
  };

  // ===== 操作 =====

  const createTask = async (title: string, goal: string, assigneeId = '', schedule?: Schedule): Promise<boolean> => {
    setBusy('create');
    try {
      const res = await cloudApi.createTask({
        project_id: PROJECT_ID,
        creator_id: viewerId,
        title,
        goal,
        auto_run_phase1: true,
        use_live_llm: true,
        run_in_background: true,
        assignee_id: assigneeId,
        ...(schedule ?? {}),
      });
      setComposing(false);
      setDetail(null);
      setSelectedId(res.task.task_id);
      setNarrowView('thread');
      if (res.task.status === 'ASSIGNED')
        notify(assigneeId ? `已派给 ${personName(assigneeId, members)}，对方会收到提醒` : '已建好，前置任务合并后就可以开始');
      else setStreamKick((k) => k + 1);
      await loadOverview();
      return true;
    } catch (e) {
      notify(`创建失败：${errText(e)}`, 'danger');
      return false;
    } finally {
      setBusy(null);
    }
  };

  const taskAction = async (fn: () => Promise<unknown>, ok: string, failed: string) => {
    if (!task) return;
    try {
      await fn();
      notify(ok);
    } catch (e) {
      notify(`${failed}：${errText(e)}`, 'danger');
    } finally {
      await loadOverview();
      await loadDetail(task.task_id);
    }
  };

  const sendingRef = useRef(false); // 慢网连点两次也只发一次
  const sendMessage = async (text: string): Promise<boolean> => {
    if (!task) return false;
    // 已结束的任务不能再改，接着说的话开成一个新的跟进任务
    if (sendingRef.current) return false;
    sendingRef.current = true;
    try {
      return await deliver(task, text);
    } finally {
      sendingRef.current = false;
    }
  };

  const deliver = async (task: AgentTask, text: string): Promise<boolean> => {
    // 验收过但和主干合不到一起的，不算结束：话是说给原任务的 Agent 听的（同步主干）
    if ((task.status === 'SUCCEEDED' && !needsSync(task)) || task.status === 'CANCELLED') {
      setSending(true);
      try {
        const merged = Boolean(task.merge_result?.merged);
        const background =
          `

背景：这是任务「${task.title}」的后续。` +
          (task.merge_result?.reverted
            ? `上一个任务合并后又被撤回了（原因：${task.merge_result.reverted.reason}），主干上没有它的改动。`
            : merged
              ? '上一个任务的改动已经合并到主干。'
            : task.status === 'SUCCEEDED'
              ? `上一个任务的改动还在分支 ${task.branch_name}，没有合并到主干。`
              : '上一个任务被关闭了，没有任何改动进入主干。');
        const res = await cloudApi.createTask({
          project_id: PROJECT_ID,
          creator_id: viewerId,
          title: `跟进：${task.title}`.slice(0, 160),
          goal: (text + background).slice(0, 4000),
          auto_run_phase1: true,
          use_live_llm: true,
          run_in_background: true,
        });
        setDetail(null);
        setSelectedId(res.task.task_id);
        setNarrowView('thread');
        setStreamKick((k) => k + 1);
        notify('已新建跟进任务');
        await loadOverview();
        return true;
      } catch (e) {
        notify(`创建失败：${errText(e)}`, 'danger');
        return false;
      } finally {
        setSending(false);
      }
    }
    setSending(true);
    try {
      const res = await cloudApi.postMessage(task.task_id, viewerId, text);
      if (res.mode === 'sync') {
        setStreamKick((k) => k + 1);
        notify('Agent 正在同步主干');
      }
      if (res.mode === 'revise') {
        setStreamKick((k) => k + 1);
        notify(task.status === 'PLAN_REVIEW' ? '意见已交给 Agent，它在改方案' : '这版补丁已退回，Agent 开始返工');
      }
      setDetail((d) =>
        d && d.taskId === task.task_id && !d.events.some((e) => e.seq === res.event.seq)
          ? { ...d, events: [...d.events, res.event] }
          : d
      );
      scheduleRefresh(task.task_id);
      return true;
    } catch (e) {
      notify(`发送失败：${errText(e)}`, 'danger');
      return false;
    } finally {
      setSending(false);
    }
  };

  const decide = async (a: PatchApproval, decision: 'APPROVED' | 'REJECTED', comment: string) => {
    if (!task) return;
    setBusy('decide');
    try {
      const res = await cloudApi.decideApproval(a.approval_id, {
        reviewer_id: viewerId,
        expected_version: a.version,
        decision,
        comment,
      });
      if (decision === 'REJECTED') notify('任务已关闭');
      else if (res.waiting_for_more_approvals) notify('已批准，等待其他审批人');
      else if (res.verifying) notify('已批准，正在隔离环境里自动跑测试，完成后会提醒你');
      else if (res.task.status === 'SUCCEEDED') notify('验收通过，可以合并');
      else notify(`验收未通过：${res.task.error_message || res.task.status}`, 'danger');
    } catch (e) {
      notify(`操作失败：${errText(e)}`, 'danger');
    } finally {
      setBusy(null);
      await loadOverview();
      await loadDetail(task.task_id);
      void loadNotifications();
    }
  };

  const [mergeProblem, setMergeProblem] = useState<{ taskId: string; text: string } | null>(null);
  const merge = async (force = false) => {
    if (!task) return;
    setBusy('merge');
    setMergeProblem(null);
    try {
      const res = await cloudApi.mergeTask(task.task_id, viewerId, force);
      const mr = res.merge_report as { merged?: boolean; message?: string; needs_force?: boolean };
      if (mr.needs_force) setMergeProblem({ taskId: task.task_id, text: mr.message ?? '' });
      notify(mr.merged ? '已合并到主干' : `没有合并：${mr.message ?? ''}`, mr.merged ? 'ok' : 'danger');
    } catch (e) {
      notify(`合并失败：${errText(e)}`, 'danger');
    } finally {
      setBusy(null);
      await loadOverview();
      await loadDetail(task.task_id);
    }
  };

  const nudge = async (taskId: string) => {
    try {
      const r = await cloudApi.nudge(taskId);
      notify(`已提醒 ${r.nudged.map((u) => personName(u, members)).join('、')}`);
    } catch (e) {
      notify(errText(e), 'danger');
    }
  };

  const rollback = async () => {
    if (!task) return;
    setBusy('rollback');
    try {
      await cloudApi.rollbackTask(task.task_id, viewerId);
      notify('已撤销这次改动');
    } catch (e) {
      notify(`回滚失败：${errText(e)}`, 'danger');
    } finally {
      setBusy(null);
      await loadDetail(task.task_id);
    }
  };

  const reviewMemory = async (m: TeamMemory, action: 'approve' | 'reject', edit?: { title: string; content: string }) => {
    setBusy('memory');
    try {
      await cloudApi.reviewMemory(m.memory_id, { reviewer_id: viewerId, expected_version: m.version, action, ...edit });
      notify(action === 'approve' ? '已发布，之后的任务都会遵守' : m.status === 'PUBLISHED' ? '已停用，之后的任务不再遵守' : '已标记为不采纳');
    } catch (e) {
      notify(`操作失败：${errText(e)}`, 'danger');
    } finally {
      setBusy(null);
      await loadOverview();
    }
  };

  const rejectMemories = async (items: TeamMemory[]) => {
    setBusy('memory');
    let failed = 0;
    for (const m of items) {
      try {
        await cloudApi.reviewMemory(m.memory_id, { reviewer_id: viewerId, expected_version: m.version, action: 'reject' });
      } catch {
        failed += 1; // 多半是别人刚审过这一条
      }
    }
    notify(failed ? `${items.length - failed} 条已标记不采纳，${failed} 条没成功，请刷新再看` : `${items.length} 条已标记不采纳`);
    setBusy(null);
    await loadOverview();
  };

  const loadAudit = useCallback(async () => {
    try {
      setAudit((await cloudApi.getAudit(PROJECT_ID)).items ?? []);
    } catch {
      setAudit(null);
    }
  }, []);

  const canAudit = canReview;
  useEffect(() => {
    if (view === 'access' && canAudit) void loadAudit();
  }, [view, canAudit, loadAudit]);

  const afterAccessChange = async () => {
    await loadOverview();
    if (canAudit) await loadAudit();
  };

  const addMember = async (p: {
    username: string;
    display_name: string;
    role: MemberItem['role'];
    initial_password?: string;
  }) => {
    setBusy('member');
    try {
      await cloudApi.addMember(PROJECT_ID, p);
      notify('已添加成员');
      await afterAccessChange();
      return true;
    } catch (e) {
      notify(`添加失败：${errText(e)}`, 'danger');
      return false;
    } finally {
      setBusy(null);
    }
  };

  const changeRole = async (m: MemberItem, role: MemberItem['role']) => {
    setBusy('member');
    try {
      await cloudApi.changeRole(PROJECT_ID, m.user_id, role);
      notify(`${personName(m.user_id, members)} 改为${ROLE_LABEL[role]}`);
      await afterAccessChange();
    } catch (e) {
      notify(`修改失败：${errText(e)}`, 'danger');
    } finally {
      setBusy(null);
    }
  };

  const removeMember = async (m: MemberItem, handoverTo?: string): Promise<string | null> => {
    setBusy('member');
    try {
      await cloudApi.removeMember(PROJECT_ID, m.user_id, handoverTo);
      notify(`已移出 ${personName(m.user_id, members)}`);
      await afterAccessChange();
      return null;
    } catch (e) {
      if ((e as { info?: { code?: string } }).info?.code === 'open_tasks') return errText(e);
      notify(`移出失败：${errText(e)}`, 'danger');
      return null;
    } finally {
      setBusy(null);
    }
  };

  const openNotification = async (n: NotificationItem) => {
    if (!n.read_at) {
      try {
        await cloudApi.markNotificationsRead([n.notification_id]);
      } catch {
        // 标记失败不影响跳转
      }
      void loadNotifications();
    }
    if (n.kind === 'platform') {
      setView('admin');
      return;
    }
    const joined = (ps: Me['projects']) => ps.some((p) => p.project_id === n.project_id);
    // 刚被加进新项目时本地列表还是旧的，先取一次
    if (n.project_id && n.project_id !== PROJECT_ID && (joined(account.projects) || joined((await onReloadAccount())?.projects ?? []))) {
      onSwitchProject(n.project_id, n.ref_id && !n.task_id ? { req: n.ref_id } : { task: n.task_id || undefined });
      return;
    }
    if (n.task_id && (!n.project_id || n.project_id === PROJECT_ID)) {
      setView('tasks');
      selectTask(n.task_id);
      // 待审批、审批进度直接打开改动面板
      if (n.kind === 'review_requested' || n.kind === 'vote') {
        setPanelTab('changes');
        setNarrowView('changes');
      }
    } else if (n.kind === 'membership') {
      setView('access');
    } else if (n.ref_id && !n.task_id) {
      setReqId(n.ref_id || null);
      setView('requirements');
    }
  };

  const readAllNotifications = async () => {
    try {
      await cloudApi.markNotificationsRead();
    } finally {
      void loadNotifications();
    }
  };

  const createRule = async (pattern: string, approverIds: string[], required: number) => {
    setBusy('rule');
    try {
      await cloudApi.createRule(PROJECT_ID, { pattern, approver_ids: approverIds, required_approvals: required });
      notify('规则已保存，对之后提交的补丁生效');
      await afterAccessChange();
      return true;
    } catch (e) {
      notify(`保存失败：${errText(e)}`, 'danger');
      return false;
    } finally {
      setBusy(null);
    }
  };

  const deleteRule = async (rule: ApprovalRule) => {
    setBusy('rule');
    try {
      await cloudApi.deleteRule(PROJECT_ID, rule.rule_id);
      notify('规则已删除');
      await afterAccessChange();
    } catch (e) {
      notify(`删除失败：${errText(e)}`, 'danger');
    } finally {
      setBusy(null);
    }
  };

  const createMemory = async (title: string, content: string, moduleTag: string) => {
    setBusy('memory-create');
    try {
      await cloudApi.createMemory({
        project_id: PROJECT_ID,
        author_id: viewerId,
        tier: 'project_shared',
        module_tag: moduleTag,
        title,
        content,
      });
      notify('已提交，等维护者审核');
      await loadOverview();
      return true;
    } catch (e) {
      notify(`提交失败：${errText(e)}`, 'danger');
      return false;
    } finally {
      setBusy(null);
    }
  };

  const cycleTheme = () => {
    const next: Theme = theme === 'system' ? 'light' : theme === 'light' ? 'dark' : 'system';
    setTheme(next);
    writePref('ba-theme', next);
  };
  const themeLabel = { system: '跟随系统', light: '浅色', dark: '深色' }[theme];

  // ===== 新手教程 =====
  const [tour, setTour] = useState<{ id: TourId; steps: GuideStep[] } | null>(null);
  const guide = account.user.guide;
  const taskShown = Boolean(task) && (!isPhone || mobileDetail);
  const toReview = taskShown && todoTasks.get(task!.task_id) === '等你审批';
  const pageTourId = pageTour(view, { composing, hasTask: taskShown, toReview });
  // 刚看完一段，人还停在原地时不接着弹下一段；换了页面或任务再说
  const place = `${pageTourId}:${selectedId}`;
  const [quietAt, setQuietAt] = useState('');
  const firstProject = isAdmin && account.projects.length === 0;

  const useExample = async () => {
    try {
      const { project, first_task } = await cloudApi.createExampleProject();
      // 第一个任务先填在“新任务”里，点“开始”就行
      writeDraft(`${viewerId}:${project.project_id}:new-task-title`, first_task.title);
      writeDraft(`${viewerId}:${project.project_id}:new-task-goal`, first_task.goal);
      await onReloadAccount();
      onSwitchProject(project.project_id);
    } catch (e) {
      notify(`创建失败：${errText(e)}`, 'danger');
    }
  };

  const openTour = (id: TourId) =>
    setTour({
      id,
      steps: tourSteps(id, {
        name: account.user.display_name || account.user.username,
        isAdmin,
        isOwner: myRole === 'owner',
        canWrite,
        canReview,
        hasTasks: Boolean(task),
        manyMembers: members.length > 1,
        example: /^example(-\d+)?$/.test(PROJECT_ID) && hasDraft(`${viewerId}:${PROJECT_ID}:new-task-goal`),
        greeted: Boolean(guide?.done.includes('first-project')) && !guide?.done.includes('start'),
        go: (v) => {
          setView(v);
          if (v === 'requirements') setReqId(null);
        },
        showThread: () => {
          setComposing(false);
          setMobileDetail(true);
          setNarrowView('thread');
        },
        showChanges: () => {
          setComposing(false);
          setMobileDetail(true);
          setNarrowView('changes');
          setPanelTab('changes');
        },
        showList: () => {
          setComposing(false);
          setMobileDetail(false);
        },
        compose: () => {
          setView('tasks');
          setComposing(true);
          setMobileDetail(true);
        },
        newProject: () => setView('new-project'),
      }),
    });

  const openTourRef = useRef(openTour);
  openTourRef.current = openTour;

  // 第一次来时自动开始；之后每一页第一次打开时，只讲这一页
  const seen = guide?.done;
  let autoTour: TourId | null = null;
  if (guide && !guide.off && !tour) {
    if (firstProject && !PAGE_VIEWS.includes(view)) autoTour = 'first-project';
    else if (view === 'new-project') autoTour = 'new-project';
    else if (overview && !overview.project?.archived_at && !PAGE_VIEWS.includes(view)) {
      autoTour = !seen?.includes('start') ? 'start' : place === quietAt ? null : pageTourId;
    }
    if (autoTour && seen?.includes(autoTour)) autoTour = null;
  }
  useEffect(() => {
    if (!autoTour) return;
    // 等页面排好版；用最新的 openTour，否则拿到的是任务还没选中时的旧状态，会当成空项目来讲
    const id = window.setTimeout(() => openTourRef.current(autoTour), 450);
    return () => window.clearTimeout(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoTour]);

  const closeTour = (skipped: boolean) => {
    if (!tour) return;
    const opening = tour.id === 'start' || tour.id === 'first-project';
    // 开头那段已经讲过对话和改动，就不再单独讲一遍
    onGuide([tour.id, ...(tour.id === 'start' && task ? ['task'] : [])], skipped && opening ? true : undefined);
    if (skipped && opening) notify('已跳过。想看的时候，点右上角的问号');
    setQuietAt(place);
    setTour(null);
  };

  const detailReady = detail && task && detail.taskId === task.task_id;

  return (
    <div className="app">
      <button
        type="button"
        className="skip"
        onClick={() => {
          const target = [...document.querySelectorAll<HTMLElement>('.thread-pane, .changes, main')].find(
            (el) => !el.matches('.workspace') && el.getClientRects().length > 0
          );
          target?.setAttribute('tabindex', '-1');
          target?.focus();
        }}
      >
        跳到主要内容
      </button>
      <header className="topbar">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">
            <GitBranch size={14} strokeWidth={2.4} />
          </span>
          <span className="brand-name">BitAgent</span>
        </div>
        <ProjectSwitcher
          projects={account.projects}
          current={projectId}
          canCreate={isAdmin}
          onOpen={() => void onReloadAccount()}
          onSwitch={(id) => onSwitchProject(id)}
          onCreate={() => setView('new-project')}
        />
        <nav className="nav" aria-label="主导航">
          {projectId && (
            <>
              <button
                type="button"
                data-guide="nav-requirements"
                aria-current={view === 'requirements' ? 'page' : undefined}
                onClick={() => {
                  // 已经在看某个需求时，再点一次回到列表
                  if (view === 'requirements') setReqId(null);
                  setReqCreating(false);
                  setView('requirements');
                }}
              >
                需求
                {toAccept > 0 && (
                  <span className="badge" title={`${toAccept} 个需求等我验收`}>
                    {toAccept}
                  </span>
                )}
              </button>
              <button type="button" data-guide="nav-tasks" aria-current={view === 'tasks' ? 'page' : undefined} onClick={() => setView('tasks')}>
                任务
                {todo > 0 && (
                  <span
                    className="badge"
                    title={`${todo} 个任务等我处理`}
                  >
                    {todo}
                  </span>
                )}
              </button>
              <button type="button" data-guide="nav-progress" aria-current={view === 'progress' ? 'page' : undefined} onClick={() => setView('progress')}>
                进度
              </button>
              <button type="button" data-guide="nav-team" aria-current={view === 'team' ? 'page' : undefined} onClick={() => setView('team')}>
                团队规范
                {pendingMemories > 0 && <span className="badge">{pendingMemories}</span>}
              </button>
              <button type="button" data-guide="nav-access" aria-current={view === 'access' ? 'page' : undefined} onClick={() => setView('access')}>
                成员与权限
              </button>
              <button type="button" data-guide="nav-system" aria-current={view === 'system' ? 'page' : undefined} onClick={() => setView('system')}>
                运行环境
              </button>
            </>
          )}
        </nav>

        <div className="topbar-right">
          <HelpMenu
            onStart={() => openTour(firstProject ? 'first-project' : 'start')}
            onPage={pageTourId ? () => openTour(pageTourId) : undefined}
          />
          <NotificationBell
            items={notifs.items}
            unread={notifs.unread}
            onOpenItem={(n) => void openNotification(n)}
            onReadAll={() => void readAllNotifications()}
          />
          <button type="button" className="icon-btn" onClick={cycleTheme} title={`配色：${themeLabel}`} aria-label={`配色：${themeLabel}`}>
            {theme === 'system' ? <Monitor size={15} /> : theme === 'light' ? <Sun size={15} /> : <Moon size={15} />}
          </button>
          <AccountMenu
            name={
              account.user.display_name && account.user.display_name !== viewerId
                ? account.user.display_name
                : personName(viewerId, members)
            }
            role={ROLE_LABEL[myRole ?? ''] ?? (isAdmin ? '平台管理员' : '非项目成员')}
            detail={overview?.project?.name}
            onSettings={() => setView('settings')}
            onAdmin={isAdmin ? () => setView('admin') : undefined}
            onLogout={async () => {
              const problem = await onLogout();
              if (problem) notify(problem, 'danger');
            }}
          />
        </div>
      </header>

      <ErrorBoundary resetKey={`${view}:${selectedId}:${reqId}`}>
      {notMember && !overview && !PAGE_VIEWS.includes(view) && (
        <div className="fatal">
          <Empty title={isAdmin && account.projects.length === 0 ? '先建一个项目' : '还没有加入项目'}>
            {isAdmin && account.projects.length === 0 ? (
              <>一个项目就是一份代码，AI 在里面改代码，你和同事在里面派活、审核。可以导入你已有的代码，也可以先用示例项目体验一遍。</>
            ) : (
              <>
                请项目所有者在“成员与权限”里添加你，账号是 <span className="mono">{viewerId}</span>。加入后会出现在左上角的项目列表里。
              </>
            )}
            {isAdmin && (
              <div className="fatal-actions">
                <button type="button" className="btn primary" data-guide="first-project" onClick={() => setView('new-project')}>
                  新建项目
                </button>
                {account.projects.length === 0 && (
                  <button type="button" className="btn" onClick={() => void useExample()}>
                    先用示例项目试试
                  </button>
                )}
              </div>
            )}
          </Empty>
        </div>
      )}

      {view === 'admin' && isAdmin && (
        <main className="page-wrap">
          <AdminView viewerId={viewerId} notify={notify} onProjectsChanged={() => void onReloadAccount()} />
        </main>
      )}

      {overview?.project?.archived_at && view !== 'admin' && !PAGE_VIEWS.includes(view) && (
        <div className="archived-bar" role="status">
          这个项目已归档，只能查看：不能新建任务、审批、合并或修改成员。
        </div>
      )}

      {linkDenied && !linkNoteClosed && (
        <div className="archived-bar" role="status">
          链接里的项目你还没有加入，现在显示的是另一个项目。请找对方项目的所有者把你加进去。{' '}
          <button type="button" className="link" onClick={() => setLinkNoteClosed(true)}>
            知道了
          </button>
        </div>
      )}
      {overview && (loadError || notMember) && (
        <div className="archived-bar stale-bar" role="alert">
          {notMember
            ? '你已经不在这个项目里了，下面是之前的内容，不会再更新。'
            : `连不上服务，正在重试。下面是 ${timeAgo(new Date(freshAt).toISOString())}的内容，可能不是最新的。`}
        </div>
      )}
      {overview?.project?.merge_freeze && !overview.project.archived_at && !PAGE_VIEWS.includes(view) && (
        <div className="archived-bar" role="status">
          封版中，暂时不能合并：{overview.project.merge_freeze}
        </div>
      )}

      {view === 'new-project' && isAdmin && (
        <main className="page-wrap">
          <NewProjectView
            onCancel={() => setView('tasks')}
            onExample={useExample}
            onCreate={async (pid, name, source, token) => {
              try {
                await cloudApi.createProject(pid, name, source, token);
                await onReloadAccount();
                notify(`已创建项目 ${name}`);
                onSwitchProject(pid);
                return true;
              } catch (e) {
                notify(`创建失败：${errText(e)}`, 'danger');
                return false;
              }
            }}
          />
        </main>
      )}

      {loadError && !notMember && !overview && !PAGE_VIEWS.includes(view) && (
        <div className="fatal">
          <Empty title="连不上服务">
            {loadError}。确认后端已在 18200 端口启动后刷新页面。
          </Empty>
        </div>
      )}

      {overview && view === 'tasks' && (
        <main className="workspace" data-narrow-view={narrowView} data-mobile={mobileDetail || composing ? 'detail' : 'list'}>
          <TaskList
            projectName={overview.project?.name ?? ''}
            tasks={overview.tasks}
            selectedId={selectedId}
            composing={composing}
            canCreate={canWrite}
            onSelect={selectTask}
            onNew={() => {
              setComposing(true);
              setMobileDetail(true);
            }}
            onOpenProgress={() => setView('progress')}
            members={members}
            todo={todoTasks}
          />
          {!composing && task && (
            <div className="view-switch" role="group" aria-label="切换视图">
              <button type="button" className="mobile-back" onClick={() => setMobileDetail(false)}>
                <ArrowLeft size={14} aria-hidden="true" />
                列表
              </button>
              <button type="button" aria-pressed={narrowView === 'thread'} onClick={() => setNarrowView('thread')}>
                对话
              </button>
              <button
                type="button"
                data-guide="changes"
                aria-pressed={narrowView === 'changes' && panelTab === 'changes'}
                onClick={() => {
                  setNarrowView('changes');
                  setPanelTab('changes');
                }}
              >
                改动
                {task.status === 'WAITING_APPROVAL' && <span className="attention" aria-label="待审批" />}
                {task.status === 'SUCCEEDED' && !task.merge_result?.merged && <span className="attention" aria-label="待合并" />}
              </button>
              <button
                type="button"
                aria-pressed={narrowView === 'changes' && panelTab === 'usage'}
                onClick={() => {
                  setNarrowView('changes');
                  setPanelTab('usage');
                }}
              >
                用量
              </button>
            </div>
          )}
          {composing ? (
            <NewTaskForm
              busy={busy === 'create'}
              onCancel={() => {
                setComposing(false);
                setMobileDetail(false);
              }}
              onCreate={createTask}
              members={members}
              viewerId={viewerId}
              canAssign={canReview}
              projectTasks={overview.tasks}
              draftScope={PROJECT_ID}
              onBigger={() => {
                setReqId(null);
                setReqCreating(true);
                setComposing(false);
                setView('requirements');
              }}
              onInvite={myRole === 'owner' ? () => setView('access') : undefined}
            />
          ) : missing && !task ? (
            <section className="thread-pane missing-pane">
              <Empty title="打不开这个任务">
                它不存在，或者在你没加入的项目里。
                <div className="fatal-actions">
                  <button
                    type="button"
                    className="btn"
                    onClick={() => {
                      setMissing(false);
                      setSelectedId(null);
                      setMobileDetail(false);
                    }}
                  >
                    看任务列表
                  </button>
                </div>
              </Empty>
            </section>
          ) : task ? (
            <TaskThread
              task={task}
              events={detailReady ? detail.events : []}
              members={members}
              canWrite={
                canWrite &&
                (CLOSED_TASK.has(task.status) || task.creator_id === viewerId || doerOf(task) === viewerId || canReview)
              }
              blockedHint={canWrite ? '只有任务的发起人、负责人和维护者可以给这个任务下指令' : undefined}
              sending={sending}
              onSend={sendMessage}
              viewerId={viewerId}
              canAssign={canReview}
              projectTasks={overview.tasks}
              onOpenTask={selectTask}
              onNudge={() => nudge(task.task_id)}
              shareLink={shareUrl({ p: PROJECT_ID, view: 'tasks', task: task.task_id })}
              onOpenRequirement={(id) => {
                setReqId(id);
                setView('requirements');
              }}
              onChanged={async () => {
                await loadOverview();
                await loadDetail(task.task_id);
                setStreamKick((k) => k + 1);
              }}
              onStart={async () => {
                await taskAction(() => cloudApi.startTask(task.task_id), '已开始，Agent 正在动手', '开始失败');
                setStreamKick((k) => k + 1);
              }}
              onAssign={(u) =>
                taskAction(() => cloudApi.assignTask(task.task_id, u), `已改派给 ${personName(u, members)}`, '改派失败')
              }
              onWithdraw={(reason) => taskAction(() => cloudApi.cancelTask(task.task_id, reason), task.status === 'ASSIGNED' ? '任务已撤回' : '任务已关闭', '没有成功')}
              onReverify={async () => {
                try {
                  await cloudApi.reverify(task.task_id);
                  notify('正在隔离环境里重跑自动测试，完成后会提醒你');
                } catch (e) {
                  notify(`重跑验收失败：${errText(e)}`, 'danger');
                } finally {
                  await loadOverview();
                  await loadDetail(task.task_id);
                }
              }}
            />
          ) : (
            <section className="thread-pane">
              <Empty title={overview.tasks.length ? '现在没有你的任务' : '还没有任务'}>
                {overview.tasks.length
                  ? '派给你的、等你审批的会出现在这里。别人在做什么，到“进度”里看。'
                  : canWrite
                    ? '写清楚要做什么，Agent 去改代码，你来验收。'
                    : '有人建了任务，到“进度”里能看到。'}
                {canWrite && (
                  <div className="fatal-actions">
                    <button
                      type="button"
                      className="btn primary"
                      onClick={() => {
                        setComposing(true);
                        setMobileDetail(true);
                      }}
                    >
                      {overview.tasks.length ? '新建任务' : '新建第一个任务'}
                    </button>
                  </div>
                )}
              </Empty>
            </section>
          )}
          {!composing && task && (
            <ChangesPanel
              key={task.task_id}
              task={task}
              approvals={detailReady ? detail.approvals : []}
              spans={detailReady ? detail.spans : []}
              members={members}
              canReview={canReview}
              busy={busy ?? (sending ? 'send' : null)}
              viewKey={`${viewerId}:${task.task_id}`}
              onDecide={decide}
              onMerge={(force) => void merge(force)}
              mergeProblem={mergeProblem?.taskId === task.task_id ? mergeProblem.text : null}
              freeze={overview?.project?.merge_freeze ?? ''}
              isOwner={myRole === 'owner'}
              onRollback={rollback}
              tab={panelTab}
              onTab={setPanelTab}
              selfAuthored={doerOf(task) === viewerId || task.started_by === viewerId}
              viewerId={viewerId}
              repoPath={overview?.project?.repo_path ?? ''}
              sourceRepo={overview?.project?.source_repo ?? ''}
              onRequestChanges={sendMessage}
              notify={notify}
              onChanged={async () => {
                await loadOverview();
                await loadDetail(task.task_id);
              }}
              onPush={async () => {
                try {
                  const res = await cloudApi.pushToSource(task.task_id);
                  notify(`已推到原仓库的新分支 ${res.branch}`);
                  return res.branch;
                } catch (e) {
                  notify(`推送失败：${errText(e)}`, 'danger');
                  return null;
                }
              }}
            />
          )}
        </main>
      )}

      {overview && view === 'requirements' && (
        <main className="page-wrap">
          <RequirementsView
            projectId={PROJECT_ID}
            members={members}
            viewerId={viewerId}
            canReview={canReview}
            tasks={overview.tasks}
            notify={notify}
            onChanged={loadOverview}
            openId={reqId}
            startCreating={reqCreating}
            onOpen={setReqId}
            onOpenTask={(id) => {
              setView('tasks');
              selectTask(id);
            }}
          />
        </main>
      )}

      {overview && view === 'progress' && (
        <main className="page-wrap">
          <ProgressView
            projectId={PROJECT_ID}
            members={members}
            tasks={overview.tasks}
            onOpenTask={(id) => {
              setView('tasks');
              selectTask(id);
            }}
            onNudge={nudge}
            onOpenRequirements={(id) => {
              setReqId(id ?? null);
              setView('requirements');
            }}
          />
        </main>
      )}

      {overview && view === 'team' && (
        <main className="page-wrap">
          <TeamView
            memories={overview.memories}
            members={members}
            viewerId={viewerId}
            canReview={canReview}
            canDraft={canWrite}
            busy={busy}
            onReview={reviewMemory}
            onRejectAll={rejectMemories}
            onCreate={createMemory}
            onOpenTask={(id) => {
              setView('tasks');
              selectTask(id);
            }}
          />
        </main>
      )}

      {overview && view === 'access' && (
        <main className="page-wrap">
          <AccessView
            members={members}
            viewerId={viewerId}
            ssoName={ssoName}
            myRole={myRole}
            project={overview.project}
            notify={notify}
            onProjectChanged={() => {
              void loadOverview();
              void onReloadAccount();
            }}
            rules={overview.approval_rules ?? []}
            audit={canAudit ? audit : null}
            busy={busy}
            onAdd={addMember}
            onChangeRole={(m, r) => void changeRole(m, r)}
            onRemove={removeMember}
            onCreateRule={createRule}
            onDeleteRule={deleteRule}
          />
        </main>
      )}

      {view === 'settings' && (
        <main className="page-wrap">
          <SettingsView notify={notify} passwordLogin={account.user.auth_source !== 'sso'} />
        </main>
      )}

      {overview && view === 'system' && (
        <main className="page-wrap">
          <SystemView overview={overview} members={members} />
        </main>
      )}

      </ErrorBoundary>

      {tour && <Guide key={tour.id} steps={tour.steps} onDone={() => closeTour(false)} onSkip={() => closeTour(true)} />}

      {/* 外层一直在：读屏软件只会念“已有区域里新出现的内容” */}
      <div role="status" className="toast-area">
        {toast && <div className={`toast tone-${toast.tone}`}>{toast.text}</div>}
      </div>
    </div>
  );
}

/** 统一登录失败时，后端跳回 /#sso_error=原因。只读不改，可以重复调用。 */
function readSsoError(): string | null {
  const m = /^#sso_error=(.*)$/.exec(window.location.hash);
  if (!m) return null;
  try {
    return decodeURIComponent(m[1]) || '公司登录失败';
  } catch {
    return m[1] || '公司登录失败';
  }
}

/** 登录闸门：没有有效登录时只显示登录页；登录后身份只来自后端返回的账号。 */
const PROJECT_KEY = 'ba-project';

function savedProject(): string | null {
  try {
    return localStorage.getItem(PROJECT_KEY);
  } catch {
    return null;
  }
}

/** 选当前项目：上次用的（还在列表里的话），否则第一个。 */
function pickProject(projects: Me['projects'], wanted: string | null): string | null {
  for (const id of [wanted, savedProject()]) {
    if (id && projects.some((p) => p.project_id === id)) return id;
  }
  return projects[0]?.project_id ?? null;
}

export default function App() {
  const [account, setAccount] = useState<Me | null>(null);
  const [wanted, setWanted] = useState<string | null>(() => parseRoute(window.location.search).p ?? null);
  const [ssoError] = useState(() => readSsoError());
  const [invite, setInvite] = useState(() => takeInviteToken());
  const [checking, setChecking] = useState(true);
  const [unreachable, setUnreachable] = useState(false);
  const [methods, setMethods] = useState<AuthMethods>({ password: true, sso: null });
  const [loginError, setLoginError] = useState<string | null>(ssoError);

  useEffect(() => {
    cloudApi
      .authMethods()
      .then(setMethods)
      .catch(() => undefined);
    // 后端刚启动时第一次会问不到：连上后再问一次，否则全新安装会停在登录页，谁也进不去
  }, [unreachable]);

  useEffect(() => {
    clearLegacyToken();
    if (ssoError) window.history.replaceState(null, '', window.location.pathname + window.location.search);
    // 登录在 Cookie 里：直接问后端“我是谁”，统一登录回来也一样
    let timer = 0;
    let gone = false;
    const ask = async () => {
      try {
        const m = await cloudApi.me();
        if (gone) return;
        setAccount({ user: m.user, projects: m.projects ?? [] });
      } catch (e) {
        if (gone) return;
        const status = (e as { status?: number }).status;
        if (status === undefined || status >= 500) {
          // 后端正在重启或网络断了：不是没登录，不能让人以为被登出了；连上后自动进去
          setUnreachable(true);
          timer = window.setTimeout(() => void ask(), 2_000);
          return;
        }
      }
      setUnreachable(false);
      setChecking(false);
    };
    void ask();
    return () => {
      gone = true;
      window.clearTimeout(timer);
    };
  }, [ssoError]);

  useEffect(() => {
    const onExpired = () => setAccount(null);
    window.addEventListener(UNAUTHORIZED_EVENT, onExpired);
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, onExpired);
  }, []);

  // 同一浏览器的标签页共用登录：哪一页登录、退出或换了账号，其他页跟着变
  const [notice, setNotice] = useState<string | null>(null);
  const userId = account?.user.user_id ?? '';
  const shownRef = useRef('');
  shownRef.current = userId;
  setShownUser(userId);
  const channel = useRef<BroadcastChannel | null>(null);
  const follow = useCallback(async () => {
    try {
      const m = await cloudApi.me();
      if (shownRef.current && m.user.user_id !== shownRef.current) {
        setNotice(`这个浏览器已经换成 ${m.user.display_name || m.user.username} 登录，页面跟着换了`);
      }
      setAccount({ user: m.user, projects: m.projects ?? [] });
    } catch (e) {
      // 只有确实没登录了才退回登录页；断网时保持原样
      if ((e as { status?: number }).status === 401) setAccount(null);
    }
  }, []);
  useEffect(() => {
    const onSwitched = () => void follow();
    window.addEventListener(SWITCHED_EVENT, onSwitched);
    const ch = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel('ba-account');
    channel.current = ch;
    if (ch) ch.onmessage = (e: MessageEvent<string>) => e.data !== shownRef.current && void follow();
    return () => {
      window.removeEventListener(SWITCHED_EVENT, onSwitched);
      ch?.close();
      channel.current = null;
    };
  }, [follow]);
  const enter = (m: Me) => {
    setNotice(null);
    setAccount({ user: m.user, projects: m.projects ?? [] });
    channel.current?.postMessage(m.user.user_id);
  };

  // 浏览器后退到另一个项目的页面
  useEffect(() => {
    const onPop = () => setWanted((cur) => parseRoute(window.location.search).p ?? cur);
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, []);

  const reloadAccount = useCallback(async () => {
    try {
      const m = await cloudApi.me();
      const next = { user: m.user, projects: m.projects ?? [] };
      setAccount(next);
      return next;
    } catch {
      return null;
    }
  }, []);

  const login = async (username: string, password: string): Promise<string | null> => {
    try {
      const res = await cloudApi.login(username, password);
      setLoginError(null);
      enter(res);
      return null;
    } catch (e) {
      return errText(e);
    }
  };

  if (checking) {
    return unreachable ? (
      <main className="login-page">
        <p role="status">连不上服务器，可能正在重启。连上后会自动打开，不用刷新。</p>
      </main>
    ) : null;
  }
  if (invite) {
    const done = () => {
      forgetInvite();
      setInvite(null);
    };
    return (
      <InvitePage
        token={invite}
        account={account}
        methods={methods}
        onLogin={login}
        onLogout={async () => {
          await cloudApi.logout();
          setAccount(null);
          channel.current?.postMessage('');
        }}
        onJoined={async (projectId, me) => {
          if (me) enter(me);
          else await reloadAccount();
          setWanted(projectId);
          done();
        }}
        onClose={done}
      />
    );
  }
  if (!account) {
    return (
      <Login
        methods={methods}
        initialError={loginError}
        onSetup={async (username, displayName, password) => {
          try {
            const res = await cloudApi.setupFirstAdmin(username, displayName, password);
            setLoginError(null);
            enter(res);
            return null;
          } catch (e) {
            return errText(e);
          }
        }}
        onLogin={login}
      />
    );
  }
  const projectId = pickProject(account.projects, wanted);
  return (
    <Workspace
      key={`${account.user.user_id}:${projectId ?? ''}`}
      account={account}
      projectId={projectId}
      ssoName={methods.sso?.name}
      onReloadAccount={reloadAccount}
      linkDenied={Boolean(wanted) && !account.projects.some((p) => p.project_id === wanted)}
      onSwitchProject={(id, open) => {
        try {
          localStorage.setItem(PROJECT_KEY, id);
        } catch {
          // 记不住也没关系
        }
        // 换项目会重建整个工作区，要打开什么由地址栏带过去
        window.history.pushState(
          null,
          '',
          window.location.pathname + formatRoute({ p: id, view: open?.req ? 'requirements' : 'tasks', task: open?.task, req: open?.req })
        );
        setWanted(id);
        setNotice(null);
      }}
      notice={notice}
      onGuide={(done, off) => {
        setAccount((cur) => {
          if (!cur?.user.guide) return cur;
          const old = cur.user.guide;
          return { ...cur, user: { ...cur.user, guide: { done: [...new Set([...old.done, ...done])], off: off ?? old.off } } };
        });
        // 没存上也不打扰：最多下次再出现一次
        void cloudApi.saveGuide(done, off).catch(() => undefined);
      }}
      onLogout={async () => {
        try {
          await cloudApi.logout();
        } catch (e) {
          // 登录信息在服务器那边还有效：不能显示成已退出，否则在公用电脑上刷新一下又进来了
          if ((e as { status?: number }).status !== 401) return `没有退出成功，你还在登录状态：${errText(e)}`;
        }
        setNotice(null);
        setAccount(null);
        channel.current?.postMessage('');
        return null;
      }}
    />
  );
}
