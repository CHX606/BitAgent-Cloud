import { fetchJson } from './api';
import type { Bug, BugSeverity } from './bugsApi';

/** accept：任务都合并了，等提需求的人验收 */
export type Risk = 'overdue' | 'soon' | 'failed' | 'accept' | 'ok' | 'done';

export type BlockerKind =
  | 'question'
  | 'failed'
  | 'verify_failed'
  | 'reverted'
  | 'conflict'
  | 'breaks_main'
  | 'no_reviewer'
  | 'approval'
  | 'plan'
  | 'merge'
  | 'not_started'
  | 'waiting_dep';

export interface Blocker {
  task_id: string;
  title: string;
  kind: BlockerKind;
  /** 等谁：审批类是按审批规则算出来、还能投票的人 */
  waiting_on: string[];
  since: string;
  /** 等前置时是前置任务的标题 */
  detail: string;
}

export interface ProgressGroup {
  requirement_id: string;
  title: string;
  priority: number;
  due_on: string;
  total: number;
  merged: number;
  percent: number;
  risk: Risk;
  /** 等谁验收 */
  accept_waiting_on?: string[];
  ready_at?: string;
  blockers: Blocker[];
  blocker_total: number;
}

export interface ProjectProgress {
  today: string;
  summary: {
    open_tasks: number;
    merged_this_week: number;
    overdue: number;
    blocked: number;
    pending_review: number;
    open_bugs: number;
    bugs_by_severity: Record<BugSeverity, number>;
  };
  requirements: ProgressGroup[];
  /** 不属于任何需求的任务；没有就是 null */
  others: ProgressGroup | null;
  members: Array<{ user_id: string; open_tasks: number; to_review: number; overdue: number; active: boolean }>;
  bugs: Bug[];
}

export const getProgress = (projectId: string) =>
  fetchJson<ProjectProgress>(`/api/v1/projects/${encodeURIComponent(projectId)}/progress`);
