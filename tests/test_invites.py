"""邀请链接：同事自己注册加入；失效的、用完的、被作废的都进不来。另外确认示例项目真的能用。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from typing import Any

from fastapi.testclient import TestClient
import pytest

from bit_agent.cloud import example_project, invites
from tests.test_first_run import PW, _app


def _h(c: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": c.cookies.get("ba_csrf") or ""}


@pytest.fixture()
def owner(tmp_path: Path) -> Any:
    c = _app(tmp_path)
    c.post("/api/v1/auth/setup", json={"username": "boss", "display_name": "王磊", "password": PW})
    assert c.post("/api/v1/projects", headers=_h(c), json={"project_id": "pay", "name": "支付"}).status_code == 200
    yield c
    c.__exit__(None, None, None)


def _guest(owner: TestClient) -> TestClient:
    return TestClient(owner.app)  # 另一个浏览器


def _invite(c: TestClient, **kw: Any) -> dict[str, Any]:
    r = c.post("/api/v1/projects/pay/invites", headers=_h(c), json=kw)
    assert r.status_code == 200, r.text
    return r.json()


def _register(c: TestClient, token: str, username: str = "lina", **kw: Any) -> Any:
    return c.post("/api/v1/invites/register", json={"token": token, "username": username, "display_name": "李娜", "password": "lina-pass-1", **kw})


def test_colleague_signs_up_and_lands_in_the_project(owner: TestClient) -> None:
    inv = _invite(owner, role="developer", days=7)
    g = _guest(owner)
    info = g.post("/api/v1/invites/look", json={"token": inv["token"]}).json()
    assert (info["project_name"], info["inviter"], info["role"]) == ("支付", "王磊", "developer") and "token_hash" not in info
    r = _register(g, inv["token"])
    assert r.status_code == 200, r.text
    assert r.json()["project_id"] == "pay" and r.json()["user"]["is_admin"] is False
    # 已经登录好了，直接能看项目，教程从头开始
    me = g.get("/api/v1/auth/me").json()
    assert [(p["project_id"], p["role"]) for p in me["projects"]] == [("pay", "developer")] and me["user"]["guide"]["done"] == []
    assert g.get("/api/v1/overview", params={"project_id": "pay"}).status_code == 200
    # 发链接的人知道谁来了，操作记录里也有
    assert owner.get("/api/v1/notifications").json()["items"][0]["title"] == "李娜 通过邀请链接加入了 支付"
    log = owner.get("/api/v1/projects/pay/audit").json()["items"]
    assert [a["action"] for a in log][:2] == ["invite_join", "invite_create"]
    assert owner.get("/api/v1/projects/pay/invites").json()["items"][0]["uses"] == 1


def test_token_is_never_stored_or_listed(owner: TestClient) -> None:
    inv = _invite(owner)
    assert "token" not in owner.get("/api/v1/projects/pay/invites").json()["items"][0]
    with owner.app.state.store.session() as db:
        assert inv["token"] not in str(db.fetchall("SELECT * FROM project_invites")) + str(db.fetchall("SELECT * FROM project_audit_logs"))


def test_existing_account_joins_without_losing_its_role(owner: TestClient) -> None:
    inv = _invite(owner, role="viewer")
    g = _guest(owner)
    assert g.post("/api/v1/invites/join", json={"token": inv["token"]}).status_code == 401
    # 所有者自己点了只读的链接：角色不变，也不占次数
    r = owner.post("/api/v1/invites/join", headers=_h(owner), json={"token": inv["token"]})
    assert r.json() == {"project_id": "pay", "joined": False}
    assert owner.get("/api/v1/auth/me").json()["projects"][0]["role"] == "owner"
    assert owner.get("/api/v1/projects/pay/invites").json()["items"][0]["uses"] == 0
    # 已有账号、还不在项目里的人
    owner.post("/api/v1/projects", headers=_h(owner), json={"project_id": "other", "name": "别的"})
    owner.post("/api/v1/projects/other/members", headers=_h(owner), json={"username": "zhou", "display_name": "周", "role": "developer", "initial_password": "zhou-pass-1"})
    assert g.post("/api/v1/auth/login", json={"username": "zhou", "password": "zhou-pass-1"}).status_code == 200
    assert g.post("/api/v1/invites/join", json={"token": inv["token"]}).status_code == 403  # 没带防伪头，别的网站诱导不了
    assert g.post("/api/v1/invites/join", headers=_h(g), json={"token": inv["token"]}).json()["joined"] is True
    assert {p["project_id"]: p["role"] for p in g.get("/api/v1/auth/me").json()["projects"]} == {"other": "developer", "pay": "viewer"}


def test_dead_links_do_not_work_and_say_nothing(owner: TestClient) -> None:
    store = owner.app.state.store
    g = _guest(owner)

    def dead(token: str) -> None:
        for r in (g.post("/api/v1/invites/look", json={"token": token}), _register(g, token)):
            assert r.status_code == 410 and "支付" not in r.text, r.text
        assert store.get_user("lina") is None

    dead("not-a-real-token-at-all")
    inv = _invite(owner)
    assert owner.delete(f"/api/v1/projects/pay/invites/{inv['invite_id']}", headers=_h(owner)).json()["items"] == []
    dead(inv["token"])
    old = _invite(owner)
    with store.session() as db:
        db.execute("UPDATE project_invites SET expires_at = '2020-01-01T00:00:00+00:00' WHERE invite_id = ?", (old["invite_id"],))
    dead(old["token"])
    # 发链接的人被降级、项目归档：链接跟着失效，恢复后又能用
    inv = _invite(owner)
    store.set_project_member("pay", "boss", "developer")
    dead(inv["token"])
    store.set_project_member("pay", "boss", "owner")
    owner.post("/api/v1/admin/projects/pay/archive", headers=_h(owner))
    dead(inv["token"])


def test_one_person_link_lets_only_one_in(owner: TestClient) -> None:
    store = owner.app.state.store
    token = _invite(owner, max_uses=1)["token"]

    def go(i: int) -> str:
        try:
            return invites.register(store, token, username=f"user{i}", display_name=f"人{i}", password_hash="x")["user_id"]
        except invites.InviteError as exc:
            return str(exc.status)

    with ThreadPoolExecutor(8) as ex:
        got = list(ex.map(go, range(8)))
    assert sorted(got)[:7] == ["410"] * 7
    # 没抢到的人不会留下一个进不了任何项目的账号
    assert sum(store.get_user(f"user{i}") is not None for i in range(8)) == 1


def test_cannot_take_over_someone_elses_account(owner: TestClient) -> None:
    token = _invite(owner)["token"]
    g = _guest(owner)
    for name in ("boss", "BOSS"):
        r = _register(g, token, name)
        assert r.status_code == 409 and "已经有账号" in r.json()["detail"]
    assert owner.post("/api/v1/auth/login", json={"username": "boss", "password": PW}).status_code == 200  # 密码没被改
    for bad in ({"username": "有 空格"}, {"password": "short"}, {"display_name": ""}):
        assert _register(g, token, **bad).status_code == 422


def test_only_owners_make_links_and_never_for_owners(owner: TestClient) -> None:
    g = _guest(owner)
    assert _register(g, _invite(owner, role="maintainer")["token"]).status_code == 200
    assert g.post("/api/v1/projects/pay/invites", headers=_h(g), json={}).status_code == 403
    assert g.get("/api/v1/projects/pay/invites").status_code == 403
    assert owner.post("/api/v1/projects/pay/invites", headers=_h(owner), json={"role": "owner"}).status_code == 422


def test_example_project_has_a_real_bug_its_tests_miss(owner: TestClient, tmp_path: Path) -> None:
    r = owner.post("/api/v1/projects/example", headers=_h(owner))
    assert r.status_code == 200 and r.json()["project"]["project_id"] == "example" and r.json()["first_task"]["goal"]
    assert owner.post("/api/v1/projects/example", headers=_h(owner)).json()["project"]["project_id"] == "example-2"
    g = _guest(owner)
    _register(g, _invite(owner)["token"])
    assert g.post("/api/v1/projects/example", headers=_h(g)).status_code == 403
    root = Path(r.json()["project"]["repo_path"])
    run = lambda *a: subprocess.run([sys.executable, *a], cwd=root, capture_output=True, text=True, encoding="utf-8")  # noqa: E731
    tests = run("-m", "pytest", "-q", "-p", "no:cacheprovider")
    assert tests.returncode == 0 and "4 passed" in tests.stdout, tests.stdout
    assert run("-c", "from shop.pricing import payable; print(payable([(100_00, 1)]))").stdout.strip() == "10000"  # 应该是 8000
    assert "正好 100 元也减" in example_project.FILES["README.md"]
