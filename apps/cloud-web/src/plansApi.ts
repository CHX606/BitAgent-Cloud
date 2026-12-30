import { fetchJson } from './api';
import type { AgentTask } from './types';

export interface TaskPlan {
  plan_id: string;
  task_id: string;
  version: number;
  content: string;
  /** PENDING 待审 / APPROVED 同意 / CHANGES 要求修改 / CLOSED 任务关闭 */
  status: string;
  author_id: string;
  reviewer_id: string;
  comment: string;
  created_at: string;
  decided_at: string;
}

export interface TaskPlans {
  /** 从旧到新 */
  plans: TaskPlan[];
  viewer: { can_review: boolean; can_close: boolean; reason: string };
}

export const plansApi = {
  list: (taskId: string) => fetchJson<TaskPlans>(`/api/v1/tasks/${encodeURIComponent(taskId)}/plans`),
  decide: (planId: string, decision: 'APPROVED' | 'CHANGES', comment: string) =>
    fetchJson<{ task: AgentTask; plan: TaskPlan }>(`/api/v1/plans/${encodeURIComponent(planId)}/decide`, {
      method: 'POST',
      body: JSON.stringify({ decision, comment }),
    }),
  close: (taskId: string, reason: string) =>
    fetchJson<{ task: AgentTask }>(`/api/v1/tasks/${encodeURIComponent(taskId)}/plan/close`, {
      method: 'POST',
      body: JSON.stringify({ reason }),
    }),
};
