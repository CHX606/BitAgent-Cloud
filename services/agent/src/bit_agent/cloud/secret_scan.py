"""扫描 Agent 新写进代码的密钥和敏感信息。

企业里最怕的事之一：AI 把一个真实的访问密钥、私钥写进代码，合并后进了 git 历史，再也删不干净。
只看“新增的行”（仓库里原来就有的不算 Agent 的账），分两档：

- 确定（block）：服务商格式明确的密钥（云厂商访问密钥、GitHub / Slack / OpenAI 类令牌、私钥块），
  Agent 提交时直接拒收；
- 可疑（warn）：形如 password = "一长串" 的硬编码，测试文件和明显的占位符不算，只在审批面板提醒。

报告里只给出打码后的片段，不回显完整密钥。
"""

from __future__ import annotations

import re
from typing import Any

_BLOCK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("私钥", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED |PGP )?PRIVATE KEY(?: BLOCK)?-----")),
    ("AWS 访问密钥", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub 令牌", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})\b")),
    ("GitLab 令牌", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b")),
    ("Slack 令牌", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b")),
    ("模型服务 API 密钥", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{32,}\b")),
    ("Google API 密钥", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
]
_WARN_PATTERN = re.compile(
    r"""(?ix)
    \b(password|passwd|pwd|secret|api[_-]?key|access[_-]?key|auth[_-]?token|private[_-]?key|client[_-]?secret)\b
    \s*[:=]\s*
    (["'])(?P<val>[^"'\s]{12,})\2
    """
)
_PLACEHOLDER_HINTS = ("example", "xxxx", "changeme", "change_me", "your_", "your-", "<", "${", "{{", "dummy", "placeholder", "test", "fake", "sample")


def _is_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return path.startswith("tests/") or "/tests/" in path or name.startswith("test_") or name.endswith(("_test.py", ".test.ts", ".spec.ts"))


def _mask(s: str) -> str:
    return s[:4] + "****" if len(s) > 8 else "****"


def scan_lines(path: str, lines: list[tuple[int, str]]) -> list[dict[str, Any]]:
    """lines：(行号, 内容)，只传新增的行。"""
    hits: list[dict[str, Any]] = []
    for no, line in lines:
        for kind, pat in _BLOCK_PATTERNS:
            m = pat.search(line)
            if m:
                hits.append({"path": path, "line": no, "kind": kind, "level": "block", "preview": _mask(m.group(0))})
                break
        else:
            if _is_test_path(path):
                continue
            m = _WARN_PATTERN.search(line)
            if m and not any(h in m.group("val").lower() for h in _PLACEHOLDER_HINTS):
                hits.append({"path": path, "line": no, "kind": f"硬编码的 {m.group(1)}", "level": "warn",
                             "preview": _mask(m.group("val"))})
    return hits


def scan_new_content(path: str, new_text: str, old_text: str | None) -> list[dict[str, Any]]:
    """比较改前改后，只扫新出现的行。"""
    old = set((old_text or "").splitlines())
    added = [(i, ln) for i, ln in enumerate(new_text.splitlines(), start=1) if ln not in old]
    return scan_lines(path, added)


def scan_unified_diff(path: str, diff: str) -> list[dict[str, Any]]:
    added: list[tuple[int, str]] = []
    new_no = 0
    in_hunk = False
    for ln in diff.split("\n"):
        m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)", ln)
        if m:
            new_no, in_hunk = int(m.group(1)), True
            continue
        # 文件头只在第一个 @@ 之前；正文里以 ++ 开头的新增行也要扫。反斜杠行是“末尾没有换行”的说明，不占行号
        if not in_hunk or ln.startswith("\\"):
            continue
        if ln.startswith("+"):
            added.append((new_no, ln[1:]))
            new_no += 1
        elif not ln.startswith("-"):
            new_no += 1
    return scan_lines(path, added)
