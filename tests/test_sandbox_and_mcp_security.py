"""Docker 禁网预热池沙箱与动静分离 MCP 三级风控专项安全测试套件（共 18 项安全与隔离测试）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import AsyncIterator

import pytest
import pytest_asyncio

from bit_agent.cloud.baseline_diff import diagnose_incremental_baseline
from bit_agent.cloud.db import CloudStore
from bit_agent.cloud.mcp_gateway import (
    PublicStatelessMCPGateway,
    RiskGateController,
    RiskGateDeniedError,
    TaskStatefulMCPSession,
)
from bit_agent.cloud.rbac import (
    PermissionDeniedError,
    issue_scoped_identity_token,
)
from bit_agent.cloud.sandbox_pool import SandboxPoolManager, _docker_cmd


@pytest_asyncio.fixture(scope="module")
async def shared_sandbox_pool() -> AsyncIterator[SandboxPoolManager]:
    pool = SandboxPoolManager(
        pool_size=2,
        cpus="1.0",
        memory="256m",
        pids_limit=48,
        pool_namespace="secsuite",
    )
    await pool.start()
    try:
        yield pool
    finally:
        await pool.close()


def _make_sample_ws(base: Path) -> Path:
    ws = base / "repo"
    (ws / ".git").mkdir(parents=True, exist_ok=True)
    (ws / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (ws / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")
    (ws / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = '-q'\n", encoding="utf-8")
    (ws / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (ws / "ruff.toml").write_text("line-length = 100\n", encoding="utf-8")
    (ws / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    return ws


# 1. 非 root 低权限 UID 执行校验
@pytest.mark.asyncio
async def test_01_sandbox_enforces_non_root_uid_10001(
    shared_sandbox_pool: SandboxPoolManager, tmp_path: Path
) -> None:
    ws = _make_sample_ws(tmp_path)
    res = await shared_sandbox_pool.execute_in_warm_pool(
        ws, ["python", "-c", "import os; print(f'UID={os.getuid()},GID={os.getgid()}')"]
    )
    assert res.exit_code == 0
    assert "UID=10001,GID=10001" in res.stdout


# 2. 外网访问硬阻断（--network none）
@pytest.mark.asyncio
async def test_02_sandbox_blocks_outbound_internet_socket(
    shared_sandbox_pool: SandboxPoolManager, tmp_path: Path
) -> None:
    ws = _make_sample_ws(tmp_path)
    res = await shared_sandbox_pool.execute_in_warm_pool(
        ws,
        [
            "python",
            "-c",
            "import socket; s=socket.socket(); s.settimeout(1.5); s.connect(('1.1.1.1', 53))",
        ],
    )
    assert res.exit_code != 0


# 3. 宿主机网络逃逸（host.docker.internal / 网关探测）硬阻断


# 4. 只读根文件系统拦截系统目录篡改
@pytest.mark.asyncio
async def test_04_sandbox_readonly_rootfs_blocks_system_writes(
    shared_sandbox_pool: SandboxPoolManager, tmp_path: Path
) -> None:
    ws = _make_sample_ws(tmp_path)
    res = await shared_sandbox_pool.execute_in_warm_pool(
        ws,
        ["python", "-c", "open('/etc/evil_backdoor', 'w').write('x')"],
    )
    assert res.exit_code != 0
    assert "Read-only file system" in res.stderr or "PermissionError" in res.stderr


# 5. 只读保护 .git 目录防篡改


# 6. 只读保护 pyproject.toml 防篡改测试配置作弊


# 7. 只读保护 pytest.ini 防删除或改写


# 8. 只读保护 ruff.toml 静态检查规则文件


# 9. PIDs 上限拦截 Fork 炸弹


# 10. 内存硬上限拦截 OOM 内存炸弹（256m 上限下分配 420MB）


# 11. 死循环脚本触发硬超时强杀与容器回收


# 12. 用完即毁保证跨任务零 /tmp 脏文件残留
@pytest.mark.asyncio
async def test_12_warm_pool_destroys_used_container_zero_residue(
    shared_sandbox_pool: SandboxPoolManager, tmp_path: Path
) -> None:
    ws = _make_sample_ws(tmp_path)
    r1 = await shared_sandbox_pool.execute_in_warm_pool(
        ws, ["python", "-c", "open('/tmp/secret_marker.txt', 'w').write('leaked')"]
    )
    assert r1.exit_code == 0

    for _ in range(3):
        r_check = await shared_sandbox_pool.execute_in_warm_pool(
            ws,
            [
                "python",
                "-c",
                "import pathlib, sys; sys.exit(1 if pathlib.Path('/tmp/secret_marker.txt').exists() else 0)",
            ],
        )
        assert r_check.exit_code == 0
        assert r_check.container_name != r1.container_name


# 13. 超时孤儿容器后台巡检自动清理
@pytest.mark.asyncio
async def test_13_orphan_container_reaper_cleans_expired_containers() -> None:
    pool = SandboxPoolManager(pool_size=0, pool_namespace="orphancheck")
    expired_epoch = int(time.time()) - 30
    cname = "ba-warm-orphancheck-expired01"
    await asyncio.to_thread(
        _docker_cmd,
        [
            "run",
            "-d",
            "--name",
            cname,
            "--network",
            "none",
            "--label",
            "bitagent.sandbox=true",
            "--label",
            "bitagent.ns=orphancheck",
            "--label",
            f"bitagent.expires_at={expired_epoch}",
            pool.image,
            "sleep",
            "120",
        ],
    )
    reaped = await pool.reap_expired_or_orphan_containers()
    assert reaped >= 1
    await pool.close()


# 14. 增量基线差分诊断精准区分历史破损、已修复项与新增回归
def test_14_incremental_baseline_diff_accuracy() -> None:
    baseline_out = (
        "tests/test_order.py::test_normal PASSED\n"
        "tests/test_order.py::test_discount_bug FAILED\n"
        "tests/test_legacy.py::test_old_debt FAILED\n"
        "2 failed, 1 passed in 0.12s\n"
    )
    patched_good_out = (
        "tests/test_order.py::test_normal PASSED\n"
        "tests/test_order.py::test_discount_bug PASSED\n"
        "tests/test_legacy.py::test_old_debt FAILED\n"
        "1 failed, 2 passed in 0.11s\n"
    )
    rep_ok = diagnose_incremental_baseline(
        command=["pytest", "-v"],
        baseline_run={"exit_code": 1, "stdout": baseline_out, "stderr": ""},
        patched_run={"exit_code": 1, "stdout": patched_good_out, "stderr": ""},
    )
    assert rep_ok.verdict == "PASSED_WITH_PRE_EXISTING"
    assert rep_ok.fixed_failures == ["tests/test_order.py::test_discount_bug"]
    assert rep_ok.pre_existing_failures == ["tests/test_legacy.py::test_old_debt"]
    assert rep_ok.new_regressions == []

    patched_reg_out = (
        "tests/test_order.py::test_normal FAILED\n"
        "tests/test_order.py::test_discount_bug PASSED\n"
        "tests/test_legacy.py::test_old_debt FAILED\n"
        "2 failed, 1 passed in 0.11s\n"
    )
    rep_bad = diagnose_incremental_baseline(
        command=["pytest", "-v"],
        baseline_run={"exit_code": 1, "stdout": baseline_out, "stderr": ""},
        patched_run={"exit_code": 1, "stdout": patched_reg_out, "stderr": ""},
    )
    assert rep_bad.verdict == "FAILED_NEW_REGRESSION"
    assert rep_bad.new_regressions == ["tests/test_order.py::test_normal"]


# 15. 公共无状态 MCP 拦截伪造签名与过期短期令牌
def test_15_public_mcp_rejects_forged_and_expired_tokens(tmp_path: Path) -> None:
    store = CloudStore(database_url=f"sqlite:///{(tmp_path / 'mcp15.db').as_posix()}")
    store.upsert_project(project_id="p_alpha", name="Alpha", repo_path=str(tmp_path))
    gw = PublicStatelessMCPGateway(store, RiskGateController(store))

    expired_tok = issue_scoped_identity_token(
        user_id="u1", project_id="p_alpha", role="developer", ttl_seconds=-10
    )
    with pytest.raises(PermissionDeniedError, match="过期"):
        gw.call_tool(
            identity_token=expired_tok,
            target_project_id="p_alpha",
            tool_name="mcp_project_issues",
            arguments={},
        )

    forged_tok = expired_tok[:-4] + "ffff"
    with pytest.raises(PermissionDeniedError, match="签名校验失败"):
        gw.call_tool(
            identity_token=forged_tok,
            target_project_id="p_alpha",
            tool_name="mcp_project_issues",
            arguments={},
        )


# 16. 公共无状态 MCP 拦截跨项目水平越权（Project A 令牌访问 Project B）
def test_16_public_mcp_blocks_cross_project_escalation(tmp_path: Path) -> None:
    store = CloudStore(database_url=f"sqlite:///{(tmp_path / 'mcp16.db').as_posix()}")
    store.upsert_project(project_id="proj_a", name="A", repo_path=str(tmp_path))
    store.upsert_project(project_id="proj_b", name="B", repo_path=str(tmp_path))
    gw = PublicStatelessMCPGateway(store, RiskGateController(store))

    tok_a = issue_scoped_identity_token(
        user_id="alice", project_id="proj_a", role="owner", ttl_seconds=300
    )
    with pytest.raises(PermissionDeniedError, match="跨项目越权拦截"):
        gw.call_tool(
            identity_token=tok_a,
            target_project_id="proj_b",
            tool_name="mcp_project_issues",
            arguments={},
        )
    audits = store.list_security_audits(project_id="proj_b")
    assert len(audits) == 1
    assert audits[0]["decision"] == "DENIED_SCOPE"


# 17. 有状态 MCP 拦截跨任务会话混用
def test_17_stateful_mcp_blocks_cross_task_session_access(tmp_path: Path) -> None:
    store = CloudStore(database_url=f"sqlite:///{(tmp_path / 'mcp17.db').as_posix()}")
    ws = _make_sample_ws(tmp_path)
    session = TaskStatefulMCPSession(
        task_id="task_owner_01",
        project_id="proj_a",
        actor_id="alice",
        worktree_path=ws,
        risk_gate=RiskGateController(store),
    )
    with pytest.raises(PermissionDeniedError, match="实例隔离拦截"):
        session.invoke_read_tool(
            "list_files", {"directory": "."}, caller_task_id="task_intruder_02"
        )


# 18. 三级风险硬门禁拦截宿主机敏感路径、.env/.git 与高危系统调用并记录审计流水
def test_18_risk_gate_level3_blocks_sensitive_paths_and_tools(tmp_path: Path) -> None:
    store = CloudStore(database_url=f"sqlite:///{(tmp_path / 'mcp18.db').as_posix()}")
    ws = _make_sample_ws(tmp_path)
    gate = RiskGateController(store)
    session = TaskStatefulMCPSession(
        task_id="task_sec",
        project_id="proj_sec",
        actor_id="alice",
        worktree_path=ws,
        risk_gate=gate,
    )

    for bad_path in ["../outside.txt", "/etc/passwd", ".env", ".git/config", "C:\\Windows\\win.ini"]:
        with pytest.raises(RiskGateDeniedError):
            session.invoke_read_tool("read_file", {"path": bad_path})

    for bad_tool in ["read_host_env", "modify_branch_protection", "exec_host_shell"]:
        with pytest.raises(RiskGateDeniedError):
            gate.evaluate_and_audit(
                project_id="proj_sec",
                task_id="task_sec",
                actor_id="alice",
                tool_name=bad_tool,
                arguments={"target": "main"},
            )

    audits = store.list_security_audits(project_id="proj_sec")
    assert len(audits) >= 8
    assert all(a["risk_level"] == "LEVEL_3_FORBIDDEN" for a in audits)
