"""逐行评审意见：谁能写、只能写在补丁里真实存在的行上、旧版本不能再加、已解决与删除。"""

from __future__ import annotations

import difflib
from pathlib import Path
from typing import Any

from bit_agent.cloud.review import add_comment, diff_lines, StaleApprovalError
from tests.test_rbac_worktree_and_relay import _bootstrap, _offline_task

import pytest


def _diff(old: str, new: str) -> str:
    return "".join(difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True), "a/x", "b/x"))


def test_diff_lines_match_displayed_numbers() -> None:
    old = "a\n-- 旧注释\nc\nd\n"
    new = "a\n++ 新注释\nc\nd\ne\n"
    got = diff_lines(_diff(old, new))
    # 删掉的 SQL 注释在补丁里是“--- 旧注释”，不能当成文件头跳过，否则后面行号全错
    assert got["old", 2] == "-- 旧注释" and got["new", 2] == "++ 新注释"
    assert got["new", 1] == "a" and got["new", 3] == "c" and got["new", 5] == "e"
    assert ("old", 1) not in got and ("new", 6) not in got
    far = diff_lines("--- a/x\n+++ b/x\n@@ -10,2 +12,3 @@ def f():\n x\n+y\n z\n\\ No newline at end of file\n")
    assert far == {("new", 12): "x", ("new", 13): "y", ("new", 14): "z"}
    assert diff_lines("") == {}


def _post(client: Any, headers: dict[str, str], aid: str, **over: Any) -> Any:
    return client.post(f"/api/v1/approvals/{aid}/comments", headers=headers,
                       json={"path": "src/calc.py", "line": 2, "side": "new", "body": "负数要不要报错？", **over})


def test_who_can_comment_and_what_is_stored(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "rc.db")
    try:
        made = _offline_task(client, h["alice_dev"], "修复负数截断函数")
        tid, aid = made["task"]["task_id"], made["approval"]["approval_id"]
        url = f"/api/v1/tasks/{tid}/review-comments"

        # 维护者、负责人能写；别的开发者、只读成员、没登录的人不行
        r = _post(client, h["bob_maintainer"], aid, line_text="伪造的代码")
        assert r.status_code == 200, r.text
        first = r.json()
        assert first["line_text"] == "    return max(0.0, val)"  # 后端自己取，不信前端
        assert (first["author_id"], first["task_id"], first["approval_id"]) == ("bob_maintainer", tid, aid)
        old = _post(client, h["alice_dev"], aid, side="old", body="这行删掉了").json()
        assert old["line_text"] == "    return val"
        assert _post(client, h["alice_dev"], aid, line=1).json()["line_text"].startswith("def clamp")  # 没改的行
        assert _post(client, h["erin_dev"], aid).status_code == 403
        assert _post(client, h["dave_viewer"], aid).status_code == 403
        assert _post(client, {}, aid).status_code == 401
        assert _post(client, h["bob_maintainer"], "appr_nope").status_code == 404

        # 对不上的位置、空意见
        assert _post(client, h["bob_maintainer"], aid, path="src/other.py").status_code == 400
        assert _post(client, h["bob_maintainer"], aid, line=99).status_code == 400
        assert _post(client, h["bob_maintainer"], aid, side="old", line=1).status_code == 400  # 没改的行按新行号算
        assert _post(client, h["bob_maintainer"], aid, body="   ").status_code == 400
        assert _post(client, h["bob_maintainer"], aid, body="长" * 1001).status_code == 422

        # 成员都能看，能不能写由后端说
        seen = client.get(url, headers=h["dave_viewer"]).json()
        assert len(seen["items"]) == 3 and seen["can_write"] is False
        assert client.get(url, headers=h["bob_maintainer"]).json()["can_write"] is True
        assert client.get(url, headers=h["alice_dev"]).json()["can_write"] is True
        client.app.state.store.remove_project_member("proj_relay", "erin_dev")
        assert client.get(url, headers=h["erin_dev"]).status_code == 403

        # 已解决：能写的人都可以标，重复标不改第一次的人；取消也行
        one = f"/api/v1/review-comments/{first['comment_id']}"
        assert client.post(f"{one}/resolve", headers=h["dave_viewer"], json={"resolved": True}).status_code == 403
        assert client.post(f"{one}/resolve", headers=h["alice_dev"], json={"resolved": True}).json()["resolved_by"] == "alice_dev"
        assert client.post(f"{one}/resolve", headers=h["bob_maintainer"], json={"resolved": True}).json()["resolved_by"] == "alice_dev"
        assert client.delete(one, headers=h["bob_maintainer"]).status_code == 400  # 已解决的不能删
        assert client.post(f"{one}/resolve", headers=h["bob_maintainer"], json={"resolved": False}).json()["resolved_at"] == ""
        # 删除：只有作者
        assert client.delete(one, headers=h["alice_dev"]).status_code == 403
        assert client.delete(one, headers=h["bob_maintainer"]).status_code == 200
        assert client.delete(one, headers=h["bob_maintainer"]).status_code == 404

        # 归档后只能看
        client.app.state.store.set_project_archived("proj_relay", True)
        assert _post(client, h["bob_maintainer"], aid).status_code == 403
        assert client.get(url, headers=h["bob_maintainer"]).json()["can_write"] is False
    finally:
        client.__exit__(None, None, None)


def test_only_latest_pending_version_takes_comments(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "rc2.db")
    try:
        store = client.app.state.store
        made = _offline_task(client, h["alice_dev"], "修复负数截断函数")
        tid, aid = made["task"]["task_id"], made["approval"]["approval_id"]
        assert _post(client, h["bob_maintainer"], aid).status_code == 200
        v1 = store.get_patch_approval(aid)

        store.supersede_pending_approvals(tid, actor_id="bob_maintainer")
        # 手里拿着作废前读到的补丁去写，也会被数据库里的条件拦下
        with pytest.raises(StaleApprovalError):
            add_comment(store, v1, author_id="bob_maintainer", path="src/calc.py", line=2, side="new", body="晚了一步")
        assert _post(client, h["bob_maintainer"], aid).status_code == 409

        v2 = store.create_patch_approval({**v1, "approval_id": "appr_v2"})
        assert _post(client, h["bob_maintainer"], v2["approval_id"], body="第二版的意见").status_code == 200
        items = client.get(f"/api/v1/tasks/{tid}/review-comments", headers=h["alice_dev"]).json()["items"]
        assert [i["approval_id"] for i in items] == [aid, "appr_v2"]  # 旧版本的意见还在
        # 旧版本的意见仍然可以标记已解决
        r = client.post(f"/api/v1/review-comments/{items[0]['comment_id']}/resolve", headers=h["bob_maintainer"], json={"resolved": True})
        assert r.status_code == 200 and r.json()["resolved_at"]
    finally:
        client.__exit__(None, None, None)
