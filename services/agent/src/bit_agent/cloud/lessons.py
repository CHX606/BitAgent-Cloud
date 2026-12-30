"""AI 总结的经验怎么变成“待审核的团队规范”。

以前每合并一个任务就新增一条草稿：一个月下来几十条，说的多半是同一两件事，没人看，也就一条都没发布过。
现在按“别人会不会再碰到”来筛：

- 只在一个任务里出现过：先记下来观察（OBSERVED），不打扰人；60 天没再出现就清掉；
- 第二个任务又碰到同一件事：归到同一条并计数，这时才请维护者审核（PENDING_REVIEW）；
- 来自审批人的意见（人已经明确指出来的约定）：直接请维护者审核；
- 和已发布、已经不采纳的说的是同一件事：只计数，不再冒出来。

“是不是同一件事”用文字重合度判断，不调用模型：不花钱，结果也稳定。
"""

from __future__ import annotations

import json
import re
from typing import Any

OBSERVED = "OBSERVED"  # 只出现过一次，还在观察
MERGED = "MERGED"  # 并进了另一条（只在升级旧数据时出现，原文还在）
SAME = 0.3  # 实际数据里，说同一件事的在 0.35 以上，不相干的在 0.17 以下
MAX_SOURCES = 30
KEEP_DAYS = 60

# 交给 Agent 的规范总量：放得下一个团队常用的，又不会把每次调用都撑得很贵
MAX_RULES = 40
MAX_RULE_CHARS = 12_000


def _grams(text: str) -> set[str]:
    text = text.lower()
    out = set(re.findall(r"[a-z0-9_]{2,}", text))
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        out |= {run[i : i + 2] for i in range(len(run) - 1)}
    return out


def _overlap(a: set[str], b: set[str]) -> float:
    # 太短的句子随便撞几个字就很高，分母至少按 6 算
    return len(a & b) / max(6, min(len(a), len(b)))


def similarity(a: dict[str, Any], b: dict[str, Any]) -> float:
    """两条经验说的是不是同一件事：标题和全文各占一半。"""
    whole = lambda x: _grams(f"{x['title']} {x['content']}")  # noqa: E731
    return 0.5 * _overlap(_grams(a["title"]), _grams(b["title"])) + 0.5 * _overlap(whole(a), whole(b))


def closeness(lesson: dict[str, Any], variants: list[dict[str, Any]]) -> float:
    """和一组说法有多像：取最像的两个的平均，免得只跟其中一句沾边就被并进来，越并越杂。"""
    top = sorted((similarity(lesson, v) for v in variants), reverse=True)[:2]
    return sum(top) / len(top) if top else 0.0


def central(variants: list[dict[str, Any]]) -> dict[str, Any]:
    """一组说法里最有代表性的一句：和其他几句最像的那句。"""
    return max(variants, key=lambda v: sum(similarity(v, o) for o in variants if o is not v))


def sources_of(row: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        got = json.loads(row.get("sources_json") or "[]")
    except ValueError:
        got = []
    return got if isinstance(got, list) else []


def _human_wording(row: dict[str, Any]) -> bool:
    return row.get("origin") != "agent" or int(row.get("version") or 1) > 1


def find_same(lesson: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    best, score = None, SAME
    for r in rows:
        # 人写的、人改过措辞的，也直接和正文比
        s = max(closeness(lesson, sources_of(r)), similarity(lesson, r) if _human_wording(r) else 0.0)
        if s >= score:
            best, score = r, s
    return best


def applied(memories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """真正会交给 Agent 的规范：已发布的，按最近更新排，超出总量的不给（页面会标出来）。"""
    out: list[dict[str, Any]] = []
    used = 0
    for m in memories:
        if m["tier"] != "project_shared" or m["status"] != "PUBLISHED":
            continue
        used += len(m["title"]) + len(m["content"])
        if len(out) >= MAX_RULES or (out and used > MAX_RULE_CHARS):
            break
        out.append(m)
    return out
