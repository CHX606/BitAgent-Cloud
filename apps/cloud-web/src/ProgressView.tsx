import { Fragment, useCallback, useEffect, useRef, useState } from 'react';
import { ChevronRight } from 'lucide-react';
import { BUG_STATUS, SEVERITIES, severityLabel, type Bug } from './bugsApi';
import { PRIORITIES, displayStatus, doerOf, personName, type StatusTone } from './format';
import { getProgress, type Blocker, type ProgressGroup, type ProjectProgress, type Risk } from './progressApi';
import type { AgentTask, MemberItem } from './types';
import { Empty, StatusPill } from './ui';
import './progress.css';

const REFRESH_MS = 30_000;

const RISK: Record<Risk, { label: string; tone: StatusTone }> = {
  overdue: { label: '已逾期', tone: 'danger' },
  soon: { label: '快到期', tone: 'attention' },
  failed: { label: '有任务失败', tone: 'danger' },
  accept: { label: '待验收', tone: 'attention' },
  ok: { label: '正常', tone: 'ok' },
  done: { label: '已完成', tone: 'ok' },
};

/** 等了多久：不到一小时不提 */
export function waited(since: string, now = Date.now()): string {
  const hours = Math.floor((now - Date.parse(since)) / 3_600_000);
  if (!(hours >= 1)) return '';
  return hours < 24 ? `已 ${hours} 小时` : `已 ${Math.floor(hours / 24)} 天`;
}

function names(ids: string[], members: MemberItem[]): string {
  const all = ids.map((u) => personName(u, members));
  return all.length > 3 ? `${all.slice(0, 2).join('、')} 等 ${all.length} 人` : all.join('、');
}

/** 一句话说清卡在谁手里、因为什么 */
export function blockerText(b: Blocker, members: MemberItem[]): string {
  const who = names(b.waiting_on, members);
  switch (b.kind) {
    case 'question':
      return `Agent 有问题，等 ${who} 回答`;
    case 'failed':
      return `执行失败，等 ${who} 处理`;
    case 'verify_failed':
      return `验收失败，等 ${who} 处理`;
    case 'reverted':
      return `改动被撤回，等 ${who} 重新处理`;
    case 'conflict':
      return `合并有冲突，等 ${who} 处理`;
    case 'breaks_main':
      return `和最新主干合起来会弄坏测试，等 ${who} 同步主干`;
    case 'no_reviewer':
      return '按现在的审批规则没人能批，要改规则或加人';
    case 'approval':
      return `等 ${who} 审批`;
    case 'plan':
      return who ? `等 ${who} 看方案` : '没人能看方案，要加一位维护者';
    case 'merge':
      return who ? `验收通过，等 ${who} 合并` : '验收通过，没人能合并，要加一位维护者';
    case 'not_started':
      return `${who} 还没开始`;
    case 'waiting_dep':
      return `等前置「${b.detail}」合并`;
  }
}

