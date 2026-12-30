import { fetchJson } from './api';
import type { AgentTask } from './types';

/** 逐行评审意见。side=old 表示写在被删掉的行上，line 是改动前的行号；其余是改动后的行号。 */
export interface ReviewComment {
  comment_id: string;
  approval_id: string;
  task_id: string;
  path: string;
  line: number;
  side: 'new' | 'old';
  line_text: string;
  body: string;
  author_id: string;
  /** 空字符串表示还没解决 */
  resolved_at: string;
  resolved_by: string;
  created_at: string;
}

export interface RevertInfo {
  commit: string;
  by: string;
  reason: string;
  at: string;
  /** 改动之前推到过原仓库的这个分支 */
  pushed_branch?: string;
}

/** 没撤成的原因：code 决定界面怎么引导 */
export interface RevertProblem {
  code: 'conflict' | 'tests_failed' | 'tests_unavailable' | 'already_reverted' | 'busy' | 'error';
  message: string;
  files?: string[];
  failed_tests?: string[];
  output?: string;
}

const enc = encodeURIComponent;
const post = (body: unknown): RequestInit => ({ method: 'POST', body: JSON.stringify(body) });

export const reviewApi = {
  list: (taskId: string) =>
    fetchJson<{ items?: ReviewComment[]; can_write?: boolean }>(`/api/v1/tasks/${enc(taskId)}/review-comments`),
  add: (approvalId: string, at: Pick<ReviewComment, 'path' | 'line' | 'side' | 'body'>) =>
    fetchJson<ReviewComment>(`/api/v1/approvals/${enc(approvalId)}/comments`, post(at)),
  resolve: (id: string, resolved: boolean) =>
    fetchJson<ReviewComment>(`/api/v1/review-comments/${enc(id)}/resolve`, post({ resolved })),
  remove: (id: string) => fetchJson<{ deleted: string }>(`/api/v1/review-comments/${enc(id)}`, { method: 'DELETE' }),
  revert: (taskId: string, reason: string, force: boolean) =>
    fetchJson<{ task: AgentTask; reverted: RevertInfo }>(`/api/v1/tasks/${enc(taskId)}/revert`, post({ reason, force })),
};

export function errorText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export function revertProblem(e: unknown): RevertProblem {
  const d = (e as { info?: RevertProblem | null })?.info;
  if (d && typeof d.code === 'string' && typeof d.message === 'string') return d;
  return { code: 'error', message: errorText(e) };
}

/** 给任务发消息的字数上限（后端限制） */
export const MESSAGE_LIMIT = 4000;

export function commentPlace(c: Pick<ReviewComment, 'path' | 'line' | 'side'>): string {
  return `${c.path}:${c.line}${c.side === 'old' ? '（已删掉的行）' : ''}`;
}

/**
 * 把行意见和总体意见拼成发给 Agent 的一条消息。
 * 超过上限时只截短引用的代码（shortened=true），意见本身一字不少；还放不下就由界面拦住（over 是超出的字数）。
 */
export function buildFeedback(comments: ReviewComment[], overall: string): { text: string; shortened: boolean; over: number } {
  const total = overall.trim();
  if (!comments.length) return { text: total, shortened: false, over: Math.max(0, total.length - MESSAGE_LIMIT) };
  const longest = Math.max(0, ...comments.map((c) => c.line_text.trim().length));
  const render = (max: number) => {
    const items = comments.map((c, i) => {
      const code = c.line_text.trim();
      const quote = !code || max === 0 ? '' : `\n代码：${code.length > max ? `${code.slice(0, max)}…` : code}`;
      return `${i + 1}. ${commentPlace(c)}${quote}\n意见：${c.body}`;
    });
    return `逐行评审意见（${comments.length} 条，每条都要处理）：\n\n${items.join('\n\n')}${total ? `\n\n总体意见：\n${total}` : ''}`;
  };
  let text = render(longest);
  let shortened = false;
  for (const max of [120, 60, 30, 0]) {
    if (text.length <= MESSAGE_LIMIT) break;
    if (max >= longest) continue;
    text = render(max);
    shortened = true;
  }
  return { text, shortened, over: Math.max(0, text.length - MESSAGE_LIMIT) };
}
