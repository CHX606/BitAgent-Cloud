"""备份与恢复：真的删掉一切再恢复，核对数据、代码和正在做的任务都在。"""

from __future__ import annotations

from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import time
from typing import Any

import pytest

from bit_agent.cloud import backup
from bit_agent.cloud.db import MIGRATIONS, CloudStore
from bit_agent.cloud.maintenance import Maintenance
from bit_agent.cloud.scripted_model import ScriptedToolModel
from bit_agent.cloud.worktree import GitWorktreeManager
from test_agent_loop_and_budget import FIX, SUBMIT, _cfg, _setup
from tests.test_rbac_worktree_and_relay import _bootstrap, _login, _offline_task

PID = "proj_ag"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8", check=True).stdout.strip()


def _fresh(tmp_path: Path, name: str = "new") -> tuple[CloudStore, GitWorktreeManager]:
    return (
        CloudStore(database_url=f"sqlite:///{(tmp_path / f'{name}.db').as_posix()}"),
        GitWorktreeManager(workspace_root=tmp_path / f"{name}_ws"),
    )


def _dump(store: CloudStore) -> dict[str, list[str]]:
    """所有该恢复的表，去掉会因为换目录而变的路径。"""
    out = {}
    with store.session() as db:
        for t in ("users", "user_credentials", "project_members", "task_events", "patch_approvals", "notifications",
                  "project_audit_logs", "requirements", "review_comments", "project_secrets"):
            out[t] = sorted(json.dumps(r, ensure_ascii=False, sort_keys=True) for r in db.fetchall(f"SELECT * FROM {t}"))
    return out


