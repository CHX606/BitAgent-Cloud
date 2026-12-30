"""从真实开源仓库的历史提交里自动挑选“修 bug”评测题（参照 SWE-bench 的做法）。

一道题 = 某次修复提交的父版本（有 bug 的代码 + 当时的测试）+ 真实 issue 描述；
评分用那次修复里作者新增/修改的测试（FAIL_TO_PASS），并要求原有测试不回归（PASS_TO_PASS）。

挑选条件：
- 只改了 1~2 个源码文件、共 2~60 行，同时改了测试文件；提交说明像修 bug；
- 把修复后的测试放到父版本上跑：至少一个测试失败，且不是导入/收集错误（排除“加新功能”）；
- 修复后的完整版本上这些测试都通过。

下载的代码只在断网、只读的沙箱容器里运行，本机只跑 git。

用法（在 BitAgent-Cloud 根目录）：
    .venv\\Scripts\\python.exe -I benchmarks/bugfix_eval/mine_real.py --per-repo 4
输出：benchmarks/bugfix_eval/real_tasks.json
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import urllib.request

from bit_agent.cloud.baseline_diff import extract_pytest_nodes

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "workspaces_runtime" / "real_repos"
OUT = Path(__file__).resolve().parent / "real_tasks.json"
IMAGE = os.getenv("BITAGENT_SANDBOX_IMAGE", "bitagent-sandbox:py-node")

# 纯 Python、没有第三方运行依赖、测试只需要 pytest 的知名库
REPOS = {
    "sqlparse": "https://github.com/andialbrecht/sqlparse.git",
    "boltons": "https://github.com/mahmoud/boltons.git",
    "toolz": "https://github.com/pytoolz/toolz.git",
    "more-itertools": "https://github.com/more-itertools/more-itertools.git",
    "parse": "https://github.com/r1chardj0n3s/parse.git",
    "jmespath": "https://github.com/jmespath/jmespath.py.git",
    "tabulate": "https://github.com/astanin/python-tabulate.git",
    "cachetools": "https://github.com/tkem/cachetools.git",
    "tomli": "https://github.com/hukkin/tomli.git",
    "semver": "https://github.com/python-semver/python-semver.git",
}

TEXT_EXT = {".py", ".pyi", ".cfg", ".toml", ".ini", ".txt", ".sql", ".json", ".yaml", ".yml", ".csv", ".rst", ".md", ".toml"}
SKIP_DIRS = ("docs/", "doc/", ".github/", "benchmarks/", "bench/", "examples/")
FIX_RE = re.compile(r"\b(fix|fixes|fixed|bug|issue|crash|error|wrong|incorrect|regression|handle)\b|#\d+", re.I)
MAX_FILE_BYTES = 300_000


def git(repo: Path, *args: str, binary: bool = False) -> str | bytes:
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True)
    return out.stdout if binary else out.stdout.decode("utf-8", "replace")


def ensure_clone(name: str, url: str) -> Path:
    dest = CACHE / name
    if not (dest / ".git").exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "--quiet", "--no-tags", url, str(dest)], check=True)
    return dest


def is_test(path: str) -> bool:
    base = path.rsplit("/", 1)[-1]
    return path.endswith(".py") and (
        path.startswith(("tests/", "test/", "testing/")) or "/tests/" in path or base.startswith("test_") or base.endswith("_test.py")
    )


def is_source(path: str) -> bool:
    if not path.endswith(".py") or is_test(path) or path.startswith(SKIP_DIRS):
        return False
    base = path.rsplit("/", 1)[-1]
    return base not in {"setup.py", "conftest.py", "noxfile.py", "fabfile.py"} and not base.startswith("_version")


def tree_files(repo: Path, rev: str) -> dict[str, str]:
    """某个版本里评测要用到的文本文件。"""
    out: dict[str, str] = {}
    wanted: list[tuple[str, str]] = []
    listing = str(git(repo, "ls-tree", "-r", "-l", rev))
    for line in listing.splitlines():
        meta, path = line.split("\t", 1)
        parts = meta.split()
        if parts[1] != "blob" or path.startswith(SKIP_DIRS):
            continue
        if Path(path).suffix.lower() not in TEXT_EXT and Path(path).name not in {"LICENSE", "MANIFEST.in"}:
            continue
        if parts[3] == "-" or int(parts[3]) > MAX_FILE_BYTES:
            continue
        wanted.append((parts[2], path))
    # 一次 git cat-file --batch 读完所有文件（逐个 git show 在 Windows 上很慢）
    proc = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        input="".join(f"{sha}\n" for sha, _ in wanted).encode(),
        capture_output=True,
        check=True,
    )
    buf, pos = proc.stdout, 0
    for _, path in wanted:
        nl = buf.index(b"\n", pos)
        size = int(buf[pos:nl].split()[2])
        raw = buf[nl + 1 : nl + 1 + size]
        pos = nl + 1 + size + 1
        try:
            out[path] = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
    # src 布局的库不安装就导入不了；沙箱禁网不能 pip install，补一个根 conftest 把 src 放进导入路径
    if "conftest.py" not in out and any(p.startswith("src/") and p.endswith("/__init__.py") for p in out):
        out["conftest.py"] = SRC_SHIM
    return out


SRC_SHIM = '''"""评测环境补丁：src 布局，不安装也能导入包。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
'''


def write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(text, encoding="utf-8", newline="")


def sandbox_pytest(files: dict[str, str], targets: list[str] | None = None, timeout: int = 240) -> tuple[set[str], set[str], str]:
    """在断网、只读的沙箱容器里跑 pytest -v，返回 (通过, 失败, 输出尾部)。"""
    with tempfile.TemporaryDirectory(prefix="mine_") as tmp:
        write_tree(Path(tmp), files)
        cmd = [
            "docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp",
            "--memory", "1g", "--cpus", "2",
            "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "HOME=/tmp",
            "-v", f"{tmp}:/w:ro", "-w", "/w", IMAGE,
            "python", "-m", "pytest", "-v", "-p", "no:cacheprovider", "-o", "addopts=", *(targets or []),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return set(), set(), "TIMEOUT"
    so = proc.stdout.decode("utf-8", "replace")
    se = proc.stderr.decode("utf-8", "replace")
    passed, failed = extract_pytest_nodes(so, se)
    return passed, failed, (so + se)[-3000:]


def candidates(repo: Path, since: str) -> list[dict]:
    log = str(git(repo, "log", "--no-merges", f"--since={since}", "--format=%H%x1f%P%x1f%s%x1f%b%x1e"))
    found = []
    for rec in log.split("\x1e"):
        rec = rec.strip()
        if not rec:
            continue
        sha, parents, subject, body = (rec.split("\x1f") + ["", "", "", ""])[:4]
        if len(parents.split()) != 1 or not FIX_RE.search(subject + " " + body):
            continue
        stat = str(git(repo, "diff-tree", "--numstat", "-r", "--no-renames", parents, sha))
        src, tests, other_py = [], [], []
        src_lines = 0
        for line in stat.splitlines():
            a, d, path = line.split("\t", 2)
            if a == "-":
                continue
            if is_test(path):
                tests.append(path)
            elif is_source(path):
                src.append(path)
                src_lines += int(a) + int(d)
            elif path.endswith(".py"):
                other_py.append(path)
        if 1 <= len(src) <= 2 and tests and not other_py and 2 <= src_lines <= 60:
            found.append({"sha": sha, "parent": parents, "subject": subject, "body": body.strip(),
                          "src": src, "tests": tests, "src_lines": src_lines})
    return found


def validate(repo: Path, c: dict) -> dict | None:
    parent = tree_files(repo, c["parent"])
    fixed = tree_files(repo, c["sha"])
    hidden = {p: fixed[p] for p in c["tests"] if p in fixed}
    if not hidden:
        return None
    targets = sorted(hidden)
    # 1) 修复后的测试放到父版本上：要有失败，且不能是收集/导入错误
    b_pass, b_fail, b_tail = sandbox_pytest({**parent, **hidden}, targets)
    if not b_fail or "ERROR collecting" in b_tail or "ImportError" in b_tail or b_tail == "TIMEOUT":
        return None
    # 2) 修复后版本：这些测试要通过
    f_pass, f_fail, _ = sandbox_pytest(fixed, targets)
    f2p = sorted(n for n in b_fail if n in f_pass)
    if not f2p:
        return None
    # 3) 整个测试集：父版本+隐藏测试 vs 修复后版本，求不回归集合
    bp, bf, _ = sandbox_pytest({**parent, **hidden})
    fp, ff, _ = sandbox_pytest(fixed)
    p2p = sorted(n for n in bp if n in fp)
    if len(p2p) < 3:
        return None
    return {
        "fail_to_pass": f2p,
        "pass_to_pass": p2p,
        "pre_existing_failures": sorted(n for n in bf if n in ff),
        "hidden_tests": targets,
        "changed_source": c["src"],
        "source_lines_changed": c["src_lines"],
    }


def gh_json(url: str) -> dict | None:
    req = urllib.request.Request(url, headers={"User-Agent": "bugfix-eval-miner", "Accept": "application/vnd.github+json"})
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def issue_text(url: str, c: dict) -> tuple[str, str]:
    """优先用真实 issue 原文；只有 PR 时用 PR 描述；都没有就用提交标题。"""
    owner_repo = url.removeprefix("https://github.com/").removesuffix(".git")
    refs = re.findall(r"#(\d+)", c["subject"] + " " + c["body"])
    for n in refs[:3]:
        item = gh_json(f"https://api.github.com/repos/{owner_repo}/issues/{n}")
        if not item:
            continue
        if "pull_request" in item:
            linked = re.findall(r"(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)\s+#(\d+)", item.get("body") or "", re.I)
            if linked:
                real = gh_json(f"https://api.github.com/repos/{owner_repo}/issues/{linked[0]}")
                if real and "pull_request" not in real:
                    item = real
        text = f"{item.get('title', '').strip()}\n\n{(item.get('body') or '').strip()}".strip()
        kind = "pull_request" if "pull_request" in item else "issue"
        return text[:2500], f"{kind}#{item.get('number')}"
    return c["subject"], "commit_subject"


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--repos", default=",".join(REPOS))
    p.add_argument("--since", default="2020-01-01")
    p.add_argument("--per-repo", type=int, default=4)
    p.add_argument("--max-candidates", type=int, default=25, help="每个仓库最多验证多少个候选")
    args = p.parse_args()

    names = args.repos.split(",")
    # 只重挑指定的仓库，其余仓库已收下的题保留
    tasks: list[dict] = []
    if OUT.exists():
        tasks = [t for t in json.loads(OUT.read_text(encoding="utf-8")) if t["project"] not in names]
    for name in names:
        url = REPOS[name]
        try:
            repo = ensure_clone(name, url)
        except subprocess.CalledProcessError as exc:
            print(f"[{name}] 下载失败：{exc}", flush=True)
            continue
        cands = candidates(repo, args.since)[: args.max_candidates]
        print(f"[{name}] 候选 {len(cands)} 个，开始在沙箱里验证", flush=True)
        kept = 0
        with ThreadPoolExecutor(max_workers=3) as ex:
            results = list(ex.map(lambda c: (c, validate(repo, c)), cands))
        # 引用了 issue/PR 编号的优先：问题描述能用真实原文
        results.sort(key=lambda cv: not re.search(r"#\d+", cv[0]["subject"] + " " + cv[0]["body"]))
        for c, v in results:
            if not v or kept >= args.per_repo:
                continue
            issue, src = issue_text(url, c)
            kept += 1
            tid = f"real-{name}-{c['sha'][:7]}"
            tasks.append({"id": tid, "project": name, "repo_url": url, "base_commit": c["parent"],
                          "fix_commit": c["sha"], "commit_subject": c["subject"], "issue": issue,
                          "issue_source": src, **v})
            print(f"  + {tid}  {src:16s} f2p={len(v['fail_to_pass'])} p2p={len(v['pass_to_pass'])}  {c['subject'][:70]}", flush=True)
        print(f"[{name}] 收下 {kept} 道", flush=True)
        OUT.write_text(json.dumps(tasks, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[done] 共 {len(tasks)} 道，写入 {OUT}", flush=True)


if __name__ == "__main__":
    main()
