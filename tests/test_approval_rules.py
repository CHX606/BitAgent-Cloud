"""按目录指定审批人 + 多人审批。"""

from __future__ import annotations

from pathlib import Path

from bit_agent.cloud import approval_policy
from bit_agent.cloud.approval_policy import evaluate, path_matches

from tests.test_rbac_worktree_and_relay import _bootstrap, _offline_task


def test_path_patterns() -> None:
    assert path_matches("src/", "src/calc.py")
    assert path_matches("src", "src/pay/a.py")
    assert not path_matches("src", "srcx/a.py")
    assert path_matches("src/*.py", "src/calc.py")
    assert not path_matches("src/*.py", "src/pay/calc.py")
    assert path_matches("**/*.sql", "db/migrations/001.sql")
    assert path_matches("**/*.sql", "init.sql")
    assert path_matches("*", "anything/at/all.txt")
    assert not path_matches("docs/", "src/docs.py")


def test_evaluate_counts_only_eligible_votes() -> None:
    approval = {"approval_id": "a1", "project_id": "p", "proposer_id": "alice", "patched_files": {"src/pay/x.py": ""}}
    task = {"creator_id": "alice"}
    rules = [
        {"rule_id": "r1", "pattern": "src/pay/", "approver_ids": ["bob", "erin"], "required_approvals": 2},
        {"rule_id": "r2", "pattern": "docs/", "approver_ids": ["zed"], "required_approvals": 1},
    ]
    roles = {"alice": "maintainer", "bob": "maintainer", "erin": "developer", "carol": "owner"}
    votes = [
        {"reviewer_id": "carol", "decision": "APPROVED"},
        {"reviewer_id": "bob", "decision": "APPROVED"},
    ]
    st = evaluate(approval, task=task, rules=rules, votes=votes, role_of=roles)
    # 只有 src/pay/ 这条规则生效；carol 不在指定名单里，不算
    assert [r["rule_id"] for r in st["requirements"]] == ["r1"]
    assert st["requirements"][0]["approved_by"] == ["bob"]
    assert not st["satisfied"]
    votes.append({"reviewer_id": "erin", "decision": "APPROVED"})
    assert evaluate(approval, task=task, rules=rules, votes=votes, role_of=roles)["satisfied"]

    # 没有规则命中时，任意 1 位维护者批准即可；开发者不算
    plain = {**approval, "patched_files": {"README.md": ""}}
    st = evaluate(plain, task=task, rules=rules, votes=[{"reviewer_id": "erin", "decision": "APPROVED"}], role_of=roles)
    assert st["requirements"][0]["rule_id"] == "default" and not st["satisfied"]


def test_http_directory_rule_needs_two_named_approvers(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "rules.db")
    try:
        url = "/api/v1/projects/proj_relay/approval-rules"
        rule = {"pattern": "src/", "approver_ids": ["bob_maintainer", "erin_dev"], "required_approvals": 2}
        # 只有所有者能配规则；只读成员不能当审批人；人数不能超过名单
        assert client.post(url, headers=h["bob_maintainer"], json=rule).status_code == 403
        assert client.post(url, headers=h["carol_owner"], json={**rule, "approver_ids": ["dave_viewer"], "required_approvals": 1}).status_code == 400
        assert client.post(url, headers=h["carol_owner"], json={**rule, "required_approvals": 3}).status_code == 400
        assert client.post(url, headers=h["carol_owner"], json={**rule, "approver_ids": ["nobody"], "required_approvals": 1}).status_code == 400
        r = client.post(url, headers=h["carol_owner"], json=rule)
        assert r.status_code == 200, r.text
        assert len(client.get(url, headers=h["dave_viewer"]).json()["rules"]) == 1

        created = _offline_task(client, h["alice_dev"], "修负数截断")
        aid = created["approval"]["approval_id"]
        tid = created["task"]["task_id"]

        detail = client.get(f"/api/v1/tasks/{tid}", headers=h["carol_owner"]).json()
        review = detail["approvals"][0]["review"]
        assert review["requirements"][0]["required"] == 2 and not review["satisfied"]
        # 所有者不在 src/ 的审批名单里，这票不算，所以不让投
        assert review["viewer"]["can_review"] is False
        denied = client.post(f"/api/v1/approvals/{aid}/decide", headers=h["carol_owner"], json={"expected_version": 1, "decision": "APPROVED"})
        assert denied.status_code == 403

        # 第一票：指定审批人里的开发者也能批，但还差一人，任务继续等待
        first = client.post(f"/api/v1/approvals/{aid}/decide", headers=h["erin_dev"], json={"expected_version": 1, "decision": "APPROVED"})
        assert first.status_code == 200, first.text
        assert first.json()["waiting_for_more_approvals"] is True
        assert client.get(f"/api/v1/tasks/{tid}", headers=h["erin_dev"]).json()["task"]["status"] == "WAITING_APPROVAL"
        again = client.post(f"/api/v1/approvals/{aid}/decide", headers=h["erin_dev"], json={"expected_version": 1, "decision": "APPROVED"})
        assert again.status_code == 400

        # 第二票凑齐，补丁放行并完成沙箱验收
        second = client.post(f"/api/v1/approvals/{aid}/decide", headers=h["bob_maintainer"], json={"expected_version": 1, "decision": "APPROVED"})
        assert second.status_code == 200, second.text
        assert second.json()["task"]["status"] == "SUCCEEDED"
        done = client.get(f"/api/v1/tasks/{tid}", headers=h["alice_dev"]).json()["approvals"][0]["review"]
        assert done["satisfied"] and sorted(done["requirements"][0]["approved_by"]) == ["bob_maintainer", "erin_dev"]
    finally:
        client.__exit__(None, None, None)


