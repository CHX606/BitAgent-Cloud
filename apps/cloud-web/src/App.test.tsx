import { render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import App from './App';

const mockOverview = {
  project: {
    project_id: 'proj_commerce_core',
    name: 'Commerce Settlement Core',
    repo_path: '/repos/proj_commerce_core',
    default_branch: 'main',
    daily_token_budget: 300000,
    tokens_used_today: 4200,
    max_steps_per_task: 20,
  },
  members: [],
  tasks: [
    {
      task_id: 'task_fix_coupon',
      project_id: 'proj_commerce_core',
      creator_id: 'alice_dev',
      title: '修复满减优惠券超额抵扣缺陷',
      goal: '截断折后商品金额不低于 0',
      status: 'SUCCEEDED',
      branch_name: 'agent/task_fix_coupon',
      base_commit: 'abc1234',
      worktree_path: '/wt/task_fix_coupon',
      version: 5,
      max_steps: 20,
      steps_used: 3,
      token_budget: 60000,
      tokens_used: 2150,
      trace_id: 'tr_001',
      prompt_prefix_hash: 'deadbeef',
      cache_hit_turns: 1,
      baseline_diff: { verdict: 'PASSED_WITH_PRE_EXISTING' },
      merge_result: { merged: true },
      error_message: '',
      created_at: '2026-12-02T00:00:00Z',
      updated_at: '2026-12-02T00:01:00Z',
    },
  ],
  approvals: [],
  memories: [],
  security_audits: [],
  sandbox_pool: {
    image: 'bitagent-sandbox:py-node',
    target_pool_size: 3,
    warm_idle_count: 3,
    busy_count: 0,
    replenishing_count: 0,
    total_warm_leases: 6,
    total_destroyed: 6,
    orphans_reaped: 1,
    limits: {
      network: 'none',
      cpus: '1.0',
      memory: '512m',
      pids_limit: 64,
      user: '10001:10001',
      read_only_rootfs: true,
    },
  },
  active_worktrees: [{}],
  benchmarks: {
    phase1_worktree_handoff: {
      worktree_vs_full_clone: {
        concurrent_tasks: 8,
        incremental_disk_saved_ratio: 0.724,
        worktree_mean_ms: 85.2,
        full_clone_mean_ms: 340.5,
        wall_time_speedup_factor: 3.9,
      },
      cross_user_handoff_and_cas: {
        single_winner_enforced: true,
        cas_outcomes: ['CONFLICT_409', 'SUCCEEDED_200'],
      },
    },
    phase2_sandbox_pool: {
      cold_docker_run: { total_mean_ms: 1420, total_p50_ms: 1390, container_boot_mean_ms: 810 },
      warm_pool_exec: { total_mean_ms: 560, total_p50_ms: 540, lease_acquire_mean_ms: 0.8 },
      comparison: { end_to_end_speedup_mean: 2.54, container_acquire_speedup_factor: 1012.5 },
    },
    phase3_e2e_workflow: null,
  },
};

describe('BitAgent Cloud Web Console', () => {
  it('renders worktree savings, warm pool speedup, and accessible tabs', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const u = String(input);
        if (u.includes('/api/v1/overview')) {
          return new Response(JSON.stringify(mockOverview), { status: 200 });
        }
        return new Response(
          JSON.stringify({ task: mockOverview.tasks[0], events: [], approvals: [], spans: [] }),
          { status: 200 }
        );
      })
    );

    render(<App />);
    expect(screen.getByText('BitAgent Cloud')).toBeInTheDocument();
    expect(screen.getByRole('tablist', { name: 'BitAgent Cloud 核心协同模块' })).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByText('72.4%')).toBeInTheDocument();
      expect(screen.getByText('2.54x')).toBeInTheDocument();
    });
  });
});
