import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { errorText, reviewApi, type ReviewComment } from './reviewApi';
import type { PatchApproval } from './types';

const NONE: ReviewComment[] = [];

/** 一个任务的全部行意见（所有版本）。待审批时隔一会儿刷新，几个人同时评审能看到彼此的意见。 */
export function useReviewComments(
  taskId: string,
  approvals: PatchApproval[],
  notify: (text: string, tone?: 'ok' | 'danger') => void
) {
  const [state, setState] = useState<{ taskId: string; items: ReviewComment[]; canWrite: boolean } | null>(null);
  const taskRef = useRef(taskId);
  taskRef.current = taskId;
  const notifyRef = useRef(notify);
  notifyRef.current = notify;
  // 版本变了、审完了都要重新取
  const stamp = approvals.map((a) => `${a.approval_id}:${a.status}`).join();
  const pending = approvals.some((a) => a.status === 'PENDING');

  const reload = useCallback(async () => {
    try {
      const r = await reviewApi.list(taskId);
      if (taskRef.current === taskId) setState({ taskId, items: r.items ?? NONE, canWrite: Boolean(r.can_write) });
    } catch {
      // 取不到时保留已有的，下次刷新再试
    }
  }, [taskId]);

  useEffect(() => {
    if (!stamp) return;
    void reload();
    if (!pending) return;
    const id = window.setInterval(() => void reload(), 20_000);
    return () => window.clearInterval(id);
  }, [reload, stamp, pending]);

  const act = useCallback(
    async (what: string, run: () => Promise<unknown>) => {
      try {
        await run();
      } catch (e) {
        notifyRef.current(`${what}失败：${errorText(e)}`, 'danger');
      }
      await reload();
    },
    [reload]
  );
  const resolve = useCallback(
    (id: string, on: boolean) => act(on ? '标记已解决' : '取消已解决', () => reviewApi.resolve(id, on)),
    [act]
  );
  const remove = useCallback((id: string) => act('删除意见', () => reviewApi.remove(id)), [act]);

  const mine = state?.taskId === taskId ? state : null;
  const items = mine?.items ?? NONE;
  return useMemo(
    () => ({ items, canWrite: mine?.canWrite ?? false, reload, resolve, remove }),
    [items, mine?.canWrite, reload, resolve, remove]
  );
}
