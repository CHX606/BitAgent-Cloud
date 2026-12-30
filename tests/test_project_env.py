"""真实项目要用的运行环境：认依赖、装依赖、联网终端、删文件、动依赖要标出来。"""

from __future__ import annotations

import asyncio
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from bit_agent.cloud import approval_policy, project_env
from bit_agent.cloud.mcp_gateway import RiskGateDeniedError, TaskStatefulMCPSession
from bit_agent.cloud.project_env import EnvBuilder, ProjectSandbox, detect_setup
from bit_agent.cloud.sandbox_pool import SandboxPoolManager, _docker_cmd
from bit_agent.cloud.scripted_model import ScriptedToolModel
from bit_agent.cloud.terminal import TaskTerminal
from test_agent_loop_and_budget import SUBMIT, _cfg, _setup


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(text, encoding="utf-8", newline="")
    return root


def _docker_ok() -> bool:
    return shutil.which("docker") is not None and subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0


needs_docker = pytest.mark.skipif(not _docker_ok(), reason="需要 Docker")
DEPS = '{"dependencies": {"x": "1"}}'


@pytest.mark.parametrize(
    "files,has,not_has",
    [
        ({"package.json": DEPS, "package-lock.json": "{}"}, ["npm ci"], ["pnpm"]),
        ({"package.json": DEPS, "pnpm-lock.yaml": ""}, ["pnpm install --frozen-lockfile"], ["npm ci"]),
        ({"package.json": '{"scripts": {}}'}, [], ["npm"]),  # 没有依赖就不用装
        ({"requirements.txt": "a", "requirements-dev.txt": "b"}, ["-r 'requirements-dev.txt'", "-r 'requirements.txt'"], []),
        ({"pyproject.toml": "[project]\nname='x'\n[dependency-groups]\ndev = []\n"}, ["-e '.[dev", "--group dev"], ["--group tests"]),
        ({"pyproject.toml": "[tool.pytest.ini_options]\n"}, [], ["pip"]),
        ({"go.mod": "module x"}, ["go mod download"], []),
        ({"web/package.json": DEPS, "web/yarn.lock": "", "api/requirements.txt": "a"}, ["(cd 'web' && corepack", "(cd 'api' && pip"], []),
        ({"package.json": DEPS, "packages/a/package.json": DEPS, "examples/b/requirements.txt": "x"}, ["npm install"], ["packages/a", "examples"]),
    ],
)
def test_setup_is_worked_out_from_the_repo(tmp_path: Path, files: dict[str, str], has: list[str], not_has: list[str]) -> None:
    got = detect_setup(_write(tmp_path, files))
    assert all(x in got for x in has) and not any(x in got for x in not_has), got
    assert bool(got) is bool(has)


def test_environment_changes_only_with_the_dependencies(tmp_path: Path) -> None:
    envs = EnvBuilder(SandboxPoolManager(pool_size=0))
    envs._base_id = "sha256:base"
    root = _write(tmp_path, {"requirements.txt": "a==1", "src/a.py": "1"})
    first = envs.spec(root, "")
    _write(root, {"src/a.py": "2", "docs/requirements.txt": "sphinx"})
    assert envs.spec(root, "") == first
    assert envs.spec(root, "make deps") != first
    _write(root, {"requirements.txt": "a==2"})
    assert envs.spec(root, "") != first
    assert envs.spec(_write(tmp_path / "empty", {"a.txt": ""}), "") is None


async def test_failed_install_is_reported_not_fatal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pool = SandboxPoolManager(pool_size=0, full=True, network="bridge")
    envs, builds = EnvBuilder(pool), []
    monkeypatch.setattr(project_env, "_docker_cmd", lambda *a, **k: SimpleNamespace(returncode=1, stdout=b"", stderr=b""))
    monkeypatch.setattr(envs, "_build", lambda *a: builds.append(1) or "找不到包 nope")
    from bit_agent.cloud.sandbox_pool import SandboxRunResult

    async def run(ws: Any, cmd: Any, **kw: Any) -> SandboxRunResult:
        assert kw["image"] is None and kw["network"] == "bridge"
        return SandboxRunResult(mode="x", container_name="x", exit_code=1, stdout="", stderr="ModuleNotFoundError", timed_out=False, oom_killed=False, duration_ms=1)

    monkeypatch.setattr(pool, "execute_in_warm_pool", run)
    box = ProjectSandbox(pool, envs, {"project_id": "p"})
    root = _write(tmp_path, {"requirements.txt": "nope"})
    res = await asyncio.gather(box.execute_in_warm_pool(root, ["x"]), box.execute_in_warm_pool(root, ["x"]))
    assert all("依赖没装成" in r.stderr and "找不到包 nope" in r.stderr for r in res)
    assert len(builds) == 1  # 失败的短时间内不反复重装


