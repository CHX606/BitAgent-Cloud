import type {
  AgentTask,
  PatchApproval,
  PlatformOverview,
  TaskEvent,
  TeamMemory,
  TraceSpan,
} from './types';

async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
    ...init,
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const data = await res.json();
      if (data?.detail) {
        detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
      }
    } catch {
      // ignore
    }
    throw new Error(detail);
  }
  return (await res.json()) as T;
}

export const cloudApi = {
  getOverview: (projectId: string, viewerId: string) =>
    fetchJson<PlatformOverview>(
      `/api/v1/overview?project_id=${encodeURIComponent(projectId)}&viewer_id=${encodeURIComponent(viewerId)}`
    ),
  getTaskDetail: (taskId: string, viewerId: string) =>
    fetchJson<{
      task: AgentTask;
      events: TaskEvent[];
      approvals: PatchApproval[];
      spans: TraceSpan[];
    }>(`/api/v1/tasks/${encodeURIComponent(taskId)}?viewer_id=${encodeURIComponent(viewerId)}`),
  getTaskEventsCursor: (taskId: string, afterSeq: number) =>
    fetchJson<{ task_id: string; after_seq: number; last_seq: number; events: TaskEvent[] }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/events?after_seq=${afterSeq}`
    ),
  createTask: (payload: {
    project_id: string;
    creator_id: string;
    title: string;
    goal: string;
    auto_run_phase1: boolean;
    use_live_llm: boolean;
  }) =>
    fetchJson<{ task: AgentTask; approval: PatchApproval | null }>('/api/v1/tasks', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  decideApproval: (
    approvalId: string,
    payload: { reviewer_id: string; expected_version: number; decision: 'APPROVED' | 'REJECTED'; comment: string }
  ) =>
    fetchJson<{ task: AgentTask; approval: PatchApproval; baseline_diff: Record<string, unknown> | null }>(
      `/api/v1/approvals/${encodeURIComponent(approvalId)}/decide`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      }
    ),
  rollbackTask: (taskId: string, operatorId: string) =>
    fetchJson<{ task: AgentTask }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/rollback?operator_id=${encodeURIComponent(operatorId)}`,
      { method: 'POST' }
    ),
  mergeTask: (taskId: string, mergerId: string) =>
    fetchJson<{ task: AgentTask; merge_report: Record<string, unknown> }>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/merge`,
      {
        method: 'POST',
        body: JSON.stringify({ merger_id: mergerId }),
      }
    ),
  createMemory: (payload: {
    project_id: string;
    author_id: string;
    tier: 'personal' | 'task' | 'project_shared';
    module_tag: string;
    title: string;
    content: string;
  }) =>
    fetchJson<TeamMemory>('/api/v1/memories', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  reviewMemory: (
    memoryId: string,
    payload: { reviewer_id: string; expected_version: number; action: 'approve' | 'reject'; module_tag?: string }
  ) =>
    fetchJson<TeamMemory>(`/api/v1/memories/${encodeURIComponent(memoryId)}/review`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  rollbackMemory: (memoryId: string, toVersion: number, operatorId: string) =>
    fetchJson<TeamMemory>(`/api/v1/memories/${encodeURIComponent(memoryId)}/rollback`, {
      method: 'POST',
      body: JSON.stringify({ to_version: toVersion, operator_id: operatorId }),
    }),
};
