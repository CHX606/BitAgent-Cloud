import { fetchJson } from './api';

export type RequirementStatus = 'DRAFT' | 'PLANNED' | 'DISPATCHED' | 'REJECTED';

export interface PlanItem {
  key: string;
  title: string;
  goal: string;
  /** 空表示还没定负责人，派发前必须选 */
  assignee_id: string;
  priority: number;
  /** 空表示跟需求的截止日 */
  due_on: string;
  depends_on: string[];
  plan_first: boolean;
  /** AI 说明为什么这么分 */
  reason: string;
}

export interface RequirementTask {
  task_id: string;
  title: string;
  status: string;
  assignee_id: string;
  priority: number;
  due_on: string;
  merged: boolean;
  reverted: boolean;
  /** 合并进去的改动说明，待验收时才有 */
  change?: string;
}

export interface Requirement {
  requirement_id: string;
  project_id: string;
  title: string;
  body: string;
  status: RequirementStatus;
  author_id: string;
  reviewer_id: string;
  priority: number;
  due_on: string;
  /** 正在拆解或派发 */
  planning: boolean;
  error: string;
  reject_reason: string;
  items: PlanItem[];
  comments: Array<{ comment_id: string; author_id: string; body: string; created_at: string }>;
  tasks: RequirementTask[];
  progress: { total: number; merged: number };
  /** 派发之后走到哪：做着 / 等验收 / 验收过 */
  stage?: '' | 'DOING' | 'TO_ACCEPT' | 'ACCEPTED';
  ready_at?: string;
  accepted_at?: string;
  /** 空表示加上验收功能之前就做完的 */
  accepted_by?: string;
  /** 修改时带上：期间被别人改过就会被拒绝 */
  version: number;
  created_at: string;
  updated_at: string;
}

export interface RequirementInput {
  title: string;
  body: string;
  priority: number;
  due_on: string;
}

const project = (id: string) => `/api/v1/projects/${encodeURIComponent(id)}/requirements`;
const one = (id: string) => `/api/v1/requirements/${encodeURIComponent(id)}`;

async function send(url: string, method: string, body?: unknown): Promise<Requirement> {
  const res = await fetchJson<{ requirement: Requirement }>(url, { method, body: body === undefined ? undefined : JSON.stringify(body) });
  return res.requirement;
}

export const requirementsApi = {
  list: async (projectId: string) => (await fetchJson<{ requirements: Requirement[] }>(project(projectId))).requirements,
  create: (projectId: string, input: RequirementInput) => send(project(projectId), 'POST', input),
  edit: (id: string, version: number, input: RequirementInput) =>
    send(one(id), 'PATCH', { ...input, expected_version: version }),
  comment: (id: string, body: string) => send(`${one(id)}/comments`, 'POST', { body }),
  reject: (id: string, version: number, reason: string) =>
    send(`${one(id)}/reject`, 'POST', { reason, expected_version: version }),
  askAi: (id: string) => send(`${one(id)}/plan`, 'POST'),
  savePlan: (id: string, version: number, items: PlanItem[]) =>
    send(`${one(id)}/plan`, 'PUT', { items, expected_version: version }),
  accept: (id: string, version: number, note: string) => send(`${one(id)}/accept`, 'POST', { note, expected_version: version }),
  sendBack: (id: string, version: number, reason: string, assigneeId: string) =>
    send(`${one(id)}/send-back`, 'POST', { reason, assignee_id: assigneeId, expected_version: version }),
  nudge: (id: string) => fetchJson<{ nudged: string[] }>(`${one(id)}/nudge`, { method: 'POST' }),
  dispatch: (id: string, version: number) => send(`${one(id)}/dispatch`, 'POST', { expected_version: version }),
};
