"""折叠过期的工具输出，降低 Agent 每一步重发整段对话的真实消耗。

团队模拟里复杂模块后期每一步要重发约 3.5 万 tokens，其中很大一块是早就过期的内容：
同一个文件读了好几遍（每次改完都要重读）、每次跑测试的整段输出。这些旧内容 Agent 不会再用，
却每一步都要再发一遍。

过期的判断：
- read_file：之后又读了同一个文件（读全文，或读同一段），或之后改过这个文件（write_file / replace_in_file）；
- run_tests：之后又跑过测试。

什么时候折叠（第二轮真模型团队模拟后改的）：过期内容早就进了前缀缓存，只按一折计费，折掉它省得很少；
而改动对话前面的内容会让后面整段缓存失效、按全价重算一次。第二轮里每攒 3000 tokens 就折一次，
折得多的任务缓存命中率掉到五成以下（其他任务七成五），计费反而更高。所以现在只在对话已经很长、
过期内容占比也大的时候才折（默认对话超过 2.4 万 tokens 且过期内容超过 8000 tokens、占三成以上），
这时折叠省下的是实打实的上下文窗口，也推迟了更贵的整段摘要压缩。已折叠的保持不变，前缀稳定。
"""

from __future__ import annotations

import json
from typing import Any

from bit_agent.memory.budget import estimate_tokens

FOLD_THRESHOLD_TOKENS = 8000
FOLD_MIN_CONTEXT_TOKENS = 24_000
FOLD_MIN_SHARE = 0.3
READ_STUB = "[旧的读取结果已折叠：这个文件之后又读过或改过，以后面最新的内容为准；需要再看请重新 read_file]"
TEST_STUB = "[旧的测试输出已折叠：之后又跑过测试，以最新一次结果为准]"
_WRITE_TOOLS = {"write_file", "replace_in_file"}


def _field(item: Any, name: str) -> Any:
    return item.get(name) if isinstance(item, dict) else getattr(item, name, None)


def _norm(path: Any) -> str:
    p = str(path or "").replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    return p


def _args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        out = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def stale_call_ids(items: list[Any]) -> set[str]:
    """按上面的规则找出过期的工具调用（只看调用记录，不看输出）。"""
    calls: list[tuple[str, str, dict[str, Any]]] = []
    for it in items:
        if _field(it, "type") == "function_call":
            calls.append((str(_field(it, "call_id") or ""), str(_field(it, "name") or ""), _args(_field(it, "arguments"))))
    stale: set[str] = set()
    for i, (cid, name, args) in enumerate(calls):
        later = calls[i + 1 :]
        if name == "read_file":
            path = _norm(args.get("path"))
            rng = (int(args.get("start_line") or 0), int(args.get("end_line") or 0))
            for _, n2, a2 in later:
                if _norm(a2.get("path")) != path:
                    continue
                r2 = (int(a2.get("start_line") or 0), int(a2.get("end_line") or 0))
                if n2 in _WRITE_TOOLS or (n2 == "read_file" and (r2 == (0, 0) or r2 == rng)):
                    stale.add(cid)
                    break
        elif name == "run_tests" and any(n2 == "run_tests" for _, n2, _ in later):
            stale.add(cid)
    stale.discard("")
    return stale


def fold_stale_outputs(
    items: list[Any],
    folded: set[str],
    *,
    threshold_tokens: int = FOLD_THRESHOLD_TOKENS,
    min_context_tokens: int = FOLD_MIN_CONTEXT_TOKENS,
    min_share: float = FOLD_MIN_SHARE,
) -> list[Any]:
    """返回折叠后的新列表（不改原列表）；folded 是这次运行已经折叠的调用，原地扩充。"""
    stale = stale_call_ids(items)
    pending = stale - folded
    if pending:
        size = 0
        for it in items:
            if _field(it, "type") == "function_call_output" and str(_field(it, "call_id") or "") in pending:
                size += estimate_tokens(str(_field(it, "output") or ""))
        total = sum(estimate_tokens(json.dumps(it, ensure_ascii=False, default=str)) for it in items)
        if size >= threshold_tokens and total >= min_context_tokens and size >= total * min_share:
            folded |= pending
    if not folded:
        return list(items)
    names = {str(_field(it, "call_id") or ""): str(_field(it, "name") or "") for it in items if _field(it, "type") == "function_call"}
    out: list[Any] = []
    for it in items:
        cid = str(_field(it, "call_id") or "")
        if _field(it, "type") == "function_call_output" and cid in folded and isinstance(it, dict):
            stub = TEST_STUB if names.get(cid) == "run_tests" else READ_STUB
            it = {**it, "output": stub}
        out.append(it)
    return out
