"""密钥拦截、合并后清理任务工作区、项目用量报表。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bit_agent.cloud.maintenance import Maintenance
from bit_agent.cloud.scripted_model import ScriptedToolModel
from bit_agent.cloud.secret_scan import scan_new_content, scan_unified_diff
from test_agent_loop_and_budget import FIX, SUBMIT, _cfg, _setup

AWS = "AKIA" + "ABCDEFGHIJKLMNOP"  # 拆开写，免得这个测试文件本身被扫描工具当成泄露


def test_secret_scan_levels() -> None:
    hits = scan_new_content(
        "app/cfg.py",
        f'KEY = "{AWS}"\npassword = "S3cure-Prod-Passw0rd!"\nAPI_KEY = "your_api_key_here_123"\nkeep = 1\n',
        "keep = 1\n",
    )
    assert [(h["line"], h["level"]) for h in hits] == [(1, "block"), (2, "warn")]
    assert AWS not in str(hits) and hits[0]["preview"] == "AKIA****"
    # 已有的行不算 Agent 的账；测试文件里的假密码不提醒，但真实格式的密钥照拦
    assert scan_new_content("app/cfg.py", f'KEY = "{AWS}"\n', f'KEY = "{AWS}"\n') == []
    assert scan_new_content("tests/test_login.py", 'password = "S3cure-Prod-Passw0rd!"\n', None) == []
    assert [h["kind"] for h in scan_unified_diff("k.pem", "@@ -0,0 +1,2 @@\n+-----BEGIN RSA PRIVATE KEY-----\n+abc\n")] == ["私钥"]


async def test_submit_with_real_secret_is_refused(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="修复截断", goal="负数应截断为 0")
    leaked = f'AWS_KEY = "{AWS}"\n\ndef clamp_non_negative(val: float) -> float:\n    return max(0.0, val)\n'
    seen: dict[str, Any] = {}

    def fix(model_input: Any) -> tuple[str, dict[str, Any]]:
        seen["refused"] = "疑似真实的密钥" in str(model_input) and AWS not in str(model_input).split("提交被平台拒收")[-1]
        return ("write_file", {"path": "src/calc.py", "content": "def clamp_non_negative(val: float) -> float:\n    return max(0.0, val)\n"})

    main = ScriptedToolModel([("write_file", {"path": "src/calc.py", "content": leaked}), SUBMIT, fix, SUBMIT])
    res = await orch.execute_until_approval(task["task_id"], agent_config=_cfg(main))
    assert seen == {"refused": True}
    assert res["task"]["status"] == "WAITING_APPROVAL" and AWS not in res["approval"]["patched_files"]["src/calc.py"]


def test_old_closed_task_worktrees_are_removed(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    old = orch.submit_task(project_id="proj_ag", creator_id="alice", title="旧任务", goal="x")
    fresh = orch.submit_task(project_id="proj_ag", creator_id="alice", title="新任务", goal="x")
    for t in (old, fresh):
        store.transition_task(t["task_id"], "CANCELLED", actor_id="bob")
    long_ago = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    with store.session() as db:
        db.execute("UPDATE agent_tasks SET updated_at = ? WHERE task_id = ?", (long_ago, old["task_id"]))
    m = Maintenance(store, orch)
    assert m.cleanup_worktrees() == [old["task_id"]]
    assert not Path(old["worktree_path"]).exists() and Path(fresh["worktree_path"]).exists()
    assert m.cleanup_worktrees() == []


async def test_usage_report_by_member_and_task(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    task = orch.submit_task(project_id="proj_ag", creator_id="alice", title="用量", goal="x")
    await orch.execute_until_approval(task["task_id"], agent_config=_cfg(ScriptedToolModel([FIX, SUBMIT], cached_tokens_per_call=800)))
    rep = store.usage_report("proj_ag", days=30)
    assert rep["totals"]["billable"] == 2 * 200 and rep["totals"]["calls"] == 2
    assert rep["totals"]["cache_hit_rate"] == 1.0 and rep["totals"]["tasks"] == 1
    assert rep["by_member"] == [{"user_id": "alice", "tokens": 400, "tasks": 1, "merged": 0}]
    assert rep["top_tasks"][0]["task_id"] == task["task_id"]
    assert sum(d["tokens"] for d in rep["by_day"]) == 400
