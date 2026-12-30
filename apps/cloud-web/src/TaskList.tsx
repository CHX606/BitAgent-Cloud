import { useMemo, useState } from 'react';
import { Plus, Search } from 'lucide-react';
import { ACTIVE_STATUSES, blockers, displayStatus, doerOf, isOverdue, personName, timeAgo } from './format';
import type { AgentTask, MemberItem } from './types';
import { StatusPill } from './ui';

type Filter = 'all' | 'active' | 'review' | 'done';

const FILTERS: Array<{ id: Filter; label: string; match: (t: AgentTask) => boolean }> = [
  { id: 'all', label: '不限', match: () => true },
  { id: 'active', label: '进行中', match: (t) => t.status === 'ASSIGNED' || t.status === 'WAITING_INPUT' || ACTIVE_STATUSES.has(t.status) },
  { id: 'review', label: '待审批', match: (t) => t.status === 'WAITING_APPROVAL' || t.status === 'PLAN_REVIEW' },
  { id: 'done', label: '已结束', match: (t) => ['SUCCEEDED', 'FAILED', 'CANCELLED'].includes(t.status) },
];

export function TaskList({
  projectName,
  tasks,
  selectedId,
  composing,
  canCreate,
  onSelect,
  onNew,
  onOpenProgress,
  members,
  todo,
}: {
  projectName: string;
  tasks: AgentTask[];
  selectedId: string | null;
  composing: boolean;
  canCreate: boolean;
  onSelect: (id: string) => void;
  onNew: () => void;
  /** 别人的任务去哪里看 */
  onOpenProgress?: () => void;
  members: MemberItem[];
  /** 等我处理的任务和原因，排在最前面 */
  todo?: ReadonlyMap<string, string>;
}) {
  const [filter, setFilter] = useState<Filter>('all');
  const [query, setQuery] = useState('');
  // 只列和我有关的：全组的都堆在这里太乱，看别人的去“进度”。等我处理的（比如等我合并）一定在
  const scoped = useMemo(() => tasks.filter((t) => t.mine !== false || todo?.has(t.task_id)), [tasks, todo]);
  const reviewCount = useMemo(() => scoped.filter(FILTERS[2].match).length, [scoped]);

  const shown = useMemo(() => {
    const f = FILTERS.find((x) => x.id === filter)!;
    const q = query.trim().toLowerCase();
    return [...scoped]
      .filter(f.match)
      .filter((t) => !q || t.title.toLowerCase().includes(q) || t.task_id.includes(q) || personName(doerOf(t), members).toLowerCase().includes(q))
      .sort(
        (a, b) =>
          Number(todo?.has(b.task_id) ?? false) - Number(todo?.has(a.task_id) ?? false) ||
          (todo?.has(a.task_id) ? (a.priority ?? 2) - (b.priority ?? 2) : 0) ||
          Date.parse(b.updated_at) - Date.parse(a.updated_at)
      );
  }, [scoped, filter, query, todo, members]);
  const todoShown = shown.filter((t) => todo?.has(t.task_id)).length;

  return (
    <aside className="task-list" aria-label="任务列表">
      <h2 className="sr-only">任务列表</h2>
      <div className="list-head">
        <div className="list-title">
          <span className="project-name" title={projectName}>
            {projectName}
          </span>
          <button
            type="button"
            className="icon-btn"
            data-guide="task-new"
            onClick={onNew}
            disabled={!canCreate}
            title={canCreate ? '新建任务' : '只读成员不能创建任务'}
            aria-label="新建任务"
          >
            <Plus size={17} />
          </button>
        </div>
        <div className="search">
          <Search size={14} aria-hidden="true" />
          <label htmlFor="task-search" className="sr-only">
            搜索任务
          </label>
          <input
            id="task-search"
            type="search"
            placeholder="搜索标题、负责人、任务号"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>
        <div className="filters" role="tablist" aria-label="按状态筛选">
          {FILTERS.map((f) => (
            <button
              key={f.id}
              type="button"
              role="tab"
              aria-selected={filter === f.id}
              className="filter"
              onClick={() => setFilter(f.id)}
            >
              {f.label}
              {f.id === 'review' && reviewCount > 0 && <span className="dot-count">{reviewCount}</span>}
            </button>
          ))}
        </div>
      </div>

      <ul className="task-rows" data-guide="task-scope">
        {composing && (
          <li>
            <div className="task-row selected">
              <span className="task-row-title muted">新任务</span>
            </div>
          </li>
        )}
        {shown.map((t, i) => (
          <li key={t.task_id}>
            {todoShown > 0 && i === 0 && <h2 className="task-group">待我处理 <span className="num">{todoShown}</span></h2>}
            {todoShown > 0 && i === todoShown && <h2 className="task-group">其他</h2>}
            <button
              type="button"
              className={`task-row${t.task_id === selectedId && !composing ? ' selected' : ''}`}
              onClick={() => onSelect(t.task_id)}
            >
              <span className="task-row-title">
                {(t.priority ?? 2) < 2 && <span className={`prio p${t.priority}`}>P{t.priority}</span>}
                {t.kind === 'bug' && <span className="prio bug">缺陷</span>}
                {t.title}
              </span>
              {(isOverdue(t) || (t.status === 'ASSIGNED' && blockers(t).length > 0)) && (
                <span className="task-row-flags">
                  {isOverdue(t) && <span className="danger-text">已过截止日 {t.due_on?.slice(5)}</span>}
                  {t.status === 'ASSIGNED' && blockers(t).length > 0 && <span>等 {blockers(t).length} 个前置任务</span>}
                </span>
              )}
              <span className="task-row-meta">
                {todo?.has(t.task_id) ? (
                  <span className="pill tone-attention">
                    <span className="dot" aria-hidden="true" />
                    {todo.get(t.task_id)}
                  </span>
                ) : (
                  <StatusPill status={displayStatus(t)} />
                )}
                <span className="task-row-who" title={`负责人：${personName(doerOf(t), members)}`}>
                  {personName(doerOf(t), members)}
                </span>
                <span className="task-row-time">{timeAgo(t.updated_at)}</span>
              </span>
            </button>
          </li>
        ))}
        {shown.length === 0 && !composing && (
          <li className="task-rows-empty">
            {scoped.length === 0 && tasks.length > 0 ? (
              <>
                现在没有你的任务。别人在做什么，到
                <button type="button" className="link" onClick={onOpenProgress}>
                  进度
                </button>
                里看。
              </>
            ) : (
              '没有任务'
            )}
          </li>
        )}
      </ul>
    </aside>
  );
}