export function ProgressView({
  projectId,
  members,
  tasks = [],
  onOpenTask,
  onOpenRequirements,
  onNudge,
}: {
  projectId: string;
  members: MemberItem[];
  /** 项目的任务：点成员名字能看到他手上的活 */
  tasks?: AgentTask[];
  onOpenTask: (taskId: string) => void;
  /** 传需求编号直接打开它；不传打开需求列表 */
  onOpenRequirements: (id?: string) => void;
  onNudge?: (taskId: string) => Promise<void>;
}) {
  const [data, setData] = useState<ProjectProgress | null>(null);
  const [error, setError] = useState('');
  const [showDone, setShowDone] = useState(false);
  const [person, setPerson] = useState<string | null>(null);
  const latest = useRef(0);

  const load = useCallback(async () => {
    const mine = ++latest.current;
    try {
      const next = await getProgress(projectId);
      if (mine !== latest.current) return;
      setData(next);
      setError('');
    } catch (e) {
      if (mine === latest.current) setError(e instanceof Error ? e.message : String(e));
    }
  }, [projectId]);

  useEffect(() => {
    setData(null);
    void load();
    const refresh = () => {
      if (!document.hidden) void load();
    };
    const id = window.setInterval(refresh, REFRESH_MS);
    document.addEventListener('visibilitychange', refresh); // 切回来时马上看到最新的
    return () => {
      latest.current += 1;
      window.clearInterval(id);
      document.removeEventListener('visibilitychange', refresh);
    };
  }, [load]);

  const failed = error && (
    <p className="prog-error" role="alert">
      {data ? '刷新失败，下面是上次的数据' : '进度没加载出来'}：{error}{' '}
      <button type="button" className="link" onClick={() => void load()}>
        重试
      </button>
    </p>
  );
  const head = (
    <header className="page-head">
      <h1>进度</h1>
    </header>
  );
  if (!data) {
    return (
      <div className="page prog">
        {head}
        {failed || <p className="muted">正在加载…</p>}
      </div>
    );
  }

  const { summary: s, others } = data;
  const active = data.requirements.filter((g) => g.risk !== 'done');
  const done = data.requirements.filter((g) => g.risk === 'done');
  if (!data.requirements.length && !others && !data.bugs.length) {
    return (
      <div className="page prog">
        {head}
        {failed}
        <Empty title="还没有可以跟进的任务">
          <p>先写一个需求，拆成任务派出去，这里就能看到做到哪、卡在谁手里。</p>
          <button type="button" className="btn primary" onClick={() => onOpenRequirements()}>
            去写需求
          </button>
        </Empty>
      </div>
    );
  }

  const row = (g: ProgressGroup) => (
    <GroupRow key={g.requirement_id || 'others'} group={g} members={members} onOpenTask={onOpenTask} onOpenRequirement={onOpenRequirements} onNudge={onNudge} />
  );
  const bugNote = SEVERITIES.filter((x) => s.bugs_by_severity[x.value]).map((x) => `${x.label} ${s.bugs_by_severity[x.value]}`).join(' · ');

  return (
    <div className="page prog">
      {head}
      {failed}
      <dl className="prog-stats">
        <Stat label="未完成任务" value={s.open_tasks} />
        <Stat label="本周已合并" value={s.merged_this_week} />
        <Stat label="逾期" value={s.overdue} alert />
        <Stat label="等前置任务" value={s.blocked} />
        <Stat label="待审批" value={s.pending_review} />
        <Stat label="未关闭缺陷" value={s.open_bugs} note={bugNote} />
      </dl>

      <section className="section" aria-labelledby="prog-reqs">
        <h2 id="prog-reqs">
          需求 <span className="count">{active.length}</span>
        </h2>
        {!data.requirements.length && (
          <p className="prog-hint">
            还没有派发的需求。
            <button type="button" className="link" onClick={() => onOpenRequirements()}>
              去写需求
            </button>
            ，拆成任务后按需求看进度。
          </p>
        )}
        {data.requirements.length > 0 && !active.length && <p className="prog-hint">派发的需求都做完了。</p>}
        <ul className="prog-list">
          {active.map(row)}
          {others && row(others)}
        </ul>
        {done.length > 0 && (
          <button type="button" className="link" aria-expanded={showDone} onClick={() => setShowDone((v) => !v)}>
            {showDone ? '收起已完成的需求' : `已完成的需求 ${done.length} 个`}
          </button>
        )}
        {showDone && done.length > 0 && <ul className="prog-list">{done.map(row)}</ul>}
      </section>

      <section className="section" data-guide="prog-people" aria-labelledby="prog-people">
        <h2 id="prog-people">成员</h2>
        <div className="table-wrap">
          <table className="data prog-people">
            <thead>
              <tr>
                <th scope="col">成员</th>
                <th scope="col" className="num">未完成</th>
                <th scope="col" className="num">待审批</th>
                <th scope="col" className="num">逾期</th>
              </tr>
            </thead>
            <tbody>
              {data.members.map((m) => {
                const his = tasks.filter((t) => doerOf(t) === m.user_id && t.status !== 'CANCELLED' && !(t.merge_result?.merged && !t.merge_result.reverted));
                const open = person === m.user_id;
                return (
                  <Fragment key={m.user_id}>
                    <tr>
                      <td>
                        {his.length ? (
                          <button type="button" className="prog-person" aria-expanded={open} onClick={() => setPerson(open ? null : m.user_id)}>
                            <ChevronRight size={14} className={`chev${open ? ' open' : ''}`} aria-hidden="true" />
                            {personName(m.user_id, members)}
                          </button>
                        ) : (
                          <span className="prog-person">{personName(m.user_id, members)}</span>
                        )}
                        {!m.active && <span className="warn-text">（已不在项目，任务要改派）</span>}
                      </td>
                      <td className="num">{m.open_tasks}</td>
                      <td className="num">{m.to_review}</td>
                      <td className={`num${m.overdue ? ' danger-text' : ''}`}>{m.overdue}</td>
                    </tr>
                    {open && (
                      <tr className="prog-person-tasks">
                        <td colSpan={4}>
                          <ul aria-label={`${personName(m.user_id, members)} 手上的任务`}>
                            {his.map((t) => (
                              <li key={t.task_id}>
                                <button type="button" className="prog-jump" onClick={() => onOpenTask(t.task_id)}>
                                  <span className="prog-jump-main">{t.title}</span>
                                  <StatusPill status={displayStatus(t)} />
                                </button>
                              </li>
                            ))}
                          </ul>
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      </section>

      <section className="section" aria-labelledby="prog-bugs">
        <h2 id="prog-bugs">
          未关闭缺陷 <span className="count">{data.bugs.length}</span>
        </h2>
        {!data.bugs.length && <p className="prog-hint">没有未关闭的缺陷。合并后发现问题，可以在那个任务里提。</p>}
        <ul className="prog-list">
          {data.bugs.map((b) => (
            <BugRow key={b.bug_id} bug={b} members={members} onOpenTask={onOpenTask} />
          ))}
        </ul>
      </section>
    </div>
  );
}

function Stat({ label, value, note, alert }: { label: string; value: number; note?: string; alert?: boolean }) {
  return (
    <div className="prog-stat">
      <dt>{label}</dt>
      <dd>
        <span className={alert && value ? 'prog-num danger-text' : 'prog-num'}>{value}</span>
        {note && <span className="prog-stat-note">{note}</span>}
      </dd>
    </div>
  );
}

function GroupRow({
  group: g,
  members,
  onOpenTask,
  onOpenRequirement,
  onNudge,
}: {
  group: ProgressGroup;
  members: MemberItem[];
  onOpenTask: (id: string) => void;
  onOpenRequirement: (id?: string) => void;
  onNudge?: (taskId: string) => Promise<void>;
}) {
  const risk = RISK[g.risk];
  const isReq = Boolean(g.requirement_id);
  const more = g.blocker_total - g.blockers.length;
  return (
    <li className="prog-row">
      <div className="prog-title">
        {isReq ? (
          <button type="button" className="link prog-req" onClick={() => onOpenRequirement(g.requirement_id)}>
            {g.title}
          </button>
        ) : (
          <strong>{g.title}</strong>
        )}
        <span className={`pill tone-${risk.tone}`}>
          <span className="dot" aria-hidden="true" />
          {risk.label}
        </span>
        {isReq && (
          <span className="prog-meta">
            {PRIORITIES[g.priority]?.label}
            {g.due_on && ` · 截止 ${g.due_on}`}
          </span>
        )}
      </div>
      <div className="prog-bar-row">
        <div
          className="prog-bar"
          role="progressbar"
          aria-label={`${g.title} 的完成度`}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={g.percent}
        >
          <span style={{ width: `${g.percent}%` }} />
        </div>
        <span className="prog-meta num">{g.total ? `${g.merged}/${g.total} 已合并 · ${g.percent}%` : '任务都关闭了'}</span>
      </div>
      {g.risk === 'accept' && (
        <button type="button" className="prog-jump" onClick={() => onOpenRequirement(g.requirement_id)}>
          <span className="prog-jump-main">
            任务都合并了，等 {names(g.accept_waiting_on ?? [], members) || '维护者'} 验收
            {g.ready_at && waited(g.ready_at) && `，${waited(g.ready_at)}`}
          </span>
        </button>
      )}
      {g.blockers.length > 0 && (
        <ul className="prog-blockers" aria-label={`${g.title} 的卡点`}>
          {g.blockers.map((b) => {
            const long = waited(b.since);
            return (
              <li key={b.task_id}>
                <button type="button" className="prog-jump" onClick={() => onOpenTask(b.task_id)}>
                  <span className="prog-jump-main">
                    {blockerText(b, members)}
                    {long && `，${long}`}
                  </span>
                  <span className="prog-jump-sub">{b.title}</span>
                </button>
                {onNudge && b.waiting_on.length > 0 && b.kind !== 'waiting_dep' && (
                  <button type="button" className="link prog-nudge" aria-label={`催一下：${b.title}`} onClick={() => void onNudge(b.task_id)}>
                    催一下
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {more > 0 && <p className="prog-hint">还有 {more} 个任务在等</p>}
    </li>
  );
}

function BugRow({ bug: b, members, onOpenTask }: { bug: Bug; members: MemberItem[]; onOpenTask: (id: string) => void }) {
  const status = BUG_STATUS[b.status];
  const next =
    b.status === 'TO_VERIFY'
      ? `等 ${personName(b.reporter_id, members)} 验证`
      : b.can_refix
        ? '没有人在修，要重新派修'
        : b.fix_task
          ? `${personName(b.fix_task.assignee_id, members)} 在修`
          : '正在派修';
  return (
    <li className="prog-row">
      <button type="button" className="prog-jump" onClick={() => onOpenTask(b.fix_task && !b.can_refix ? b.fix_task.task_id : b.task_id)}>
        <span className="prog-title">
          <strong>{b.title}</strong>
          <span className={`tag prog-sev-${b.severity}`}>{severityLabel(b.severity)}</span>
          <span className={`pill tone-${status.tone}`}>
            <span className="dot" aria-hidden="true" />
            {status.label}
          </span>
        </span>
        <span className="prog-jump-sub">
          {next} · 出自「{b.task_title}」
        </span>
      </button>
    </li>
  );
}
