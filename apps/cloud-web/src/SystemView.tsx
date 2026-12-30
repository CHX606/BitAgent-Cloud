import { useEffect, useState } from 'react';
import { cloudApi } from './api';
import { clockTime, formatTokens, personName } from './format';
import type { MemberItem, PlatformOverview, UsageReport } from './types';
import { Empty } from './ui';

const DECISION: Record<string, string> = {
  DENIED: '拦截',
  DENIED_PROTECTED_FILE: '拦截 · 受保护文件',
  DENIED_PATH_BOUNDARY: '拦截 · 越界路径',
  DENIED_SCOPE: '拦截 · 越权',
  DENIED_CROSS_TASK: '拦截 · 跨任务',
};

const RISK: Record<string, string> = {
  LEVEL_1_READ_ONLY: '只读',
  LEVEL_2_WORKSPACE_WRITE: '写工作区',
  LEVEL_3_FORBIDDEN: '禁止',
};

const TOOL_NAME: Record<string, string> = {
  list_files: '查看目录',
  read_file: '读取文件',
  search_code: '搜索代码',
  write_file: '写入文件',
  replace_in_file: '修改文件',
  delete_file: '删除文件',
  run_command: '执行命令',
  read_web_page: '查网页',
  propose_patch: '暂存改动',
  sandbox_verify: '沙箱跑测试',
  run_tests: '沙箱跑测试',
  mcp_project_issues: '读取 Issue',
  mcp_engineering_docs: '读取团队规范',
};

function ms(v: number | undefined): string {
  if (v == null || Number.isNaN(v)) return '—';
  return v >= 1000 ? `${(v / 1000).toFixed(2)} s` : `${v.toFixed(v < 10 ? 2 : 0)} ms`;
}