def test_network_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    on, off = SandboxPoolManager(pool_size=0, full=True, network="bridge"), SandboxPoolManager(pool_size=0, full=True)
    net = lambda pool, **p: ProjectSandbox(pool, EnvBuilder(pool), {"project_id": "p", **p}).network  # noqa: E731
    assert net(on) == "bridge" and net(on, sandbox_network=1) == "bridge" and net(on, sandbox_network=0) == "none"
    assert net(off, sandbox_network=1) == "none"  # 服务器上统一关掉时，项目打不开
    monkeypatch.setenv("BITAGENT_SANDBOX_ENV", "NPM_CONFIG_REGISTRY=https://r.example/;bad;PIP_INDEX_URL=https://p.example/simple?a=b")
    flags = " ".join(on._base_security_flags("n", ttl_label_epoch=1))
    assert "NPM_CONFIG_REGISTRY=https://r.example/" in flags and "PIP_INDEX_URL=https://p.example/simple?a=b" in flags
    assert "--read-only" not in flags and "--read-only" in " ".join(SandboxPoolManager(pool_size=0)._base_security_flags("n", ttl_label_epoch=1))


def _session(orch: Any, store: Any, **kw: Any) -> tuple[str, TaskStatefulMCPSession]:
    t = orch.submit_task(project_id="proj_ag", creator_id="alice", title="t", goal="g")
    return t["task_id"], TaskStatefulMCPSession(
        task_id=t["task_id"], project_id="proj_ag", actor_id="alice", worktree_path=t["worktree_path"], risk_gate=orch.risk_gate, **kw
    )


