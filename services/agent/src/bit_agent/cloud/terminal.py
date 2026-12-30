"""Agent 的终端：一个任务一个容器，可以联网、装东西、跑任意命令。

- 每条命令之前把最新的代码（含还没提交的修改）放进容器，之后把命令改动的文件带回暂存区，和 write_file 改的一样进补丁；
- 带回哪些由 git 判断：.gitignore 忽略的、node_modules 这类生成物不带；
- 容器里没有任何密钥，用完就删；能不能进主干，看的是补丁审批。
"""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path
import tarfile
import threading
from typing import Any

from bit_agent.cloud.mcp_gateway import RiskGateDeniedError
from bit_agent.cloud.sandbox_pool import _docker_cmd

log = logging.getLogger(__name__)

MAX_FILE = 1_000_000
MAX_FILES = 80
OUTPUT_HEAD, OUTPUT_TAIL = 2_000, 6_000
_GIT = "git --git-dir=/sandbox/.sync --work-tree=/sandbox/job"
_IGNORE = "node_modules/\n.venv/\nvenv/\n__pycache__/\n*.pyc\n.pytest_cache/\n.ruff_cache/\n.mypy_cache/\n.git/\n*.egg-info/\n.next/\n.vite/\n.coverage\ncoverage/\n"

_READ_PAGE = r"""
import html.parser, re, sys, urllib.request
req = urllib.request.Request(sys.argv[1], headers={"User-Agent": "Mozilla/5.0 (compatible; coding-agent)", "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
with urllib.request.urlopen(req, timeout=25) as r:
    kind, raw = r.headers.get_content_type(), r.read(3_000_000)
    text = raw.decode(r.headers.get_content_charset() or "utf-8", "replace")
if "html" in kind:
    class P(html.parser.HTMLParser):
        skip, out = 0, []
        def handle_starttag(self, t, a):
            if t in ("script", "style", "noscript", "svg", "nav", "footer"): self.skip += 1
            elif t in ("p", "div", "li", "tr", "br", "pre", "h1", "h2", "h3", "h4"): self.out.append("\n" + ("# " if t[0] == "h" and t != "hr" else ""))
        def handle_endtag(self, t):
            if t in ("script", "style", "noscript", "svg", "nav", "footer"): self.skip = max(0, self.skip - 1)
        def handle_data(self, d):
            if not self.skip: self.out.append(d)
    p = P(); p.feed(text); text = "".join(p.out)
print(re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t]+", " ", text)).strip())
"""


def clip(text: str) -> str:
    if len(text) <= OUTPUT_HEAD + OUTPUT_TAIL:
        return text
    return f"{text[:OUTPUT_HEAD]}\n…（中间省略 {len(text) - OUTPUT_HEAD - OUTPUT_TAIL} 字）…\n{text[-OUTPUT_TAIL:]}"


