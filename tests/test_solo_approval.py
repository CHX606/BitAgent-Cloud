"""一个人的项目：除了发起人没人能审批时，发起人可以自己批准，否则任务永远卡在审批。"""

from bit_agent.cloud import approval_policy

APPROVAL = {"proposer_id": "agent", "patched_files": {"src/app.py": ""}}
TASK = {"creator_id": "owner"}


def test_solo_owner_can_approve_own_task() -> None:
    role_of = {"owner": "owner"}
    ok, reason = approval_policy.can_review("owner", "owner", APPROVAL, TASK, [], role_of=role_of)
    assert ok, reason
    review = approval_policy.evaluate(
        APPROVAL, task=TASK, rules=[], role_of=role_of,
        votes=[{"reviewer_id": "owner", "decision": "APPROVED"}],
    )
    assert review["satisfied"] and review["requirements"][0]["self_approval"]


def test_self_approval_still_forbidden_when_others_can_review() -> None:
    role_of = {"owner": "owner", "mia": "maintainer"}
    ok, reason = approval_policy.can_review("owner", "owner", APPROVAL, TASK, [], role_of=role_of)
    assert not ok and "自己" in reason
    review = approval_policy.evaluate(
        APPROVAL, task=TASK, rules=[], role_of=role_of,
        votes=[{"reviewer_id": "owner", "decision": "APPROVED"}],
    )
    assert not review["satisfied"]


def test_without_member_roles_self_approval_is_forbidden() -> None:
    ok, _ = approval_policy.can_review("owner", "owner", APPROVAL, TASK, [])
    assert not ok


def test_developer_alone_cannot_self_approve() -> None:
    """发起人自己没有审批权限（开发者）时，单人例外也不放行，规则标成无法满足。"""
    role_of = {"dev": "developer"}
    task = {"creator_id": "dev"}
    ok, _ = approval_policy.can_review("dev", "developer", APPROVAL, task, [], role_of=role_of)
    assert not ok
    review = approval_policy.evaluate(APPROVAL, task=task, rules=[], role_of=role_of, votes=[])
    assert review["requirements"][0]["unreachable"]
