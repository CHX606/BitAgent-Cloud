import { fetchJson } from './api';
import type { StatusTone } from './format';

export type BugSeverity = 'blocker' | 'major' | 'normal' | 'minor';
export type BugStatus = 'OPEN' | 'TO_VERIFY' | 'CLOSED';

export interface Bug {
  bug_id: string;
  project_id: string;
  /** 出问题的任务 */
  task_id: string;
  task_title: string;
  fix_task_id: string;
  /** 当前的修复任务；正在建或没建成时为空 */
  fix_task: { task_id: string; title: string; status: string; assignee_id: string; merged: boolean; reverted: boolean } | null;
  reporter_id: string;
  title: string;
  detail: string;
  severity: BugSeverity;
  status: BugStatus;
  reopen_count: number;
  close_note: string;
  created_at: string;
  updated_at: string;
  closed_at: string;
  /** 没有进行中的修复任务，可以重新派一个 */
  can_refix: boolean;
  /** 可以不修、直接关闭 */
  can_close: boolean;
  /** 当前登录的人是提单人或维护者 */
  can_manage?: boolean;
}

export const SEVERITIES: Array<{ value: BugSeverity; label: string }> = [
  { value: 'blocker', label: '阻塞' },
  { value: 'major', label: '严重' },
  { value: 'normal', label: '一般' },
  { value: 'minor', label: '轻微' },
];

export const severityLabel = (s: BugSeverity) => SEVERITIES.find((x) => x.value === s)?.label ?? s;

export const BUG_STATUS: Record<BugStatus, { label: string; tone: StatusTone }> = {
  OPEN: { label: '待修', tone: 'attention' },
  TO_VERIFY: { label: '待验证', tone: 'active' },
  CLOSED: { label: '已关闭', tone: 'neutral' },
};

const onTask = (id: string) => `/api/v1/tasks/${encodeURIComponent(id)}/bugs`;
const act = (id: string, action: string, body: unknown) =>
  fetchJson<{ bug: Bug }>(`/api/v1/bugs/${encodeURIComponent(id)}/${action}`, { method: 'POST', body: JSON.stringify(body) });

export const bugsApi = {
  onTask: (taskId: string) => fetchJson<{ bugs: Bug[]; fix_for: Bug | null }>(onTask(taskId)),
  open: (taskId: string, input: { title: string; detail: string; severity: BugSeverity }) =>
    fetchJson<{ bug: Bug }>(onTask(taskId), { method: 'POST', body: JSON.stringify(input) }),
  verify: (bugId: string, passed: boolean, note: string) => act(bugId, 'verify', { passed, note }),
  refix: (bugId: string, note: string) => act(bugId, 'refix', { note }),
  close: (bugId: string, note: string) => act(bugId, 'close', { note }),
};
