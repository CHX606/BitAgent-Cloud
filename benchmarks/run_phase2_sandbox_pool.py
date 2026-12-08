"""Phase 2 基准评测：真实 Docker 容器每次冷启动 (`docker run`) vs `SandboxPoolManager` 热池领用延迟对比及安全拦截实证。

输出文件：`benchmarks/results/phase2_sandbox_pool_bench.json`
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
from statistics import mean, quantiles
import tempfile
from typing import Any

from bit_agent.cloud.paths import PROJECT_ROOT
from bit_agent.cloud.sandbox_pool import SandboxPoolManager


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    if len(vals) == 1:
        return round(vals[0], 2)
    qs = quantiles(vals, n=100, method="inclusive")
    return round(qs[min(98, max(0, int(round(p)) - 1))], 2)


async def run_phase2_benchmark() -> dict[str, Any]:
    iterations = 8
    with tempfile.TemporaryDirectory(prefix="ba_p2_bench_") as tmp_str:
        ws = Path(tmp_str) / "sample_repo"
        (ws / ".git").mkdir(parents=True)
        (ws / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (ws / "pyproject.toml").write_text("[tool.pytest.ini_options]\npythonpath = ['src']\n", encoding="utf-8")
        (ws / "src").mkdir(parents=True)
        (ws / "src" / "math_ops.py").write_text(
            "def weighted_sum(items: list[tuple[float, float]]) -> float:\n"
            "    return round(sum(v * w for v, w in items), 4)\n",
            encoding="utf-8",
        )
        (ws / "tests").mkdir(parents=True)
        (ws / "tests" / "test_math_ops.py").write_text(
            "from math_ops import weighted_sum\n\n"
            "def test_weighted_sum():\n"
            "    assert weighted_sum([(10.0, 0.3), (20.0, 0.7)]) == 17.0\n",
            encoding="utf-8",
        )

        pool = SandboxPoolManager(
            pool_size=3,
            cpus="1.0",
            memory="512m",
            pids_limit=64,
            pool_namespace="p2bench",
        )

        # 1. 实测 8 次每次新建冷启动 Docker 容器执行 pytest
        cold_totals: list[float] = []
        cold_boots: list[float] = []
        for _ in range(iterations):
            res = await pool.execute_cold_docker_run(ws, ["pytest", "-q"])
            assert res.exit_code == 0, res.stderr
            cold_totals.append(res.duration_ms)
            cold_boots.append(res.lease_acquire_ms)

        # 2. 启动 3 容器常驻预热池，实测 8 次热池领用执行（每次跑完异步补齐）
        await pool.start()
        warm_totals: list[float] = []
        warm_leases: list[float] = []
        try:
            for _ in range(iterations):
                res = await pool.execute_in_warm_pool(ws, ["pytest", "-q"])
                assert res.exit_code == 0, res.stderr
                warm_totals.append(res.duration_ms)
                warm_leases.append(res.lease_acquire_ms)
                # 短暂间隔模拟真实任务连续到达，让后台异步补池平滑工作
                await asyncio.sleep(0.35)

            # 3. 现场实测五项硬安全边界拦截结果写入基准报告
            uid_chk = await pool.execute_in_warm_pool(
                ws, ["python", "-c", "import os; print(os.getuid())"]
            )
            net_chk = await pool.execute_in_warm_pool(
                ws,
                ["python", "-c", "import socket; s=socket.socket(); s.settimeout(1.0); s.connect(('8.8.8.8', 53))"],
            )
            git_tamper_chk = await pool.execute_in_warm_pool(
                ws, ["python", "-c", "open('.git/HEAD', 'w').write('tamper')"]
            )
            cfg_tamper_chk = await pool.execute_in_warm_pool(
                ws, ["python", "-c", "open('pyproject.toml', 'w').write('tamper')"]
            )
            rootfs_chk = await pool.execute_in_warm_pool(
                ws, ["python", "-c", "open('/etc/tamper', 'w').write('x')"]
            )
        finally:
            await pool.close()

    cold_mean = round(mean(cold_totals), 2)
    warm_mean = round(mean(warm_totals), 2)
    cold_p50 = _pct(cold_totals, 50)
    warm_p50 = _pct(warm_totals, 50)
    cold_boot_mean = round(mean(cold_boots), 2)
    warm_lease_mean = max(0.05, round(mean(warm_leases), 2))

    report = {
        "benchmark": "phase2_docker_sandbox_cold_vs_warm_pool",
        "measured_at": datetime.now(UTC).isoformat(),
        "image": pool.image,
        "warm_pool_size": 3,
        "iterations": iterations,
        "cold_docker_run": {
            "total_mean_ms": cold_mean,
            "total_p50_ms": cold_p50,
            "total_p95_ms": _pct(cold_totals, 95),
            "container_boot_mean_ms": cold_boot_mean,
            "samples_ms": cold_totals,
        },
        "warm_pool_exec": {
            "total_mean_ms": warm_mean,
            "total_p50_ms": warm_p50,
            "total_p95_ms": _pct(warm_totals, 95),
            "lease_acquire_mean_ms": round(mean(warm_leases), 2),
            "samples_ms": warm_totals,
        },
        "comparison": {
            "end_to_end_speedup_mean": round(cold_mean / warm_mean, 2) if warm_mean > 0 else 0.0,
            "end_to_end_speedup_p50": round(cold_p50 / warm_p50, 2) if warm_p50 > 0 else 0.0,
            "container_acquire_speedup_factor": round(cold_boot_mean / warm_lease_mean, 1),
            "latency_saved_per_run_ms": round(cold_mean - warm_mean, 2),
        },
        "security_boundaries_verified": {
            "non_root_uid": uid_chk.stdout.strip(),
            "network_airgap_blocked": net_chk.exit_code != 0,
            "git_dir_readonly_blocked": git_tamper_chk.exit_code != 0,
            "pyproject_config_readonly_blocked": cfg_tamper_chk.exit_code != 0,
            "rootfs_readonly_blocked": rootfs_chk.exit_code != 0,
        },
    }

    out_path = PROJECT_ROOT / "benchmarks" / "results" / "phase2_sandbox_pool_bench.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[Phase 2 Bench] ColdMean={cold_mean}ms (P50={cold_p50}ms) vs "
        f"WarmMean={warm_mean}ms (P50={warm_p50}ms, LeaseMean={report['warm_pool_exec']['lease_acquire_mean_ms']}ms) | "
        f"Speedup={report['comparison']['end_to_end_speedup_mean']}x"
    )
    return report


if __name__ == "__main__":
    asyncio.run(run_phase2_benchmark())
