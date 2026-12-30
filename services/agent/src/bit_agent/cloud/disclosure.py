"""代码发去了哪里：给公司看得见、管得住。

- 只有 Agent 干活时读到的内容会发给模型，不会打包上传仓库；平台没有任何统计或上报；
- 项目可以列出“不许发给 AI”的目录：读文件、搜索、拆需求的资料里都没有它们，终端里也不会放进去；
  跑测试还需要它们，测试输出里凡是和这些文件里的某一行相同的，都换成一句说明；
- 每个任务读过哪些文件、终端输出了多少内容、发给了哪个模型，都从事件记录里算出来，随时能查。
"""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlparse

from bit_agent.cloud.approval_policy import path_matches

HIDDEN = "（已隐藏：这一行来自不许发给 AI 的文件）"
DENIED = "这个文件被项目设为不许发给 AI，不能读取或修改。需要用到里面的内容时，用 ask_team 请团队成员说明接口怎么用"
_MARK = re.compile(r"^(?:(?:E|>)\s+|\d+\s*[:|\t]\s*|[+-])+")
_AT = re.compile(r"^\S+?:\d+(?::\d+)?:\s*")
# 会把内容往外送的命令：不拦，但在记录里标出来
_OUTBOUND = re.compile(
    r"\bcurl\b[^|;&\n]*(?:\s(?:-d|-F|-T|--data\S*|--form\S*|--upload-file|--json)\b|\s-X\s*(?:POST|PUT|PATCH))|\bwget\b[^|;&\n]*--post|"
    r"\bgit\s+push\b|\b(?:scp|rsync|sftp|ftp|nc|ncat|telnet)\s|\b(?:npm|pnpm|yarn)\s+publish\b|\btwine\s+upload\b|\brequests\.(?:post|put)\b"
)


def parse_patterns(raw: str) -> list[str]:
    return [x for x in (ln.strip() for ln in (raw or "").splitlines()) if x and not x.startswith("#")]


class PrivateFiles:
    """某个工作区里不许发给 AI 的文件。没设置时什么都不做。"""

    def __init__(self, raw: str, root: Path) -> None:
        self.patterns, self.root = parse_patterns(raw), root
        self._lines: set[str] | None = None

    def __bool__(self) -> bool:
        return bool(self.patterns)

    def match(self, rel: str) -> bool:
        return any(path_matches(p, rel) for p in self.patterns)

    def redact(self, text: str) -> str:
        """测试报错会带出源代码：把来自这些文件的行换掉。"""
        if not self.patterns or not text:
            return text
        if self._lines is None:
            self._lines = set()
            for fp in self.root.rglob("*"):
                rel = fp.relative_to(self.root).as_posix()
                if fp.is_file() and not rel.startswith(".git/") and self.match(rel) and fp.stat().st_size <= 2_000_000:
                    self._lines.update(s for ln in fp.read_text(encoding="utf-8", errors="replace").splitlines() if len(s := ln.strip()) >= 6)
        out = []
        for ln in text.split("\n"):
            bare = re.sub(r"\x1b\[[0-9;]*m", "", ln).strip()
            forms = {bare, _MARK.sub("", bare).strip(), _AT.sub("", bare).strip()}
            out.append(HIDDEN if forms & self._lines else ln)
        return "\n".join(out)


def model_info() -> dict[str, Any]:
    """现在配置的模型和地址。只给主机名，不给密钥和完整网址。"""
    host = (urlparse(os.getenv("BASE_URL", "").strip()).hostname or "").lower()
    inside = host in {"localhost"} or ("." not in host and bool(host)) or host.endswith((".local", ".internal", ".lan", ".intranet", ".corp"))
    try:
        ip = ipaddress.ip_address(host)
        inside = ip.is_private or ip.is_loopback
    except ValueError:
        pass
    return {"model": os.getenv("MODEL", "").strip(), "host": host, "internal": inside, "configured": bool(host and os.getenv("API_KEY", "").strip())}


def files_seen(tool: str, args: Any, result: str, known: set[str]) -> list[str]:
    """这次工具调用的结果里，带出了哪些仓库文件的内容。"""
    if result.startswith(("DENIED", "ERROR")):
        return []
    try:
        a = json.loads(args) if isinstance(args, str) else dict(args or {})
    except ValueError:
        a = {}
    if tool == "read_file":
        return [str(a.get("path") or "").removeprefix("./")]
    if tool == "search_code":
        return sorted({m[1] for ln in result.splitlines() if (m := re.match(r"^(.+?):\d+: ", ln))})[:100]
    if tool in {"run_command", "run_tests"}:
        text = f"{a.get('command') or ''}\n{result[:20_000]}"
        return sorted({t for w in re.findall(r"[\w./@+\-\[\]]+", text) if (t := w.removeprefix("./").rstrip(".")) in known})[:100]
    return []


def summary(events: list[dict[str, Any]]) -> dict[str, Any]:
    """一个任务发给模型过什么。"""
    models: dict[tuple[str, str], str] = {}
    files: dict[str, dict[str, Any]] = {}
    outputs = chars = 0
    calls: dict[str, Any] = {}
    outbound: list[dict[str, str]] = []
    for e in events:
        p, kind = e.get("payload") or {}, e["event_type"]
        if kind == "TOOL_CALL":
            calls[str(p.get("call_id") or "")] = p.get("args")
        if kind == "MODEL_USED":
            models.setdefault((str(p.get("model") or ""), str(p.get("host") or "")), str(e["created_at"]))
        elif kind == "TOOL_CALL" and p.get("tool") == "run_command":
            cmd = str((p.get("args") or {}).get("command") or "")
            if _OUTBOUND.search(cmd):
                outbound.append({"command": cmd[:300], "at": str(e["created_at"])})
        elif kind == "TOOL_RESULT":
            tool = str(p.get("tool") or "")
            seen = p.get("files")
            if seen is None and p.get("status", "ok") == "ok":  # 老记录里没有这一项：按当时的参数和结果推算
                seen = files_seen(tool, calls.get(str(p.get("call_id") or "")), str(p.get("preview") or ""), set())
            for f in seen or []:
                item = files.setdefault(f, {"path": f, "times": 0, "how": tool})
                item["times"] += 1
                if tool == "read_file":
                    item["how"] = tool
            if tool in {"run_command", "run_tests"}:
                outputs += 1
                chars += int(p.get("chars") or 0)
    return {
        "models": [{"model": m, "host": h, "since": at} for (m, h), at in models.items()],
        "files": sorted(files.values(), key=lambda x: x["path"]),
        "outputs": outputs, "output_chars": chars, "outbound": outbound[:50],
    }