def test_revision_voids_earlier_votes(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "rules_rev.db")
    try:
        client.post(
            "/api/v1/projects/proj_relay/approval-rules",
            headers=h["carol_owner"],
            json={"pattern": "src/", "approver_ids": ["bob_maintainer", "erin_dev"], "required_approvals": 2},
        )
        created = _offline_task(client, h["alice_dev"], "返工前的版本")
        aid = created["approval"]["approval_id"]
        ok = client.post(f"/api/v1/approvals/{aid}/decide", headers=h["erin_dev"], json={"expected_version": 1, "decision": "APPROVED"})
        assert ok.status_code == 200
        # 发起人要求返工：旧版本作废，之前的票不再算，补最后一票也不会放行
        client.app.state.store.supersede_pending_approvals(created["task"]["task_id"], actor_id="alice_dev")
        late = client.post(f"/api/v1/approvals/{aid}/decide", headers=h["bob_maintainer"], json={"expected_version": 1, "decision": "APPROVED"})
        assert late.status_code == 409
    finally:
        client.__exit__(None, None, None)


def test_any_approver_can_reject_immediately(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "rules_rej.db")
    try:
        client.post(
            "/api/v1/projects/proj_relay/approval-rules",
            headers=h["carol_owner"],
            json={"pattern": "src/", "approver_ids": ["bob_maintainer", "erin_dev"], "required_approvals": 2},
        )
        created = _offline_task(client, h["alice_dev"], "会被驳回")
        aid = created["approval"]["approval_id"]
        rej = client.post(
            f"/api/v1/approvals/{aid}/decide",
            headers=h["erin_dev"],
            json={"expected_version": 1, "decision": "REJECTED", "comment": "缺少边界测试"},
        )
        assert rej.status_code == 200, rej.text
        assert rej.json()["task"]["status"] == "CANCELLED"
        # 其他开发者既不是维护者也不在名单里，不能审
        other = _offline_task(client, h["erin_dev"], "erin 的任务")
        r = client.post(
            f"/api/v1/approvals/{other['approval']['approval_id']}/decide",
            headers=h["alice_dev"],
            json={"expected_version": 1, "decision": "APPROVED"},
        )
        assert r.status_code == 403
    finally:
        client.__exit__(None, None, None)


def test_maintainer_can_vote_when_existing_tests_change_under_a_named_rule() -> None:
    """目录规则只点名了开发者，补丁又改了已有测试：另要一位维护者批准，维护者必须投得了票，否则任务永远卡住。"""
    rules = [{"rule_id": "r1", "pattern": "tests/", "approver_ids": ["dan"], "required_approvals": 1}]
    roles = {"alice": "developer", "dan": "developer", "bob": "maintainer"}
    task = {"creator_id": "alice"}
    changed = {"proposer_id": "alice", "original_files": {"tests/test_a.py": "旧"}, "patched_files": {"tests/test_a.py": "新"}}
    assert approval_policy.can_review("bob", "maintainer", changed, task, rules, role_of=roles)[0]
    votes = [{"reviewer_id": "dan", "decision": "APPROVED"}, {"reviewer_id": "bob", "decision": "APPROVED"}]
    assert approval_policy.evaluate(changed, task=task, rules=rules, votes=votes, role_of=roles)["satisfied"]
    # 维护者的票只算进“改了已有测试”，不能代替点名的审批人
    assert not approval_policy.evaluate(changed, task=task, rules=rules, votes=votes[1:], role_of=roles)["satisfied"]
    # 没改已有测试时，规则照旧：不在名单里的维护者不能批
    added = {"proposer_id": "alice", "original_files": {"tests/test_b.py": None}, "patched_files": {"tests/test_b.py": "新"}}
    assert not approval_policy.can_review("bob", "maintainer", added, task, rules, role_of=roles)[0]
