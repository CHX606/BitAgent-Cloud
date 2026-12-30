"""后台维护：任务续租与接管、过期数据清理。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from bit_agent.cloud.http_app import create_cloud_app
from tests.test_rbac_worktree_and_relay import _bootstrap

OLD = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()


def _running_task(client, title: str) -> str:
    orch = client.app.state.orchestrator
    store = client.app.state.store
    task = orch.submit_task(project_id="proj_relay", creator_id="alice_dev", title=title, goal="g")
    store.transition_task(task["task_id"], "RUNNING", actor_id="test")
    return task["task_id"]


def _set_lease(store, task_id: str, runner: str, heartbeat: str) -> None:
    with store.session() as db:
        db.execute("UPDATE agent_tasks SET runner_id = ?, heartbeat_at = ? WHERE task_id = ?", (runner, heartbeat, task_id))


def test_tasks_on_a_dead_backend_are_taken_over(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "lease.db", start_maintenance=False)
    try:
        store, orch = client.app.state.store, client.app.state.orchestrator
        client.post("/api/v1/notifications/read", headers=h["alice_dev"], json={})

        orch.loop = None  # 不自动接着做，走人工这条路（自动的见 test_takeover.py）
        dead = _running_task(client, "挂掉的机器上的任务")
        _set_lease(store, dead, "dead-host:1:aa", OLD)
        alive = _running_task(client, "别的机器正在跑")
        _set_lease(store, alive, "other-host:2:bb", datetime.now(UTC).isoformat())

        assert orch.reap_stale() == [dead]
        t = store.get_task(dead)
        assert t["status"] == "FAILED" and "执行中断" in t["error_message"]
        assert store.get_task(alive)["status"] == "RUNNING"
        assert orch.reap_stale() == []  # 不会重复处理

        # 发起人收到提醒；给中断的任务发消息 = 让 Agent 接着做
        items = client.get("/api/v1/notifications", headers=h["alice_dev"]).json()["items"]
        assert items[0]["kind"] == "interrupted" and items[0]["task_id"] == dead
        assert orch.post_user_message(dead, author_id="alice_dev", content="接着做")["mode"] == "revise"
        # 别的后端正在跑的任务：消息作为插话交给那边的 Agent，不会另起一份
        assert orch.post_user_message(alive, author_id="alice_dev", content="注意边界")["mode"] == "steer"
    finally:
        client.__exit__(None, None, None)


def test_heartbeat_keeps_lease_and_two_backends_agree(tmp_path: Path) -> None:
    client, _ = _bootstrap(tmp_path, "lease2.db", start_maintenance=False)
    try:
        store, a = client.app.state.store, client.app.state.orchestrator
        b_app = create_cloud_app(
            database_url=f"sqlite:///{(tmp_path / 'lease2.db').as_posix()}",
            workspace_root=tmp_path / "ws_b",
            warm_pool_size=0,
            auto_start_sandbox_pool=False,
            demo_password="",
            start_mail_worker=False,
        )
        b = b_app.state.orchestrator
        assert a.runner_id != b.runner_id

        tid = _running_task(client, "A 在跑")
        a.claim(tid)
        assert a.heartbeat() == 1
        assert b.reap_stale() == []  # A 心跳新鲜，B 不动它

        # A 挂了：心跳停在很久以前 → B 接管并标记中断；A 恢复后续租失败，不会再当成自己的
        _set_lease(store, tid, a.runner_id, OLD)
        assert b.reap_stale() == [tid]
        assert a.heartbeat() == 0 and tid not in a.leased
        assert store.get_task(tid)["status"] == "FAILED"
    finally:
        client.__exit__(None, None, None)


def test_purge_removes_only_expired_rows(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "purge.db", start_maintenance=False)
    try:
        store = client.app.state.store
        now = datetime.now(UTC).isoformat()
        very_old = (datetime.now(UTC) - timedelta(days=400)).isoformat()
        store.record_security_event("login", username="fresh")
        with store.session() as db:
            db.execute(
                "INSERT INTO security_events(event_id, created_at, kind, outcome) VALUES ('se_old', ?, 'login', 'ok')",
                (very_old,),
            )
            db.execute(
                "INSERT INTO notifications(notification_id, user_id, project_id, kind, title, created_at, read_at) "
                "VALUES ('nt_old_read', 'alice_dev', 'proj_relay', 'vote', 'old', ?, ?)",
                (very_old, very_old),
            )
            db.execute(
                "INSERT INTO notifications(notification_id, user_id, project_id, kind, title, created_at, read_at) "
                "VALUES ('nt_old_unread', 'alice_dev', 'proj_relay', 'vote', 'old', ?, NULL)",
                (very_old,),
            )
            db.execute(
                "INSERT INTO email_outbox(outbox_id, user_id, to_addr, kind, subject, status, next_attempt_at, created_at) "
                "VALUES ('em_old', 'alice_dev', 'a@x.com', 'vote', 's', 'sent', ?, ?)",
                (very_old, very_old),
            )
            db.execute(
                "INSERT INTO auth_sessions(token_hash, user_id, created_at, expires_at, revoked) VALUES ('h_old', 'alice_dev', ?, ?, 0)",
                (very_old, very_old),
            )
        counts = client.app.state.maintenance.purge()
        assert counts["security_events"] == 1 and counts["notifications"] == 1
        assert counts["email_outbox"] == 1 and counts["auth_sessions"] >= 1
        with store.session() as db:
            left = {r["notification_id"] for r in db.fetchall("SELECT notification_id FROM notifications")}
        assert "nt_old_unread" in left and "nt_old_read" not in left  # 没读过的不删
        logins = store.list_security_events(kinds=["login"], limit=500)
        assert "se_old" not in {e["event_id"] for e in logins} and any(e["username"] == "fresh" for e in logins)
        # 清理本身也记一笔
        assert store.list_security_events(kinds=["maintenance.purge"])[0]["detail"]["security_events"] == 1
        # 正常登录不受影响
        assert client.get("/api/v1/auth/me", headers=h["carol_owner"]).status_code == 200
        assert now
    finally:
        client.__exit__(None, None, None)


def test_slow_webhooks_never_block_the_heartbeat() -> None:
    """群机器人很慢时，心跳照样按时跑（否则别的后端会误判任务中断）。"""
    import threading
    import time as _time

    from bit_agent.cloud.maintenance import Maintenance

    release = threading.Event()
    beats: list[float] = []

    class SlowHooks:
        def process_once(self) -> int:
            release.wait(5)
            return 0

    class Orch:
        def heartbeat(self) -> int:
            beats.append(_time.monotonic())
            return 0

        def reap_stale(self) -> list[str]:
            raise RuntimeError("数据库暂时连不上")  # 接管出错也不能影响心跳

    m = Maintenance(object(), Orch(), heartbeat_every=0.0, webhooks=SlowHooks())
    m.start()
    try:
        deadline = _time.monotonic() + 3
        while len(beats) < 1 and _time.monotonic() < deadline:
            _time.sleep(0.05)
        assert beats, "群提醒卡住时心跳没跑"
    finally:
        release.set()
        m.stop()


def test_hot_indexes_exist(tmp_path: Path) -> None:
    from bit_agent.cloud.db import HOT_INDEXES

    client, _ = _bootstrap(tmp_path, "idx.db", start_maintenance=False)
    try:
        store = client.app.state.store
        assert store.schema_version() >= 5
        with store.session() as db:
            names = {r["name"] for r in db.fetchall(
                "SELECT indexname AS name FROM pg_indexes WHERE schemaname = current_schema()" if store.is_postgres
                else "SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert {n for n, _ in HOT_INDEXES} <= names
        if store.is_postgres:
            return  # 表还是空的，PostgreSQL 会直接全表扫，看不出用没用索引
        with store.session() as db:
            plan = " ".join(str(dict(r)) for r in db.fetchall(
                "EXPLAIN QUERY PLAN SELECT * FROM notifications WHERE user_id = ? AND read_at IS NULL", ("x",)))
        assert "idx_notifications_user" in plan
    finally:
        client.__exit__(None, None, None)
