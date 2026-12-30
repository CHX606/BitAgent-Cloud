"""项目开关“允许 Agent 修改已有测试”：默认禁止；打开后允许，但审批时单独列出、必须有维护者批准。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bit_agent.cloud.approval_policy import EXISTING_TESTS_RULE_ID, evaluate, modified_existing_tests
from bit_agent.cloud.mcp_gateway import RiskGateDeniedError, TaskStatefulMCPSession


class _Store:
    def record_security_audit(self, *_a, **_kw):
        return None


class _Gate:
    store = _Store()

    def evaluate_and_audit(self, **_kw):
        return None


def _session(root: Path, allow: bool) -> TaskStatefulMCPSession:
    return TaskStatefulMCPSession(task_id="t1", project_id="p1", actor_id="dev", worktree_path=root,
                                  risk_gate=_Gate(), allow_test_edits=allow)


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_old.py").write_text("def test_v():\n    assert 1 == 1\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text("", encoding="utf-8")
    return tmp_path


def test_existing_tests_locked_by_default(tmp_path: Path) -> None:
    s = _session(_repo(tmp_path), allow=False)
    with pytest.raises(RiskGateDeniedError):
        s.stage_file_write("tests/test_old.py", "def test_v():\n    assert 2 == 2\n")


def test_existing_tests_editable_when_enabled_but_config_still_locked(tmp_path: Path) -> None:
    s = _session(_repo(tmp_path), allow=True)
    s.stage_file_write("tests/test_old.py", "def test_v():\n    assert 2 == 2\n")
    assert s.modified_tests == {"tests/test_old.py"}
    with pytest.raises(RiskGateDeniedError):
        s.stage_file_write("conftest.py", "import os\n")


def test_review_lists_modified_tests_as_own_requirement() -> None:
    approval = {
        "proposer_id": "dev",
        "patched_files": {"tests/test_old.py": "x", "tests/test_new.py": "y", "app.py": "z"},
        "original_files": {"tests/test_old.py": "old", "tests/test_new.py": None, "app.py": "a"},
        "file_diffs": [],
    }
    assert modified_existing_tests(approval) == ["tests/test_old.py"]
    rules = [{"rule_id": "r1", "pattern": "app.py", "approver_ids": ["sec"], "required_approvals": 1}]
    role_of = {"dev": "developer", "sec": "maintainer", "lead": "maintainer"}
    state = evaluate(approval, task={"creator_id": "dev"}, rules=rules, votes=[], role_of=role_of)
    req = {r["rule_id"]: r for r in state["requirements"]}
    assert req[EXISTING_TESTS_RULE_ID]["files"] == ["tests/test_old.py"]
    assert not state["satisfied"]
    voted = evaluate(approval, task={"creator_id": "dev"}, rules=rules,
                     votes=[{"reviewer_id": "sec", "decision": "APPROVED"}], role_of=role_of)
    assert voted["satisfied"]
