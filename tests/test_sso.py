"""公司统一登录（OIDC）：用本机模拟的登录服务走完整流程。"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import httpx
import jwt
import pytest

from bit_agent.cloud.dev_oidc import create_dev_idp
from bit_agent.cloud.http_app import create_cloud_app
from bit_agent.cloud.sso import OIDCClient, SSOConfig, SSOError, safe_next

ISSUER = "http://idp.test"
CALLBACK = "http://testserver/api/v1/auth/sso/callback"
PW = "demo-pass-123"


def make_idp() -> TestClient:
    return TestClient(create_dev_idp(issuer=ISSUER, clients={"bitagent": {"secret": "s3cret", "redirect_uri": CALLBACK}}))


def make_app(tmp_path: Path, idp: TestClient, db_name: str = "sso.db", **cfg) -> TestClient:
    config = SSOConfig(
        issuer=ISSUER, client_id="bitagent", client_secret="s3cret", redirect_uri=CALLBACK, name="飞书账号", **cfg
    )
    app = create_cloud_app(
        database_url=f"sqlite:///{(tmp_path / db_name).as_posix()}",
        workspace_root=tmp_path / "ws",
        warm_pool_size=0,
        auto_start_sandbox_pool=False,
        demo_password="",
        sso_config=config,
        sso_http=idp,
        start_mail_worker=False,
    )
    if not app.state.store.get_user("carol_owner"):
        app.state.store.upsert_user("carol_owner", "carol_owner", "Carol")
        app.state.auth.set_password("carol_owner", PW)
        app.state.store.set_user_admin("carol_owner", True)
    return TestClient(app)


def _app(tmp_path: Path, **cfg) -> tuple[TestClient, TestClient]:
    idp = make_idp()
    return make_app(tmp_path, idp, **cfg), idp


def _query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


def sso_start(client: TestClient, next_path: str = "/") -> dict[str, str]:
    r = client.get("/api/v1/auth/sso/start", params={"next": next_path}, follow_redirects=False)
    assert r.status_code == 302, r.text
    q = _query(r.headers["location"])
    assert q["code_challenge_method"] == "S256" and q["nonce"] and q["state"]
    return q


def idp_login(idp: TestClient, q: dict[str, str], username: str, *, email: str = "", sub: str = "") -> str:
    """在模拟登录页提交，返回回调地址（路径 + 查询串）。"""
    r = idp.post(
        "/authorize",
        data={
            "client_id": q["client_id"], "redirect_uri": q["redirect_uri"], "state": q["state"],
            "nonce": q["nonce"], "code_challenge": q["code_challenge"], "username": username,
            "name": username.title(), "email": email or f"{username}@corp.example", "sub": sub,
        },
        follow_redirects=False,
    )
    cb = urlparse(r.headers["location"])
    return f"{cb.path}?{cb.query}"


def _sso_login(
    client: TestClient, idp: TestClient, username: str, *, email: str = "", sub: str = "", next_path: str = "/"
) -> httpx.Response:
    """走一遍统一登录，返回回调的响应（302 回到本站）。"""
    cb = idp_login(idp, sso_start(client, next_path), username, email=email, sub=sub)
    r = client.get(cb, follow_redirects=False)
    assert r.status_code == 302
    return r


def _me(client: TestClient) -> dict:
    r = client.get("/api/v1/auth/me")
    assert r.status_code == 200, r.text
    return r.json()


def _bearer(client: TestClient) -> dict[str, str]:
    r = client.post("/api/v1/auth/login", json={"username": "carol_owner", "password": PW, "token_in_body": True})
    assert r.status_code == 200, r.text
    client.cookies.clear()  # 这些测试用 Authorization 头区分身份，不用登录 Cookie
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _err(r: httpx.Response) -> str:
    return unquote(r.headers["location"])


def test_sso_login_creates_account_and_reuses_it(tmp_path: Path) -> None:
    client, idp = _app(tmp_path)
    assert client.get("/api/v1/auth/methods").json() == {
        "password": True, "sso": {"name": "飞书账号"}, "needs_setup": False,
    }

    r = _sso_login(client, idp, "dana", sub="emp-1", next_path="/tasks")
    # 直接回到原页面，登录写在 HttpOnly Cookie 里，网址里没有任何令牌
    assert r.headers["location"] == "/tasks"
    cookies = r.headers.get_list("set-cookie")
    session = next(c for c in cookies if c.startswith("ba_session="))
    assert "HttpOnly" in session and "SameSite=lax" in session
    assert any(c.startswith("ba_csrf=") and "HttpOnly" not in c for c in cookies)

    data = _me(client)
    assert data["user"]["username"] == "dana" and data["user"]["auth_source"] == "sso"

    # 公司账号没有本地密码：不能用密码登录，也不能在这里改密码
    assert client.post("/api/v1/auth/login", json={"username": "dana", "password": "!sso"}).status_code == 401
    r = client.post(
        "/api/v1/auth/password",
        headers={"X-CSRF-Token": client.cookies.get("ba_csrf") or ""},
        json={"old_password": "x", "new_password": "y" * 10},
    )
    assert r.status_code == 400

    # 同一个公司身份再登录还是同一个账号，即使那边改了用户名
    _sso_login(client, idp, "dana_renamed", sub="emp-1")
    assert _me(client)["user"]["user_id"] == "dana"


def test_sso_does_not_take_over_local_accounts(tmp_path: Path) -> None:
    client, idp = _app(tmp_path)
    r = _sso_login(client, idp, "carol_owner", sub="emp-x")
    assert "#sso_error=" in _err(r) and "占用" in _err(r)
    assert not any(c.startswith("ba_session=") for c in r.headers.get_list("set-cookie"))
    assert client.app.state.store.get_identity(ISSUER, "emp-x") is None


def test_owner_preadds_company_account(tmp_path: Path) -> None:
    client, idp = _app(tmp_path, auto_create=False)
    h = _bearer(client)
    r = client.post("/api/v1/projects", headers=h, json={"project_id": "proj_sso", "name": "SSO Demo"})
    assert r.status_code == 200, r.text

    # 没开通的人登不进来
    r = _sso_login(client, idp, "frank", sub="emp-f")
    assert "#sso_error=" in _err(r) and "开通" in _err(r)

    # 开了统一登录后，所有者可以不设密码直接添加公司账号
    r = client.post(
        "/api/v1/projects/proj_sso/members",
        headers=h,
        json={"username": "frank", "display_name": "Frank", "role": "developer"},
    )
    assert r.status_code == 200, r.text
    _sso_login(client, idp, "frank", sub="emp-f")
    data = _me(client)
    assert data["user"]["user_id"] == "frank"
    assert [p["project_id"] for p in data["projects"]] == ["proj_sso"]
    # 绑定之后，别的公司身份不能再冒用这个账号名
    assert "#sso_error=" in _err(_sso_login(client, idp, "frank", sub="emp-other"))


def test_state_cookie_domain_and_password_switch(tmp_path: Path) -> None:
    client, idp = _app(tmp_path, allowed_domains=["corp.example"], password_login=False)
    assert client.post("/api/v1/auth/login", json={"username": "carol_owner", "password": PW}).status_code == 403
    assert client.get("/api/v1/auth/methods").json()["password"] is False

    # 别的邮箱域名不行
    r = _sso_login(client, idp, "eve", email="eve@gmail.com")
    assert "#sso_error=" in _err(r) and "公司邮箱" in _err(r)

    # 回调里的 state 和本浏览器的 Cookie 对不上（被人塞了别人的登录结果）
    cb = idp_login(idp, sso_start(client), "mallory", email="m@corp.example")
    other = TestClient(client.app)
    r = other.get(cb, follow_redirects=False)
    assert "#sso_error=" in r.headers["location"]
    assert client.app.state.store.get_user("mallory") is None


def test_id_token_checks() -> None:
    idp_app = create_dev_idp(issuer=ISSUER, clients={})
    oc = OIDCClient(SSOConfig(issuer=ISSUER, client_id="bitagent", redirect_uri=CALLBACK), http=TestClient(idp_app))
    key, kid = idp_app.state.private_key, idp_app.state.kid
    base = {"iss": ISSUER, "aud": "bitagent", "sub": "u1", "iat": 1_700_000_000, "exp": 4_000_000_000, "nonce": "n"}
    good = jwt.encode(base, key, algorithm="RS256", headers={"kid": kid})
    assert oc.verify_id_token(good, nonce="n")["sub"] == "u1"
    with pytest.raises(SSOError):  # nonce 对不上
        oc.verify_id_token(good, nonce="other")
    with pytest.raises(SSOError):  # 发给别的系统的
        oc.verify_id_token(jwt.encode({**base, "aud": "x"}, key, algorithm="RS256", headers={"kid": kid}), nonce="n")
    with pytest.raises(SSOError):  # 别的签发方
        oc.verify_id_token(jwt.encode({**base, "iss": "http://evil"}, key, algorithm="RS256", headers={"kid": kid}), nonce="n")
    with pytest.raises(SSOError):  # 已过期
        oc.verify_id_token(jwt.encode({**base, "exp": 1_700_000_100}, key, algorithm="RS256", headers={"kid": kid}), nonce="n")
    with pytest.raises(SSOError):  # 对称签名不接受
        oc.verify_id_token(jwt.encode(base, "k" * 32, algorithm="HS256", headers={"kid": kid}), nonce="n")
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(SSOError):  # 别人的私钥伪造
        oc.verify_id_token(jwt.encode(base, other, algorithm="RS256", headers={"kid": kid}), nonce="n")
    assert safe_next("//evil.example") == "/"
    assert safe_next("https://evil.example") == "/"
    assert safe_next("/tasks") == "/tasks"