export function SystemView({ overview, members }: { overview: PlatformOverview; members: MemberItem[] }) {
  const pool = overview.sandbox_pool;
  const proj = overview.project;
  const used = proj?.tokens_used_today ?? 0;
  const budget = proj?.daily_token_budget ?? 0;
  const pct = budget ? Math.min(100, (used / budget) * 100) : 0;
  const p1 = overview.benchmarks.phase1_worktree_handoff;
  const p2 = overview.benchmarks.phase2_sandbox_pool;

  const slots: Array<'busy' | 'idle' | 'warming' | 'empty'> = [
    ...Array(pool?.busy_count ?? 0).fill('busy'),
    ...Array(pool?.warm_idle_count ?? 0).fill('idle'),
    ...Array(pool?.replenishing_count ?? 0).fill('warming'),
  ];
  while (pool && slots.length < pool.target_pool_size) slots.push('empty');

  return (
    <div className="page">
      <header className="page-head">
        <h1>运行环境</h1>
      </header>

      {overview.model && (
        <section className="panel" aria-label="代码会发到哪里">
          <h2>代码会发到哪里</h2>
          {overview.model.configured ? (
            <>
              <p>
                模型 <strong>{overview.model.model}</strong>，地址 <strong className="mono">{overview.model.host}</strong>
                {overview.model.internal ? '（公司内网）' : '（外部服务）'}
              </p>
              <p className="muted">
                只有 Agent 干活时读到的内容会发过去，不会上传整个仓库；平台没有任何统计或上报。每个任务发过哪些文件，在任务的“用量”里能查到。
              </p>
            </>
          ) : (
            <p className="warn-text">还没有配置模型，Agent 不能干活。</p>
          )}
        </section>
      )}

      <div className="sys-grid">
        <section className="panel">
          <h2>今日 Token 用量</h2>
          <div className="big-figure">
            <span className="num">{formatTokens(used)}</span>
            <span className="muted"> / {formatTokens(budget)}</span>
          </div>
          <div className={`bar${pct > 85 ? ' warn' : ''}`}>
            <span style={{ width: `${pct}%` }} />
          </div>
          <dl className="kv">
            <div>
              <dt>单任务步数上限</dt>
              <dd className="num">{proj?.max_steps_per_task ?? '—'}</dd>
            </div>
            <div>
              <dt>主干分支</dt>
              <dd className="mono">{proj?.default_branch ?? '—'}</dd>
            </div>
          </dl>
        </section>

        <section className="panel">
          <h2>测试沙箱</h2>
          {pool ? (
            <>
              <div className="slots" aria-label="沙箱容器">
                {slots.map((s, i) => (
                  <span key={i} className={`slot ${s}`} title={{ busy: '执行中', idle: '空闲', warming: '预热中', empty: '未就绪' }[s]} />
                ))}
              </div>
              <div className="slot-legend muted">
                空闲 {pool.warm_idle_count} · 执行中 {pool.busy_count} · 预热中 {pool.replenishing_count}
              </div>
              <dl className="kv">
                <div>
                  <dt>镜像</dt>
                  <dd className="mono">{pool.image}</dd>
                </div>
                <div>
                  <dt>网络</dt>
                  <dd>{pool.limits.network === 'none' ? '禁用' : proj?.sandbox_network === 0 ? '这个项目已关闭' : '可以联网'}</dd>
                </div>
                <div>
                  <dt>CPU / 内存</dt>
                  <dd className="mono">
                    {pool.limits.cpus} 核 / {pool.limits.memory}
                  </dd>
                </div>
                <div>
                  <dt>进程上限</dt>
                  <dd className="num">{pool.limits.pids_limit}</dd>
                </div>
                <div>
                  <dt>根文件系统</dt>
                  <dd>{pool.limits.read_only_rootfs ? '只读' : '可写'}</dd>
                </div>
                <div>
                  <dt>累计使用</dt>
                  <dd className="num">{pool.total_warm_leases} 次</dd>
                </div>
              </dl>
            </>
          ) : (
            <Empty title="沙箱未启动" />
          )}
        </section>
      </div>

      {proj && <UsagePanel projectId={proj.project_id} members={members} />}

      <section className="section">
        <h2>工具审计</h2>
        {overview.security_audits.length === 0 ? (
          <Empty title="还没有审计记录" />
        ) : (
          <div className="table-wrap">
            <table className="data">
              <thead>
                <tr>
                  <th scope="col">时间</th>
                  <th scope="col">操作者</th>
                  <th scope="col">工具</th>
                  <th scope="col">风险</th>
                  <th scope="col">结果</th>
                  <th scope="col">原因</th>
                </tr>
              </thead>
              <tbody>
                {overview.security_audits.map((a) => (
                  <tr key={a.audit_id}>
                    <td className="num nowrap">{clockTime(a.created_at)}</td>
                    <td className="nowrap">{personName(a.actor_id, members)}</td>
                    <td className="nowrap" title={a.tool_name}>
                      {TOOL_NAME[a.tool_name] ?? a.tool_name}
                    </td>
                    <td className="nowrap">{RISK[a.risk_level] ?? a.risk_level}</td>
                    <td className="nowrap">
                      <span className={`pill ${a.decision.startsWith('DENIED') ? 'tone-danger' : 'tone-ok'}`}>
                        {DECISION[a.decision] ?? (a.decision.startsWith('DENIED') ? '拦截' : '放行')}
                      </span>
                    </td>
                    <td className="reason">
                      {a.reason}
                      {a.target_resource && <span className="mono muted"> {a.target_resource}</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* 开发时测的性能对比，日常用不上：默认收起 */}
      {(p1 || p2) && (
        <details className="section dev-tools">
          <summary>开发数据：性能基准</summary>
          <div className="table-wrap">
            <table className="data bench">
              <thead>
                <tr>
                  <th scope="col">项目</th>
                  <th scope="col" className="num">
                    本方案
                  </th>
                  <th scope="col" className="num">
                    对照
                  </th>
                  <th scope="col" className="num">
                    差异
                  </th>
                </tr>
              </thead>
              <tbody>
                {p1 && (
                  <tr>
                    <td>创建任务分支（worktree 对比完整克隆）</td>
                    <td className="num">{ms(p1.worktree_vs_full_clone.worktree_mean_ms)}</td>
                    <td className="num">{ms(p1.worktree_vs_full_clone.full_clone_mean_ms)}</td>
                    <td className="num">
                      {(p1.worktree_vs_full_clone.full_clone_mean_ms / Math.max(1e-9, p1.worktree_vs_full_clone.worktree_mean_ms)).toFixed(2)}×
                    </td>
                  </tr>
                )}
                {p2 && (
                  <>
                    <tr>
                      <td>领取沙箱容器（预热池对比冷启动）</td>
                      <td className="num">{ms(p2.warm_pool_exec.lease_acquire_mean_ms)}</td>
                      <td className="num">{ms(p2.cold_docker_run.container_boot_mean_ms)}</td>
                      <td className="num">{p2.comparison.container_acquire_speedup_factor.toFixed(0)}×</td>
                    </tr>
                    <tr>
                      <td>沙箱跑一次测试（端到端 P50）</td>
                      <td className="num">{ms(p2.warm_pool_exec.total_p50_ms)}</td>
                      <td className="num">{ms(p2.cold_docker_run.total_p50_ms)}</td>
                      <td className="num">{p2.comparison.end_to_end_speedup_mean.toFixed(2)}×</td>
                    </tr>
                  </>
                )}
              </tbody>
            </table>
          </div>
        </details>
      )}
    </div>
  );
}

/** 近 30 天用量：管理层最关心“花了多少、花在谁身上、值不值” */
/** 补上没有用量的日子，让柱子按真实日期排开 */
function fillDays(rows: UsageReport['by_day']): UsageReport['by_day'] {
  if (rows.length < 2) return rows;
  const known = new Map(rows.map((r) => [r.day, r.tokens]));
  const out: UsageReport['by_day'] = [];
  const end = Date.parse(`${rows[rows.length - 1].day}T00:00:00Z`);
  for (let t = Date.parse(`${rows[0].day}T00:00:00Z`); t <= end; t += 86_400_000) {
    const day = new Date(t).toISOString().slice(0, 10);
    out.push({ day, tokens: known.get(day) ?? 0 });
  }
  return out;
}

function UsagePanel({ projectId, members }: { projectId: string; members: MemberItem[] }) {
  const [report, setReport] = useState<UsageReport | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let alive = true;
    setFailed(false);
    cloudApi
      .usage(projectId, 30)
      .then((r) => alive && setReport(r))
      .catch(() => alive && setFailed(true));
    return () => {
      alive = false;
    };
  }, [projectId]);
  if (failed) return null;
  if (!report) return null;
  const t = report.totals;
  const days = fillDays(report.by_day);
  const peak = Math.max(1, ...report.by_day.map((d) => d.tokens));
  return (
    <section className="section usage-panel">
      <h2>近 {report.days} 天用量</h2>
      <dl className="kv usage-kv">
        <div>
          <dt>计费 Token</dt>
          <dd className="num">{formatTokens(t.billable)}</dd>
        </div>
        <div>
          <dt>缓存命中率</dt>
          <dd className="num">{Math.round(t.cache_hit_rate * 100)}%</dd>
        </div>
        <div>
          <dt>任务 / 已合并</dt>
          <dd className="num">
            {t.tasks} / {t.merged_tasks}
          </dd>
        </div>
        <div>
          <dt>每个合并任务平均</dt>
          <dd className="num">{t.tokens_per_merged_task == null ? '—' : formatTokens(t.tokens_per_merged_task)}</dd>
        </div>
      </dl>
      {days.length > 0 && (
        <div className="usage-days">
          <div className="usage-bars" role="img" aria-label={`每天用量，最多一天 ${formatTokens(peak)}`}>
            {days.map((d) => (
              <span
                key={d.day}
                title={`${d.day}：${formatTokens(d.tokens)}`}
                style={{ height: d.tokens ? `${Math.max(4, (d.tokens / peak) * 100)}%` : '1px' }}
              />
            ))}
          </div>
          <div className="usage-axis num">
            <span>{days[0].day.slice(5)}</span>
            {days.length > 1 && <span>{days[days.length - 1].day.slice(5)}</span>}
          </div>
        </div>
      )}
      {report.by_member.length > 0 && (
        <div className="table-wrap">
          <table className="data">
            <thead>
              <tr>
                <th>成员</th>
                <th className="num">计费 Token</th>
                <th className="num">负责任务</th>
                <th className="num">已合并</th>
              </tr>
            </thead>
            <tbody>
              {report.by_member.map((m) => (
                <tr key={m.user_id}>
                  <td>{personName(m.user_id, members)}</td>
                  <td className="num">{formatTokens(m.tokens)}</td>
                  <td className="num">{m.tasks}</td>
                  <td className="num">{m.merged}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {report.top_tasks.length > 0 && (
        <details className="usage-top">
          <summary>最耗用量的任务</summary>
          <ol>
            {report.top_tasks.map((x) => (
              <li key={x.task_id}>
                {x.title}（{personName(x.creator_id, members)}）：{formatTokens(x.tokens)}，{x.calls} 次模型调用
                {x.merged ? '，已合并' : ''}
              </li>
            ))}
          </ol>
        </details>
      )}
    </section>
  );
}
