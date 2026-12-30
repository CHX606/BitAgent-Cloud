import { useEffect, useState } from 'react';
import { cloudApi } from './api';
import { PRIORITIES, blockers, isFinished, isOverdue } from './format';
import { Picker } from './Picker';
import type { AgentTask } from './types';

export interface Schedule {
  priority: number;
  due_on: string;
  plan_first: boolean;
  depends_on: string[];
}

/** 选前置任务：只列还没做完的，做完的不会挡住任何人 */
export function DepPicker({
  tasks,
  value,
  onChange,
}: {
  tasks: AgentTask[];
  value: string[];
  onChange: (ids: string[]) => void;
}) {
  const options = tasks.filter((t) => !isFinished(t) || value.includes(t.task_id));
  if (!options.length) return <p className="muted">项目里没有还在进行的任务，不用设前置。</p>;
  return (
    <ul className="dep-list" aria-label="前置任务">
      {options.map((t) => (
        <li key={t.task_id}>
          <label className="check">
            <input
              type="checkbox"
              checked={value.includes(t.task_id)}
              onChange={(e) => onChange(e.target.checked ? [...value, t.task_id] : value.filter((x) => x !== t.task_id))}
            />
            {t.title}
          </label>
        </li>
      ))}
    </ul>
  );
}

/** 新建任务时的排期：优先级、截止日、先出方案、前置任务 */
export function ScheduleFields({
  value,
  onChange,
  projectTasks,
}: {
  value: Schedule;
  onChange: (s: Schedule) => void;
  projectTasks: AgentTask[];
}) {
  const [showDeps, setShowDeps] = useState(false);
  return (
    <div className="schedule-fields">
      <span className="inline">
        <span className="muted">优先级</span>
        <Picker
          value={String(value.priority)}
          label="优先级"
          options={PRIORITIES}
          onChange={(v) => onChange({ ...value, priority: Number(v) })}
        />
      </span>
      <label className="inline">
        <span className="muted">截止日</span>
        <input type="date" value={value.due_on} onChange={(e) => onChange({ ...value, due_on: e.target.value })} />
      </label>
      <label className="check" title="Agent 先只读代码写一页方案，审批人同意后才动手写代码">
        <input type="checkbox" checked={value.plan_first} onChange={(e) => onChange({ ...value, plan_first: e.target.checked })} />
        先出方案再写代码
      </label>
      <button type="button" className="link" aria-expanded={showDeps} onClick={() => setShowDeps((v) => !v)}>
        {value.depends_on.length ? `前置任务 ${value.depends_on.length} 个` : '设置前置任务'}
      </button>
      {showDeps && <DepPicker tasks={projectTasks} value={value.depends_on} onChange={(d) => onChange({ ...value, depends_on: d })} />}
    </div>
  );
}

/** 任务标题下的排期：能改的人直接改，其他人只看设过的 */
export function ScheduleRow({
  task,
  projectTasks,
  canEdit,
  onChanged,
  onOpenTask,
}: {
  task: AgentTask;
  projectTasks: AgentTask[];
  canEdit: boolean;
  onChanged?: () => Promise<void> | void;
  onOpenTask?: (taskId: string) => void;
}) {
  const [error, setError] = useState('');
  const [editing, setEditing] = useState(false);
  const [showAll, setShowAll] = useState(false);
  // 键盘敲日期会逐位变化：先放在本地，离开输入框或回车再存
  const [due, setDue] = useState(task.due_on ?? '');
  useEffect(() => setDue(task.due_on ?? ''), [task.due_on]);
  // 前置任务攒着一起存，连勾几个不会互相覆盖
  const [picked, setPicked] = useState<string[]>([]);
  const deps = task.deps ?? [];
  const waiting = blockers(task);
  const editable = canEdit && !isFinished(task);
  const save = async (payload: { priority?: number; due_on?: string; depends_on?: string[] }) => {
    setError('');
    try {
      await cloudApi.updateSchedule(task.task_id, payload);
      await onChanged?.();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };
  const commitDue = () => {
    if (due === (task.due_on ?? '')) return;
    if (due && due < '2000-01-01') setDue(task.due_on ?? '');
    else void save({ due_on: due });
  };
  if (!editable && (task.priority ?? 2) === 2 && !task.due_on && !deps.length) return null;
  return (
    <div className="schedule-row">
      {editable ? (
        <Picker
          value={String(task.priority ?? 2)}
          label="优先级"
          options={PRIORITIES}
          onChange={(v) => void save({ priority: Number(v) })}
        />
      ) : (
        <span>{PRIORITIES[task.priority ?? 2]?.label}</span>
      )}
      {editable ? (
        <label>
          截止{' '}
          <input
            type="date"
            aria-label="截止日"
            value={due}
            onChange={(e) => setDue(e.target.value)}
            onBlur={commitDue}
            onKeyDown={(e) => e.key === 'Enter' && commitDue()}
          />
        </label>
      ) : (
        task.due_on && <span>截止 {task.due_on}</span>
      )}
      {isOverdue(task) && <span className="danger-text">已过截止日</span>}
      {deps.length > 0 && (
        <span>
          前置：
          {(showAll ? deps : deps.slice(0, 3)).map((d, i) => (
            <span key={d.task_id}>
              {i > 0 && '、'}
              <button type="button" className="link" onClick={() => onOpenTask?.(d.task_id)}>
                {d.title}
              </button>
              {d.merged ? '（已合并）' : ''}
            </span>
          ))}
          {deps.length > 3 && (
            <button type="button" className="link" onClick={() => setShowAll((v) => !v)}>
              {showAll ? '收起' : ` 等 ${deps.length} 个`}
            </button>
          )}
        </span>
      )}
      {editable && task.status === 'ASSIGNED' && (
        <button type="button" className="link" aria-expanded={editing} onClick={() => {
            setPicked(deps.map((d) => d.task_id));
            setEditing((v) => !v);
          }}>
          {deps.length ? '改前置' : '设前置任务'}
        </button>
      )}
      {waiting.length > 0 && task.status === 'ASSIGNED' && <span className="warn-text">等 {waiting.length} 个前置任务合并</span>}
      {error && <span className="danger-text">{error}</span>}
      {editing && task.status === 'ASSIGNED' && (
        <>
          <DepPicker tasks={projectTasks.filter((t) => t.task_id !== task.task_id)} value={picked} onChange={setPicked} />
          <button
            type="button"
            className="btn"
            onClick={() => {
              setEditing(false);
              void save({ depends_on: picked });
            }}
          >
            保存前置任务
          </button>
        </>
      )}
    </div>
  );
}