def test_dependencies_can_change_but_test_settings_cannot(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    _, s = _session(orch, store)
    old = (s.worktree_root / "pyproject.toml").read_text(encoding="utf-8")
    s.stage_file_write("pyproject.toml", '[project]\nname = "x"\nversion = "1"\ndependencies = ["httpx"]\n\n' + old)
    with pytest.raises(RiskGateDeniedError, match="测试配置"):
        s.stage_file_write("pyproject.toml", old + '\naddopts = "--ignore=tests"\n')
    with pytest.raises(RiskGateDeniedError):
        s.stage_file_write("pyproject.toml", "不是 toml [")
    diffs, originals, patched = s.stage_patch_proposal_preview(dict(s.staged_files))
    assert approval_policy.facts({"file_diffs": diffs, "original_files": originals, "patched_files": patched})["dependency_files"] == ["pyproject.toml"]


async def test_delete_goes_through_review_and_lands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, orch, _ = _setup(tmp_path)
    tid, s = _session(orch, store)
    with pytest.raises(RiskGateDeniedError):
        s.stage_delete("tests/test_calc.py")  # 删已有测试和改已有测试一样要授权
    with pytest.raises(ValueError, match="没有这个文件"):
        s.stage_delete("nope.py")
    new = ("write_file", {"path": "src/money.py", "content": "def clamp(v):\n    return max(0.0, v)\n"})
    res = await orch.execute_until_approval(tid, agent_config=_cfg(ScriptedToolModel([new, ("delete_file", {"path": "src/calc.py"}), SUBMIT])))
    ap = res["approval"]
    gone = next(d for d in ap["file_diffs"] if d["path"] == "src/calc.py")
    assert gone["is_deleted"] and gone["removed_lines"] > 0 and ap["patched_files"]["src/calc.py"] is None
    assert approval_policy.facts(ap)["deleted_files"] == ["src/calc.py"]
    wt = Path(res["task"]["worktree_path"])
    assert (wt / "src/calc.py").exists()  # 审批前不动
    # 落盘；期间别人改过要删的文件，就不能悄悄删掉
    writes = dict(orch._plan_patch_writes(wt, ap))
    assert writes[(wt / "src/calc.py").resolve()] is None
    (wt / "src/calc.py").write_text("别人刚改的\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="src/calc.py"):
        orch._plan_patch_writes(wt, ap)
    _, s2 = _session(orch, store)
    assert s2.restage_previous({"src/calc.py": None}, {"src/calc.py": (s2.worktree_root / "src/calc.py").read_text(encoding="utf-8")})["restored"] == ["src/calc.py"]
    assert "src/calc.py" not in s2._overlay_file_map()


@needs_docker
def test_terminal_brings_changes_back_and_keeps_its_state(tmp_path: Path) -> None:
    store, orch, _ = _setup(tmp_path)
    _, s = _session(orch, store)
    pool = SandboxPoolManager(pool_size=0, pool_namespace="termtest", full=True, network="none")
    t = TaskTerminal(pool, s, image=None, network="none")
    try:
        s.stage_file_write("src/new.py", "X = 1\n")  # 还没提交的修改在终端里看得到
        out = t.run("cat src/new.py && printf 'a\\n' > made.txt && mkdir -p node_modules/x && echo 1 > node_modules/x/i.js && printf '\\0\\1' > b.bin && echo hi > /opt/keep", 30)
        assert "exit_code=0" in out and "X = 1" in out and "已带回暂存区：made.txt" in out and "b.bin" in out
        assert s.staged_files == {"src/new.py": "X = 1\n", "made.txt": "a\n"}
        # 同一个终端：装过的东西还在；改名 = 删旧的加新的；测试配置改了也带不回来
        out = t.run("cat /opt/keep && git mv 2>/dev/null; mv src/calc.py src/calc2.py && echo '# x' >> tests/test_calc.py", 30)
        assert "hi" in out and s.staged_files["src/calc.py"] is None and "def clamp" in str(s.staged_files["src/calc2.py"])
        assert "不允许改，已丢弃" in out and "tests/test_calc.py" in out and "tests/test_calc.py" not in s.staged_files
        assert "# x" not in t.run("cat tests/test_calc.py", 30)  # 丢弃的改动不会留在终端里
        assert "被中止" in t.run("sleep 30", 2)
        assert "exit_code=3" in t.run("exit 3", 10)
        many = t.run("for i in $(seq 100); do echo $i > gen_$i.txt; done", 30)
        assert "太多了" in many and "gen_1.txt" not in s.staged_files
        name = t.name
    finally:
        t.close()
    assert _docker_cmd(["inspect", name]).returncode != 0


@needs_docker
async def test_installed_once_then_reused(tmp_path: Path) -> None:
    """不联网也能测：安装命令只在容器里造一个包。装好的环境在普通用户的测试里也能用，项目目录能写。"""
    pool = SandboxPoolManager(pool_size=0, pool_namespace="envtest", full=True, network="none")
    envs = EnvBuilder(pool)
    root = _write(tmp_path / "r", {"requirements.txt": tmp_path.name, "old.txt": "x"})
    cmd = "mkdir -p $HOME/lib node_modules && echo 'V=7' > $HOME/lib/mypkg.py && echo ok > node_modules/m"
    box = ProjectSandbox(pool, envs, {"project_id": "envtest", "setup_command": cmd})
    check = "import os,sys; sys.path.insert(0, os.environ['HOME'] + '/lib'); import mypkg; open('out.txt', 'w').write('1'); print(mypkg.V, os.path.exists('old.txt'), open('node_modules/m').read(), os.getuid())"
    image, why = await box.image_for(root)
    try:
        assert image and not why, why
        (root / "old.txt").unlink()  # 环境里不能残留装依赖时的旧代码
        r = await box.execute_in_warm_pool(root, ["python", "-c", check], timeout_s=30)
        assert r.exit_code == 0 and r.stdout.split() == ["7", "False", "ok", "10001"], r.stderr
        assert (await box.image_for(root))[0] == image
    finally:
        _docker_cmd(["rmi", "-f", image or "none"])
