"""全新安装的第一次使用：创建第一个管理员、导入已有代码仓库建项目。

以前一个账号都没有时谁也登录不了，新建项目也只能建空仓库，没法让 Agent 改自己已有的代码。
"""

from __future__ import annotations

from pathlib import Path
import subprocess

from fastapi.testclient import TestClient

from bit_agent.cloud.http_app import create_cloud_app

PW = "first-admin-pass-1"


def _app(tmp_path: Path) -> TestClient:
    app = create_cloud_app(
        database_url=f"sqlite:///{(tmp_path / 'first.db').as_posix()}",
        workspace_root=tmp_path / "ws",
        warm_pool_size=1,
        auto_start_sandbox_pool=False,
        demo_password="",
        start_mail_worker=False,
        start_maintenance=False,
    )
    client = TestClient(app)
    client.__enter__()
    return client


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_first_admin_setup_only_once(tmp_path: Path) -> None:
    client = _app(tmp_path)
    try:
        assert client.get("/api/v1/auth/methods").json()["needs_setup"] is True
        r = client.post("/api/v1/auth/setup", json={"username": "admin", "display_name": "管理员", "password": "short"})
        assert r.status_code == 422  # 密码太短
        r = client.post("/api/v1/auth/setup", json={"username": "admin", "display_name": "管理员", "password": PW})
        assert r.status_code == 200, r.text
        assert r.json()["user"]["is_admin"]
        # 建完直接是登录状态
        assert client.get("/api/v1/auth/me").json()["user"]["username"] == "admin"
        assert client.get("/api/v1/auth/methods").json()["needs_setup"] is False
        # 已经有账号后，谁也不能再借这个接口给自己建管理员
        client.cookies.clear()
        r = client.post("/api/v1/auth/setup", json={"username": "mallory", "password": PW})
        assert r.status_code == 409
        assert client.post("/api/v1/auth/login", json={"username": "mallory", "password": PW}).status_code == 401
    finally:
        client.__exit__(None, None, None)