async def test_everything_comes_back_on_a_new_machine(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    store.set_project_source_token(PID, "token-测试")
    waiting = orch.submit_task(project_id=PID, creator_id="alice", title="等审批 “中文”", goal="负数应截断为 0")
    await orch.execute_until_approval(waiting["task_id"], agent_config=_cfg(ScriptedToolModel([FIX, SUBMIT])))
    running = orch.submit_task(project_id=PID, creator_id="alice", title="正在跑", goal="另一个")
    store.transition_task(running["task_id"], "RUNNING", updates={"context_snapshot": {"draft": {"files": {"a.py": "x"}}}})

    res = backup.create(store, orch.worktrees, tmp_path / "bk")
    assert res["problems"] == [] and backup.verify(tmp_path / "bk" / res["name"])["schema_version"] == MIGRATIONS[-1][0]
    assert not list((tmp_path / "bk").glob(".partial-*"))
    before, head = _dump(store), orch.worktrees.get_branch_head(PID, "main")

    new, wts = _fresh(tmp_path)
    rep = backup.restore(tmp_path / "bk" / res["name"], new, wts)
    assert rep.projects == [PID] and rep.interrupted == [running["task_id"]] and rep.notes == []
    after = _dump(new)
    after["task_events"] = [e for e in after["task_events"] if '"actor_id": "restore"' not in e]
    assert after == before
    assert new.get_project_source_token(PID) == "token-测试"
    # 仓库放在新目录里，分支都在，工作区能用
    assert wts.get_branch_head(PID, "main") == head and (wts.base_repo_path(PID) / "src" / "calc.py").is_file()
    t = new.get_task(waiting["task_id"])
    assert t["status"] == "WAITING_APPROVAL" and Path(t["worktree_path"]).is_relative_to(wts.root)
    assert _git(Path(t["worktree_path"]), "branch", "--show-current") == f"agent/{waiting['task_id']}"
    # 正在跑的不会自己接着跑（演练时不能花钱），但草稿还在，发条消息就能继续
    r = new.get_task(running["task_id"])
    assert r["status"] == "FAILED" and "发一条消息" in r["error_message"] and r["context_snapshot"]["draft"]["files"]
    assert new.get_project(PID)["repo_path"] == str(wts.base_repo_path(PID))


def test_restored_system_really_works(tmp_path: Path) -> None:
    """恢复出来的系统：能登录，能批准恢复前等着审批的补丁，能新建任务。"""
    client, h = _bootstrap(tmp_path, "live.db", start_maintenance=False)
    try:
        t = _offline_task(client, h["alice_dev"], "恢复后再审批")
        res = backup.create(client.app.state.store, client.app.state.orchestrator.worktrees, tmp_path / "bk")
    finally:
        client.__exit__(None, None, None)
    new, wts = _fresh(tmp_path, "again")
    backup.restore(tmp_path / "bk" / res["name"], new, wts)
    new.close()

    from fastapi.testclient import TestClient

    from bit_agent.cloud.http_app import create_cloud_app

    app = create_cloud_app(database_url=f"sqlite:///{(tmp_path / 'again.db').as_posix()}", workspace_root=tmp_path / "again_ws",
                           warm_pool_size=0, demo_password="", start_maintenance=False)
    with TestClient(app) as c:
        assert c.get("/api/v1/auth/me", headers=h["bob_maintainer"]).status_code == 401  # 旧登录不能跟着复活
        bob, alice = _login(c, "bob_maintainer"), _login(c, "alice_dev")
        ap = t["approval"]
        r = c.post(f"/api/v1/approvals/{ap['approval_id']}/decide", headers=bob,
                   json={"expected_version": ap["version"], "decision": "APPROVED", "comment": "恢复后批准"})
        assert r.status_code == 200, r.text
        assert r.json()["task"]["status"] == "SUCCEEDED", r.json()["task"]["error_message"]
        r = c.post(f"/api/v1/tasks/{t['task']['task_id']}/merge", headers=bob, json={})
        assert r.status_code == 200 and r.json()["merge_report"]["merged"], r.text
        assert _offline_task(c, alice, "恢复后新建")["task"]["status"] == "WAITING_APPROVAL"


async def test_half_synced_task_is_synced_again(tmp_path: Path) -> None:
    """正在同步主干、还有冲突没解决的任务：恢复后工作区回到同样的状态。"""
    store, orch, _ = _setup(tmp_path)
    t = orch.submit_task(project_id=PID, creator_id="alice", title="同步中", goal="g")
    wt, repo = Path(t["worktree_path"]), orch.worktrees.base_repo_path(PID)
    (wt / "src/calc.py").write_text("mine\n", encoding="utf-8")
    orch.worktrees.commit_all_in_worktree(wt, author_name="alice", message="mine")
    (repo / "src/calc.py").write_text("theirs\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "theirs")
    assert orch.worktrees.merge_target_into_worktree(wt, "main") == ["src/calc.py"]

    res = backup.create(store, orch.worktrees, tmp_path / "bk")
    new, wts = _fresh(tmp_path)
    backup.restore(tmp_path / "bk" / res["name"], new, wts)
    assert wts.unresolved_files(new.get_task(t["task_id"])["worktree_path"]) == ["src/calc.py"]


def test_shallow_import_survives(tmp_path: Path) -> None:
    """导入远程仓库时只拉了最近一段历史：这种仓库也要能备份、能恢复、能继续提交。"""
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q", "-b", "main")
    for i in range(5):
        (src / "a.txt").write_text(str(i), encoding="utf-8")
        _git(src, "add", "-A")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", f"c{i}")
    store, wts = _fresh(tmp_path, "old")
    store.upsert_user("u", "u", "u")
    repo = wts.base_repo_path("shallow")
    subprocess.run(["git", "clone", "-q", "--depth", "2", src.as_uri(), str(repo)], check=True, capture_output=True)
    store.upsert_project(project_id="shallow", name="浅", repo_path=str(repo))
    res = backup.create(store, wts, tmp_path / "bk")
    assert res["problems"] == []
    new, wts2 = _fresh(tmp_path)
    backup.restore(tmp_path / "bk" / res["name"], new, wts2)
    r2 = wts2.base_repo_path("shallow")
    assert _git(r2, "rev-list", "--count", "main") == "2" and (r2 / "a.txt").read_text() == "4"
    lease = wts2.create_task_worktree("shallow", "task_x")
    (Path(lease.worktree_path) / "b.txt").write_text("新", encoding="utf-8")
    wts2.commit_all_in_worktree(lease.worktree_path, author_name="u", message="继续提交")
    assert _git(r2, "fsck", "--connectivity-only") == ""


def test_never_overwrites_existing_data(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    fp = tmp_path / "bk" / backup.create(store, orch.worktrees, tmp_path / "bk")["name"]
    with pytest.raises(backup.BackupError, match="已经有数据"):
        backup.restore(fp, store, orch.worktrees)
    new, _ = _fresh(tmp_path)
    with pytest.raises(backup.BackupError, match="已经有项目"):
        backup.restore(fp, new, orch.worktrees)
    assert not new.has_any_user()


def _tamper(src: Path, dst: Path, name: str, change: Any) -> None:
    with tarfile.open(src) as a, tarfile.open(dst, "w:gz") as b:
        for m in a.getmembers():
            data = a.extractfile(m).read()  # type: ignore[union-attr]
            if m.name == name:
                data = change(data)
                if data is None:
                    continue
            m.size = len(data)
            b.addfile(m, io.BytesIO(data))


def test_damaged_files_are_refused_and_nothing_is_left_behind(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    fp = tmp_path / "bk" / backup.create(store, orch.worktrees, tmp_path / "bk")["name"]
    raw, bad = fp.read_bytes(), tmp_path / "bad.tar.gz"
    new, wts = _fresh(tmp_path)
    cut = lambda: bad.write_bytes(raw[: len(raw) // 2])  # noqa: E731
    swap = lambda: _tamper(fp, bad, "db/users.jsonl", lambda d: d.replace(b"alice", b"mallo"))  # noqa: E731
    lose = lambda: _tamper(fp, bad, "db/users.jsonl", lambda d: None)  # noqa: E731
    junk = lambda: bad.write_bytes(b"not a backup")  # noqa: E731
    for make in (cut, swap, lose, junk):
        make()
        with pytest.raises(backup.BackupError):
            backup.restore(bad, new, wts)
    future = lambda d: d.replace(f'"schema_version": {MIGRATIONS[-1][0]}'.encode(), b'"schema_version": 999')  # noqa: E731
    _tamper(fp, bad, "manifest.json", future)
    with pytest.raises(backup.BackupError, match="请先升级"):
        backup.restore(bad, new, wts)
    assert not new.has_any_user() and not wts.base_repo_path(PID).exists()


def test_failure_half_way_cleans_up_and_can_be_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, orch, _ = _setup(tmp_path)
    fp = tmp_path / "bk" / backup.create(store, orch.worktrees, tmp_path / "bk")["name"]
    new, wts = _fresh(tmp_path)
    real = backup._insert_table

    def broken(s: Any, db: Any, table: str, *a: Any) -> int:
        if table == "users":
            raise RuntimeError("磁盘满了")
        return real(s, db, table, *a)

    monkeypatch.setattr(backup, "_insert_table", broken)
    with pytest.raises(backup.BackupError, match="磁盘满了"):
        backup.restore(fp, new, wts)
    assert not new.has_any_user() and not new.list_all_projects() and not wts.base_repo_path(PID).exists()
    monkeypatch.setattr(backup, "_insert_table", real)
    assert backup.restore(fp, new, wts).projects == [PID]


def test_old_backup_gets_the_missing_upgrades(tmp_path: Path) -> None:
    """旧版本的备份没有“负责人”这一列：恢复后要按发起人补上，和原地升级的结果一样。"""
    store, orch, _ = _setup(tmp_path)
    t = orch.submit_task(project_id=PID, creator_id="alice", title="老任务", goal="g")
    fp = tmp_path / "bk" / backup.create(store, orch.worktrees, tmp_path / "bk")["name"]
    work, old = tmp_path / "old", tmp_path / "old.tar.gz"
    with tarfile.open(fp) as tar:
        tar.extractall(work, filter="data")
    lines = [json.loads(x) for x in (work / "db/agent_tasks.jsonl").read_text().splitlines()]
    keep = [i for i, c in enumerate(lines[0]) if c not in {"assignee_id", "started_by", "past_doers", "requirement_id", "priority", "kind"}]
    (work / "db/agent_tasks.jsonl").write_bytes(b"".join(json.dumps([r[i] for i in keep]).encode() + b"\n" for r in lines))
    m = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
    m["schema_version"] = 8
    for gone in ("bugs", "requirements", "task_deps", "task_plans", "review_comments", "requirement_comments"):
        m["tables"].pop(gone)
        m["files"].pop(f"db/{gone}.jsonl")
        (work / f"db/{gone}.jsonl").unlink()
    with (work / "db/agent_tasks.jsonl").open("rb") as fh:
        m["files"]["db/agent_tasks.jsonl"] = backup._sha256(fh)
    (work / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    with tarfile.open(old, "w:gz") as tar:
        tar.add(work / "manifest.json", "manifest.json")
        for rel in m["files"]:
            tar.add(work / rel, rel)
    new, wts = _fresh(tmp_path)
    backup.restore(old, new, wts)
    got = new.get_task(t["task_id"])
    assert got["assignee_id"] == got["started_by"] == "alice" and int(got["priority"]) == 2


def test_one_broken_repo_does_not_lose_the_rest(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    store.upsert_project(project_id="gone", name="仓库没了", repo_path="x")
    store.set_user_admin("bob", True)
    m = Maintenance(store, orch)
    object.__setattr__(m, "backup_cfg", backup.BackupConfig(dir=tmp_path / "bk", keep=1))
    for _ in range(3):
        res = m.backup()
        assert res and "gone" in res["problems"][0]
    assert len(backup.list_backups(tmp_path / "bk")) == 3  # 不完整的不算数，不会因此删掉以前的
    told = store.list_notifications("bob")
    assert told[0]["kind"] == "platform" and "gone" in told[0]["body"]
    assert not [n for n in store.list_notifications("alice") if n["kind"] == "platform"]
    new, wts = _fresh(tmp_path)
    rep = backup.restore(tmp_path / "bk" / res["name"], new, wts)
    assert rep.projects == [PID] and "gone" in rep.notes[0]


def test_schedule_and_keep(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    d = tmp_path / "bk"
    cfg = backup.BackupConfig(dir=d, keep=2, hour=3)
    now = datetime.now().astimezone()
    assert backup.is_due(cfg) and not backup.is_due(backup.BackupConfig(dir=None))
    names = []
    for i in range(4):
        names.append(backup.create(store, orch.worktrees, d, keep=2)["name"])
        os.utime(d / names[-1], (time.time() - 100 + i, time.time() - 100 + i))
    (d / "我自己放的.tar.gz").write_bytes(b"x")
    backup.create(store, orch.worktrees, d, keep=2)
    left = [b["name"] for b in backup.list_backups(d)]
    assert len(left) == 2 and names[0] not in left and (d / "我自己放的.tar.gz").exists()
    assert not backup.is_due(cfg, now + timedelta(minutes=1)) or now.hour == 2
    assert backup.is_due(cfg, now + timedelta(days=1, hours=1))


def test_many_backends_make_one_backup_a_day(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    backends = [Maintenance(store, orch) for _ in range(3)]
    for m in backends:
        m.backup_tick(0.0, {})
        m.backup_tick(0.0, {})
    items = backup.list_backups(orch.worktrees.root / "backups")
    assert len(items) == 1
    assert [e["kind"] for e in store.list_security_events(kinds=["backup.created", "backup.failed"])] == ["backup.created"]
    # 失败后不会每 5 分钟重来一遍，占着磁盘
    (orch.worktrees.root / "backups" / items[0]["name"]).unlink()
    backends[0].backup_tick(0.0, {})
    assert backup.list_backups(orch.worktrees.root / "backups") == []


def test_admin_page_and_permissions(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "bkapi.db", start_maintenance=False)
    url = "/api/v1/admin/backups"
    try:
        assert client.get(url, headers=h["bob_maintainer"]).status_code == 403
        assert client.post(url, headers=h["bob_maintainer"]).status_code == 403
        carol = h["carol_owner"]
        s = client.get(url, headers=carol).json()
        assert s["enabled"] and s["items"] == [] and s["keep"] == 14
        assert client.post(url, headers=carol).json()["running"] is True
        for _ in range(100):
            s = client.get(url, headers=carol).json()
            if s["items"] and not s["running"]:
                break
            time.sleep(0.1)
        assert len(s["items"]) == 1 and s["error"] == "" and s["same_disk"] is True
        backup.verify(Path(s["dir"]) / s["items"][0]["name"])
    finally:
        client.__exit__(None, None, None)


def test_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store, orch, _ = _setup(tmp_path)
    db, ws, d = f"sqlite:///{(tmp_path / 'agent.db').as_posix()}", str(orch.worktrees.root), str(tmp_path / "bk")
    assert backup.main(["create", "--database-url", db, "--workspace-root", ws, "--dir", d]) == 0
    fp = next((tmp_path / "bk").glob("*.tar.gz"))
    assert backup.main(["verify", str(fp)]) == 0 and "完好" in capsys.readouterr().out
    target = ["--database-url", f"sqlite:///{(tmp_path / 'cli.db').as_posix()}", "--workspace-root", str(tmp_path / "cli_ws")]
    assert backup.main(["restore", str(fp), *target]) == 0
    assert backup.main(["restore", str(fp), *target]) == 2  # 第二次：里面已经有数据了
    assert "已经有数据" in capsys.readouterr().err
    assert store.has_any_user()
