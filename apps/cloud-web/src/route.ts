/** 地址栏和页面状态的对应：刷新不丢位置，链接能直接发给同事，浏览器的后退也能用。 */
export const VIEWS = ['requirements', 'progress', 'tasks', 'team', 'access', 'system', 'settings', 'admin', 'new-project'] as const;
export type View = (typeof VIEWS)[number];

export interface Route {
  /** 项目编号 */
  p?: string;
  view: View;
  task?: string;
  req?: string;
  /** changes：直接打开改动面板 */
  panel?: string;
}

export function parseRoute(search: string): Route {
  const q = new URLSearchParams(search);
  const get = (k: string) => q.get(k) || undefined;
  const view = VIEWS.find((v) => v === q.get('view')) ?? (get('req') ? 'requirements' : 'tasks');
  return { p: get('p'), view, task: get('task'), req: get('req'), panel: get('panel') };
}

export function formatRoute(r: Route): string {
  const q = new URLSearchParams();
  if (r.p) q.set('p', r.p);
  if (r.view !== 'tasks') q.set('view', r.view);
  if (r.view === 'tasks' && r.task) {
    q.set('task', r.task);
    if (r.panel) q.set('panel', r.panel);
  }
  if (r.view === 'requirements' && r.req) q.set('req', r.req);
  const s = q.toString();
  return s ? `?${s}` : '';
}

/** 能直接发给同事的完整链接 */
export function shareUrl(r: Route): string {
  return `${window.location.origin}${window.location.pathname}${formatRoute(r)}`;
}