def test_create_project_from_existing_repo(tmp_path: Path) -> None:
    src = tmp_path / "my_repo"
    src.mkdir()
    _git(src, "init", "-b", "master")
    _git(src, "config", "user.email", "me@example.com")
    _git(src, "config", "user.name", "me")
    (src / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-m", "init")
    origin_head = _git(src, "rev-parse", "HEAD")

    client = _app(tmp_path)
    try:
        client.post("/api/v1/auth/setup", json={"username": "admin", "password": PW})
        csrf = client.cookies.get("ba_csrf") or ""
        h = {"X-CSRF-Token": csrf}
        r = client.post(
            "/api/v1/projects", headers=h,
            json={"project_id": "mine", "name": "我的项目", "source_repo": str(src)},
        )
        assert r.status_code == 200, r.text
        assert r.json()["head_commit"] == origin_head
        repo = Path(r.json()["project"]["repo_path"])
        assert (repo / "calc.py").read_text(encoding="utf-8").startswith("def add")
        # 原仓库默认分支叫 master 也没关系：平台按 main 管理
        assert _git(repo, "rev-parse", "main") == origin_head

        bad = client.post(
            "/api/v1/projects", headers=h,
            json={"project_id": "bad", "name": "坏地址", "source_repo": str(tmp_path / "nope")},
        )
        assert bad.status_code == 400 and "克隆仓库失败" in bad.json()["detail"]
        opt = client.post(
            "/api/v1/projects", headers=h,
            json={"project_id": "opt", "name": "参数注入", "source_repo": "--upload-pack=calc"},
        )
        assert opt.status_code == 400
    finally:
        client.__exit__(None, None, None)


def test_detect_test_command(tmp_path: Path) -> None:
    from bit_agent.cloud.test_commands import agent_command, detect_test_command, parse_command, resolve, verify_command

    py = tmp_path / "py"
    (py / "tests").mkdir(parents=True)
    (py / "tests" / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    assert detect_test_command(py) == ["python", "-m", "pytest"]
    node = tmp_path / "node"
    node.mkdir()
    (node / "package.json").write_text('{"scripts": {"test": "node --test"}}', encoding="utf-8")
    assert detect_test_command(node) == ["npm", "test", "--silent"]
    # npm init 默认的“没有测试”脚本不算
    (node / "package.json").write_text('{"scripts": {"test": "echo \\"Error: no test specified\\" && exit 1"}}', encoding="utf-8")
    assert detect_test_command(node) == ["python", "-m", "pytest"]
    go = tmp_path / "go"
    go.mkdir()
    (go / "go.mod").write_text("module x\n", encoding="utf-8")
    assert detect_test_command(go) == ["go", "test", "./..."]

    assert resolve("make test", py) == ["make", "test"]  # 项目里填了就用填的
    assert agent_command(["python", "-m", "pytest"])[-3:] == ("-q", "-p", "no:cacheprovider")
    assert verify_command(["npm", "test"]) == ["npm", "test"]
    for bad in ["a\nb", "x" * 301, "echo 'oops"]:
        try:
            parse_command(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_project_test_command_setting(tmp_path: Path) -> None:
    client = _app(tmp_path)
    try:
        client.post("/api/v1/auth/setup", json={"username": "admin", "password": PW})
        h = {"X-CSRF-Token": client.cookies.get("ba_csrf") or ""}
        assert client.post("/api/v1/projects", headers=h, json={
            "project_id": "web", "name": "前端项目",
            "seed_files": {"package.json": '{"scripts": {"test": "node --test"}}'},
        }).status_code == 200
        info = client.get("/api/v1/projects/web/test-command").json()
        assert info == {"configured": "", "detected": "npm test --silent", "effective": "npm test --silent", "setup_detected": ""}
        r = client.patch("/api/v1/projects/web/settings", headers=h, json={"test_command": "echo 'oops"})
        assert r.status_code == 400
        r = client.patch("/api/v1/projects/web/settings", headers=h, json={"test_command": "npm run test:ci"})
        assert r.status_code == 200, r.text
        assert client.get("/api/v1/projects/web/test-command").json()["effective"] == "npm run test:ci"
    finally:
        client.__exit__(None, None, None)


def test_push_merged_change_back_to_source(tmp_path: Path) -> None:
    """导入已有仓库 → 修复 → 自己批准（单人项目）→ 验收 → 合并 → 推回原仓库的新分支；令牌不出现在返回里。"""
    src = tmp_path / "origin_repo"
    (src / "src").mkdir(parents=True)
    (src / "tests").mkdir()
    _git(src, "init", "-b", "main")
    _git(src, "config", "user.email", "me@example.com")
    _git(src, "config", "user.name", "me")
    (src / "pyproject.toml").write_text("[tool.pytest.ini_options]\npythonpath = ['src']\n", encoding="utf-8")
    (src / "src" / "calc.py").write_text("def clamp_non_negative(val: float) -> float:\n    return val\n", encoding="utf-8")
    (src / "tests" / "test_calc.py").write_text(
        "from calc import clamp_non_negative\n\ndef test_positive():\n    assert clamp_non_negative(5.0) == 5.0\n",
        encoding="utf-8",
    )
    _git(src, "add", "-A")
    _git(src, "commit", "-m", "init")

    app = create_cloud_app(
        database_url=f"sqlite:///{(tmp_path / 'push.db').as_posix()}",
        workspace_root=tmp_path / "ws", warm_pool_size=1, auto_start_sandbox_pool=True,
        demo_password="", start_mail_worker=False, start_maintenance=False,
    )
    client = TestClient(app)
    client.__enter__()
    try:
        client.post("/api/v1/auth/setup", json={"username": "admin", "password": PW})
        h = {"X-CSRF-Token": client.cookies.get("ba_csrf") or ""}
        r = client.post("/api/v1/projects", headers=h, json={
            "project_id": "calc", "name": "计算器", "source_repo": str(src), "repo_token": "never-shown-token",
        })
        assert r.status_code == 200, r.text
        assert "never-shown-token" not in r.text
        r = client.post("/api/v1/tasks", headers=h, json={
            "project_id": "calc", "title": "负数归零", "goal": "小于 0 返回 0.0", "auto_run_phase1": True,
            "use_live_llm": False,
            "offline_patch_override": {"src/calc.py": "def clamp_non_negative(val: float) -> float:\n    return max(0.0, val)\n"},
        })
        assert r.status_code == 200, r.text
        task_id, approval = r.json()["task"]["task_id"], r.json()["approval"]
        assert client.post(f"/api/v1/tasks/{task_id}/push-to-source", headers=h).status_code == 400  # 还没合并
        r = client.post(f"/api/v1/approvals/{approval['approval_id']}/decide", headers=h,
                        json={"expected_version": approval["version"], "decision": "APPROVED"})
        assert r.status_code == 200, r.text
        for _ in range(120):
            if client.get(f"/api/v1/tasks/{task_id}").json()["task"]["status"] in {"SUCCEEDED", "FAILED"}:
                break
            import time

            time.sleep(0.5)
        assert client.get(f"/api/v1/tasks/{task_id}").json()["task"]["status"] == "SUCCEEDED"
        assert client.post(f"/api/v1/tasks/{task_id}/merge", headers=h, json={}).status_code == 200
        r = client.post(f"/api/v1/tasks/{task_id}/push-to-source", headers=h)
        assert r.status_code == 200, r.text
        branch = r.json()["branch"]
        assert branch == f"bitagent/{task_id}"
        assert "max(0.0, val)" in _git(src, "show", f"{branch}:src/calc.py")
        assert _git(src, "rev-parse", "--abbrev-ref", "HEAD") == "main"  # 没动原仓库当前分支
    finally:
        client.__exit__(None, None, None)


def test_guide_progress_follows_the_account(tmp_path: Path) -> None:
    client = _app(tmp_path)
    try:
        r = client.post("/api/v1/auth/setup", json={"username": "admin", "display_name": "管理员", "password": PW})
        assert r.json()["user"]["guide"] == {"done": [], "off": False}  # 新账号：页面据此自动开始教程
        put = lambda body: client.put("/api/v1/me/guide", json=body, headers={"X-CSRF-Token": client.cookies.get("ba_csrf") or ""})
        assert put({"done": ["start", "task"]}).status_code == 200
        # 另一个标签页不知道前面那次，也不会把它抹掉；重复的只记一次
        assert put({"done": ["task", "review"]}).json() == {"done": ["start", "task", "review"], "off": False}
        assert put({"off": True}).json()["off"] is True
        assert put({"done": ["team"]}).json() == {"done": ["start", "task", "review", "team"], "off": True}
        assert put({"done": ["<script>"]}).status_code == 422
        assert put({"done": ["a"] * 31}).status_code == 422
        # 换一台电脑登录：进度还在，不用从头再看
        other = client.post("/api/v1/auth/login", json={"username": "admin", "password": PW}).json()
        assert other["user"]["guide"]["done"][-1] == "team"
        assert client.get("/api/v1/auth/me").json()["user"]["guide"]["off"] is True
    finally:
        client.__exit__(None, None, None)
