"""TestPilot 实战找出来的问题：超大整数、凑不齐票的审批规则、并发撤回、催办时长。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bit_agent.cloud.db import InvalidTaskStateTransitionError
from bit_agent.cloud.nudges import _waited
from tests.test_assignment import _dispatch
from tests.test_rbac_worktree_and_relay import _bootstrap

HUGE = 10**30


def test_huge_numbers_are_rejected_not_crashing(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "huge.db")
    try:
        bob = h["bob_maintainer"]
        tid = _dispatch(client, bob, "alice_dev").json()["task"]["task_id"]
        assert client.get(f"/api/v1/tasks/{tid}/events", params={"after_seq": HUGE}, headers=bob).status_code == 422
        # 断线重连带来的坏游标不能让事件流崩掉
        for last in (str(HUGE), "9" * 19):
            r = client.get(f"/api/v1/tasks/{tid}/stream", headers={**bob, "Last-Event-ID": last})
            assert r.status_code == 200 and "event: end" in r.text

        r = client.post("/api/v1/projects/proj_relay/requirements", headers=bob, json={"title": "支持优惠券", "body": "下单时可以用优惠券"})
        assert r.status_code == 200, r.text
        rid = r.json()["requirement"]["requirement_id"]
        r = client.patch(f"/api/v1/requirements/{rid}", headers=bob, json={"title": "改名", "body": "下单时可以用优惠券", "expected_version": HUGE})
        assert r.status_code == 422
    finally:
        client.__exit__(None, None, None)


def test_rule_cannot_need_more_votes_than_distinct_approvers(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "dup.db")
    try:
        url = "/api/v1/projects/proj_relay/approval-rules"
        rule = {"pattern": "src/", "approver_ids": ["bob_maintainer", "bob_maintainer"], "required_approvals": 2}
        assert client.post(url, headers=h["carol_owner"], json=rule).status_code == 400
        r = client.post(url, headers=h["carol_owner"], json={**rule, "required_approvals": 1})
        assert r.status_code == 200 and r.json()["rule"]["approver_ids"] == ["bob_maintainer"]
    finally:
        client.__exit__(None, None, None)


def test_only_one_concurrent_withdraw_wins(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "withdraw.db")
    try:
        bob, store = h["bob_maintainer"], client.app.state.orchestrator.store
        tid = _dispatch(client, bob, "alice_dev").json()["task"]["task_id"]
        before = store.get_task(tid)["version"]
        with ThreadPoolExecutor(6) as pool:
            codes = list(pool.map(lambda _: client.post(f"/api/v1/tasks/{tid}/cancel", headers=bob, json={}).status_code, range(6)))
        assert sorted(codes) == [200] + [400] * 5
        assert store.get_task(tid)["version"] == before + 1

        # 检查时还是待开始、动手时已经变了：不能照旧撤回
        with pytest.raises(InvalidTaskStateTransitionError, match="刷新"):
            store.transition_task(tid, "CANCELLED", from_status="ASSIGNED")
        assert store.get_task(tid)["version"] == before + 1
    finally:
        client.__exit__(None, None, None)


@pytest.mark.parametrize(("minutes", "text"), [
    (0, "不到 1 分钟"), (5, "5 分钟"), (59, "59 分钟"), (60, "1 小时"), (60 * 24 - 1, "23 小时"), (60 * 50, "2 天"),
])
def test_waited_is_not_rounded_up_to_an_hour(minutes: int, text: str) -> None:
    now = datetime(2026, 12, 22, tzinfo=UTC)
    assert _waited((now - timedelta(minutes=minutes)).isoformat(), now) == text
