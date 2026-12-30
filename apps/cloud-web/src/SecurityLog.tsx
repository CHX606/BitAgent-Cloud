import { useCallback, useEffect, useState } from 'react';
import { cloudApi } from './api';
import { timeAgo } from './format';
import type { SecurityEvent } from './types';
import { Empty } from './ui';

const FILTERS: Array<{ key: string; label: string; group?: string; outcome?: string }> = [
  { key: 'all', label: '全部' },
  { key: 'login', label: '登录', group: 'login' },
  { key: 'failed', label: '登录失败', group: 'login', outcome: 'failed' },
  { key: 'admin', label: '账号操作', group: 'admin' },
  { key: 'code', label: '审批与合并', group: 'code' },
  { key: 'denied', label: '被拦截', group: 'denied' },
];

const REASON: Record<string, string> = {
  bad_credentials: '用户名或密码不对',
  locked: '输错太多次被锁定',
  disabled: '账号已停用',
  bad_old_password: '原密码不对',
};

function describe(e: SecurityEvent): string {
  const d = e.detail ?? {};
  const why = d.reason ? `（${REASON[String(d.reason)] ?? String(d.reason)}）` : '';
  const failed = e.outcome !== 'ok';
  switch (e.kind) {
    case 'login':
      return failed ? `密码登录失败${why}` : '密码登录';
    case 'sso_login':
      return failed ? `公司账号登录失败${why}` : '公司账号登录';
    case 'logout':
      return '退出登录';
    case 'register_by_invite':
      return '通过邀请链接注册了账号';
    case 'password_change':
      return failed ? `修改密码失败${why}` : '修改了自己的密码';
    case 'maintenance.purge':
      return '定期清理过期数据';
    case 'maintenance.worktrees_removed':
      return '清理做完的任务工作区';
    case 'repo.repaired':
      return '项目仓库有损坏，已自动修复';
    case 'repo.corrupted':
      return '项目仓库损坏，需要处理';
    case 'admin.backup_now':
      return '手动备份';
    case 'backup.created':
      return '备份完成';
    case 'backup.failed':
      return '备份失败';
    case 'admin.user_disable':
      return `停用了 ${e.target}`;
    case 'admin.user_enable':
      return `重新启用了 ${e.target}`;
    case 'admin.admin_grant':
      return `把 ${e.target} 设为管理员`;
    case 'admin.admin_revoke':
      return `取消了 ${e.target} 的管理员身份`;
    case 'admin.password_reset':
      return `重置了 ${e.target} 的密码`;
    case 'admin.project_archive':
      return `归档了项目 ${e.target}`;
    case 'admin.project_unarchive':
      return `恢复了项目 ${e.target}`;
    case 'admin.project_join':
      return `以所有者身份加入了项目 ${e.target}`;
    case 'webhook_add':
      return `添加了群机器人 · ${e.project_id}`;
    case 'webhook_remove':
      return `删除了群机器人 · ${e.project_id}`;
    case 'approval_decide': {
      const verb = d.decision === 'REJECTED' ? '关闭' : '批准';
      return failed ? `${verb}补丁被拒绝${why}` : `${verb}了补丁 · ${e.project_id}`;
    }
    case 'plan_decide': {
      const verb = { APPROVED: '同意了方案', CHANGES: '要求修改方案', CLOSED: '在方案阶段关闭了任务' }[String(d.decision)] ?? '处理了方案';
      return failed ? `${verb}：被拒绝${why}` : `${verb} · ${e.project_id}`;
    }
    case 'task_revert':
      return failed ? `撤回任务 ${e.target} 的合并失败${why}` : `把任务 ${e.target} 的改动从主干撤回 · ${e.project_id}`;
    case 'task_assign':
      return `把任务派给了 ${String(d.assignee_id ?? '')} · ${e.project_id}`;
    case 'task_merge':
      return failed ? `合并任务 ${e.target} 失败${why}` : `合并了任务 ${e.target} 到 ${String(d.branch ?? '')} · ${e.project_id}`;
    case 'mcp_token':
      return failed ? `申请工具令牌被拒绝 · ${e.project_id}` : `申请了工具令牌 · ${e.project_id}`;
    case 'csrf_rejected':
      return `拦截了一次来源可疑的修改请求 ${e.target}`;
    default:
      return `${e.kind} ${e.target}`;
  }
}

/** 安全日志（平台管理员）：登录、账号操作、审批合并和被拦截的请求。 */
export function SecurityLog({ notify }: { notify: (text: string, tone?: 'danger') => void }) {
  const [filter, setFilter] = useState('all');
  const [items, setItems] = useState<SecurityEvent[] | null>(null);

  const load = useCallback(
    async (key: string) => {
      const f = FILTERS.find((x) => x.key === key) ?? FILTERS[0];
      try {
        setItems((await cloudApi.adminSecurityEvents({ group: f.group, outcome: f.outcome })).items ?? []);
      } catch (e) {
        notify(`读取安全日志失败：${(e as Error).message}`, 'danger');
      }
    },
    [notify]
  );

  useEffect(() => {
    void load(filter);
  }, [filter, load]);

  return (
    <section className="section">
      <header className="section-head">
        <h2>安全日志</h2>
        <span className="versions" role="group" aria-label="筛选安全日志">
          {FILTERS.map((f) => (
            <button key={f.key} type="button" aria-pressed={f.key === filter} onClick={() => setFilter(f.key)}>
              {f.label}
            </button>
          ))}
        </span>
      </header>
      {items === null ? null : items.length === 0 ? (
        <Empty title="没有记录" />
      ) : (
        <ul className="audit sec-log">
          {items.map((e) => (
            <li key={e.event_id} data-outcome={e.outcome}>
              <span>
                <span className="mono">{e.username || e.user_id || (/^(maintenance|repo|backup)\./.test(e.kind) ? '系统' : '—')}</span> {describe(e)}
              </span>
              <span className="muted num" title={e.user_agent}>
                {e.ip || '—'} · {timeAgo(e.created_at)}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