class TaskTerminal:
    """不是线程安全的入口都由 _lock 排队；方法都是同步的，调用方放到后台线程里跑。"""

    def __init__(self, pool: Any, mcp: Any, *, image: str | None, network: str, note: str = "") -> None:
        self.pool, self.mcp, self.image, self.network, self.note = pool, mcp, image, network, note
        self.name = ""
        self._sent: dict[str, Any] = {}
        self._lock = threading.Lock()

    def _sh(self, script: str, *args: str, data: bytes | None = None, timeout: float = 120.0) -> Any:
        return _docker_cmd(["exec", *(["-i"] if data is not None else []), "-w", "/sandbox/job", self.name, "bash", "-c", script, "sh", *args],
                           input_bytes=data, timeout_s=timeout)

    def _start(self) -> None:
        self.name = self.pool.spawn_container(prefix="ba-term", network=self.network, image=self.image, life_s=7200)
        r = _docker_cmd(["exec", "-i", self.name, "sh", "-c",
                         f"mkdir -p /sandbox/home /sandbox/job && cd /sandbox/job && {_GIT} init -q && cat > /sandbox/.sync/info/exclude"
                         f" && {_GIT} config user.name t && {_GIT} config user.email t@t && {_GIT} config core.fileMode false"
                         " && git config --global --add safe.directory '*'"],
                        input_bytes=_IGNORE.encode(), timeout_s=60)
        if r.returncode != 0:
            raise RuntimeError("终端没有启动成功：" + r.stderr.decode("utf-8", "replace")[-300:])

    def _push(self) -> None:
        """把变过的文件放进容器。"""
        root: Path = self.mcp.worktree_root
        now: dict[str, Any] = {}
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for rel, text in self.mcp._overlay_file_map().items():
                if self.mcp.private.match(rel):
                    continue  # 不许发给 AI 的文件不放进来，在终端里就看不到
                fp = root / rel
                if text is None:
                    st = fp.stat()
                    now[rel] = (st.st_mtime_ns, st.st_size)
                else:
                    now[rel] = hash(text)
                if self._sent.get(rel) == now[rel]:
                    continue
                raw = fp.read_bytes() if text is None else text.encode("utf-8")
                info = tarfile.TarInfo(rel)
                info.size, info.mode = len(raw), 0o755 if raw[:2] == b"#!" else 0o644
                tf.addfile(info, io.BytesIO(raw))
        gone = [rel for rel in self._sent if rel not in now]
        if gone:
            self._sh("xargs -0 rm -f --", data=b"\0".join(g.encode() for g in gone))
        r = self._sh(f"tar -xf - --no-same-owner && {_GIT} add -A && {_GIT} commit -qm sync --allow-empty", data=buf.getvalue(), timeout=300)
        if r.returncode != 0:
            raise RuntimeError("把代码放进终端失败：" + r.stderr.decode("utf-8", "replace")[-300:])
        self._sent = now

    def _pull(self) -> list[str]:
        """把命令改动的文件带回暂存区，返回给 Agent 看的说明。"""
        r = self._sh(f"{_GIT} status --porcelain=v1 -z -uall --no-renames", timeout=120)
        entries = [(e[:2].decode(), e[3:].decode("utf-8", "replace")) for e in r.stdout.split(b"\0") if len(e) > 3]
        changed = [p for s, p in entries if "D" not in s]
        deleted = [p for s, p in entries if "D" in s]
        notes: list[str] = []
        if len(changed) > MAX_FILES:
            notes.append(f"这条命令改动了 {len(changed)} 个文件，太多了，一个都没有带回。生成物请写进 .gitignore，或换个不往仓库里写的目录")
            changed = []
        saved, skipped, denied = [], [], []
        if changed:
            t = self._sh("tar -cf - --null -T -", data=b"\0".join(p.encode() for p in changed), timeout=300)
            with tarfile.open(fileobj=io.BytesIO(t.stdout)) as tf:
                for m in tf:
                    fh = tf.extractfile(m) if m.isfile() else None
                    raw = fh.read() if fh and m.size <= MAX_FILE else None
                    try:
                        text = raw.decode("utf-8") if raw is not None and b"\0" not in raw else None
                    except UnicodeDecodeError:
                        text = None
                    if text is None:
                        skipped.append(m.name)
                        continue
                    try:
                        self.mcp.stage_file_write(m.name, text)
                        self._sent[m.name] = hash(text)
                        saved.append(m.name)
                    except (RiskGateDeniedError, ValueError, OSError) as exc:
                        denied.append(f"{m.name}（{exc}）")
        for rel in deleted:
            try:
                self.mcp.stage_delete(rel)
                self._sent.pop(rel, None)
                saved.append(f"{rel}（删除）")
            except (RiskGateDeniedError, ValueError, OSError) as exc:
                denied.append(f"{rel}（{exc}）")
        for rel in [*skipped, *(d.split("（")[0] for d in denied)]:
            self._sent.pop(rel, None)  # 下次用仓库里的版本盖回去
        if saved:
            notes.append("已带回暂存区：" + "、".join(saved[:30]) + (f" 等 {len(saved)} 个文件" if len(saved) > 30 else ""))
        if skipped:
            notes.append("没有带回（二进制或太大）：" + "、".join(skipped[:10]))
        if denied:
            notes.append("不允许改，已丢弃：" + "、".join(denied[:10]))
        if entries:
            self._sh(f"{_GIT} add -A && {_GIT} commit -qm after --allow-empty", timeout=120)
        return notes

    def run(self, command: str, timeout_s: float) -> str:
        with self._lock:
            if not self.name:
                self._start()
            self._push()
            r = _docker_cmd(["exec", "-w", "/sandbox/job", self.name, "timeout", "-k", "5", str(int(timeout_s)), "bash", "-c", command], timeout_s=timeout_s + 30)
            out = (r.stdout + (b"\n" if r.stdout and r.stderr else b"") + r.stderr).decode("utf-8", "replace").strip()
            flag = f"（超过 {int(timeout_s)} 秒被中止）" if r.returncode in (124, 137) else ""
            tips = self._pull()
            if self.note:  # 依赖没装成，只说一次
                tips.append(f"项目依赖自动安装没成功，可以自己装：\n{self.note[-1200:]}")
                self.note = ""
            return f"exit_code={r.returncode}{flag}\n{clip(out)}" + ("\n\n【平台】" + "\n".join(tips) if tips else "")

    def read_page(self, url: str) -> str:
        with self._lock:
            if not self.name:
                self._start()
            r = _docker_cmd(["exec", self.name, "python", "-c", _READ_PAGE, url], timeout_s=60)
            if r.returncode != 0:
                return "ERROR: 打不开这个网页：" + r.stderr.decode("utf-8", "replace").strip().splitlines()[-1][:300]
            return r.stdout.decode("utf-8", "replace")[:12_000]

    def close(self) -> None:
        with self._lock:
            if self.name:
                try:
                    self.pool._destroy_container_sync(self.name)
                except Exception:  # noqa: BLE001 - 删不掉的到期自己消失
                    log.warning("终端容器没删掉：%s", self.name)
                self.name = ""


def tool_args(raw: Any) -> dict[str, Any]:
    try:
        return json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except ValueError:
        return {}
