"""全自动跑一轮团队模拟（无人值守），用来对比平台改进前后的效果。

    python -m benchmarks.team_sim.auto            # 需要先启动 sim_app（端口 18300），库和工作目录要是全新的

和第一轮手动模拟的流程一样：技术负责人派任务 → 按规则找审批人 → 验收 → 合并，冲突就让发起人“同步主干”；
测试团队跑黑盒验收，失败用例作为缺陷任务退回 BitAgent 修复，再回归。区别是“人”的动作由这里的规则代替：

- 审批人：看平台核对，有冲突标记或疑似密钥就要求修改，否则按规则批准（不做人工代码评审，所以返工次数会比第一轮少）；
- 验收没通过：把失败原因发给 Agent 返工；验收环境出错先“重跑验收”一次；
- 任务中断（超预算、步数用完）：发“接着做”，从草稿续做；
- 每个任务最多返工 MAX_FIXES 次，超过就放弃（记入结果）。

进度打印到标准输出，最后把逐任务统计和用量报表写进 workspaces_runtime/team_sim/auto_summary.json。
"""

from __future__ import annotations

import json
import re
import sys
import time
from typing import Any

from benchmarks.team_sim import sim
from benchmarks.team_sim.team import COMMON, PROJECT_ID, TEAM, WAVES

LEAD = TEAM[0][0]
BUSY = {"QUEUED", "RUNNING", "RESUMING", "VERIFYING"}
MAX_FIXES = 5
POLL_S = 20
WAVE_LIMIT_S = 3 * 3600
EXTRA_SETTINGS = {"allow_test_edits": True, "daily_token_budget": 20_000_000}


def _post(st: dict[str, Any], user: str, path: str, body: Any = None) -> Any:
    return sim.call(st, user, "POST", path, body if body is not None else {})


def _msg(st: dict[str, Any], key: str, text: str, kind: str) -> str:
    t = st["tasks"][key]
    out = _post(st, t["creator"], f"/api/v1/tasks/{t['task_id']}/messages", {"content": text})
    t.setdefault(kind, 0)
    t[kind] += 1
    sim.log(st, t["creator"], f"[{key}] {kind}（{out['mode']}）：{text[:90]}")
    sim.save(st)
    return str(out["mode"])


def _approve(st: dict[str, Any], key: str, a: dict[str, Any]) -> None:
    for u in sim.needed_reviewers(st, key):
        d = sim.detail(st, key, u)
        cur = sim.pending_approval(d)
        if not cur:
            return
        _post(st, u, f"/api/v1/approvals/{cur['approval_id']}/decide",
              {"expected_version": cur["version"], "decision": "APPROVED", "comment": "平台核对无异常，符合规格，同意。",
               "background": True})
        st["tasks"][key]["history"].append({"who": u, "decision": "APPROVED", "at": time.time()})
        sim.log(st, u, f"批准 [{key}]")
    sim.save(st)


def act(st: dict[str, Any], key: str) -> str:
    """推进一个任务一步，返回 merged / abandoned / busy。"""
    t = st["tasks"][key]
    if t.get("merged"):
        return "merged"
    if t.get("abandoned"):
        return "abandoned"
    d = sim.detail(st, key)
    task = d["task"]
    status = task["status"]
    if status in BUSY:
        return "busy"
    if status == "CANCELLED":
        t["abandoned"] = "任务被关闭"
        return "abandoned"
    if t.get("fixes", 0) >= MAX_FIXES and status in {"FAILED", "WAITING_APPROVAL"} and not sim.pending_approval(d):
        t["abandoned"] = f"返工 {MAX_FIXES} 次仍未完成：{task.get('error_message') or status}"
        sim.log(st, LEAD, f"放弃 [{key}]：{t['abandoned'][:120]}")
        sim.save(st)
        return "abandoned"
    if status == "WAITING_APPROVAL":
        a = sim.pending_approval(d)
        if not a:
            return "busy"
        facts = (a.get("review") or {}).get("facts") or {}
        problems = []
        if facts.get("conflict_markers"):
            problems.append("这些文件还有冲突标记：" + "、".join(facts["conflict_markers"]))
        blocked = [f"{s['path']} 第 {s['line']} 行" for s in facts.get("secrets") or [] if s.get("level") == "block"]
        if blocked:
            problems.append("疑似真实密钥：" + "、".join(blocked))
        if problems and t.get("fixes", 0) < MAX_FIXES:
            t["fixes"] = t.get("fixes", 0) + 1
            _msg(st, key, "审批意见：" + "；".join(problems) + "。请处理后重新提交。", "review_changes")
            return "busy"
        _approve(st, key, a)
        return "busy"
    if status == "SUCCEEDED":
        sim.merge(st, key, LEAD)
        if t.get("merged"):
            return "merged"
        if t.get("syncs", 0) >= MAX_FIXES:
            t["abandoned"] = "多次同步主干仍合并冲突"
            return "abandoned"
        _msg(st, key, "同步主干", "syncs")
        return "busy"
    if status == "FAILED":
        err = str(task.get("error_message") or "")
        if t.get("fixes", 0) >= MAX_FIXES:
            t["abandoned"] = f"返工 {MAX_FIXES} 次仍失败：{err[:200]}"
            sim.log(st, LEAD, f"放弃 [{key}]：{t['abandoned']}")
            sim.save(st)
            return "abandoned"
        if err.startswith("验收出错") and not t.get("reverified"):
            t["reverified"] = True
            _post(st, t["creator"], f"/api/v1/tasks/{t['task_id']}/reverify")
            sim.log(st, t["creator"], f"[{key}] 重跑验收")
            sim.save(st)
            return "busy"
        t["fixes"] = t.get("fixes", 0) + 1
        if err.startswith(("验收未通过", "验收出错")):
            _msg(st, key, f"自动验收没通过：{err[:600]}。请先跑全部测试看清报错，修好后重新提交。", "verify_fixes")
        else:
            _msg(st, key, f"上一轮中断了（{err[:200]}）。请接着把任务做完。", "resumes")
        return "busy"
    return "busy"


def drive(st: dict[str, Any], keys: list[str], label: str) -> None:
    t0 = time.time()
    while time.time() - t0 < WAVE_LIMIT_S:
        states = {}
        for key in keys:
            try:
                states[key] = act(st, key)
            except Exception as exc:  # noqa: BLE001 - 网络抖动等，下一轮再试
                sim.log(st, "driver", f"[{key}] 出错：{str(exc)[:200]}")
                states[key] = "busy"
        if all(v != "busy" for v in states.values()):
            sim.log(st, "driver", f"{label} 完成：{states}")
            return
        time.sleep(POLL_S)
    sim.log(st, "driver", f"{label} 超时，未完成：{[k for k in keys if not st['tasks'][k].get('merged')]}")


def qa_round(st: dict[str, Any], label: str) -> list[tuple[str, str]]:
    sim.qa(st, label)
    out = (sim.RUN / f"qa_{label}.txt").read_text(encoding="utf-8")
    fails = []
    for ln in out.splitlines():
        m = re.match(r"^FAILED \S*::(\S+)(?: - (.*))?$", ln)
        if m:
            fails.append((m.group(1), (m.group(2) or "")[:300]))
    last = out.strip().splitlines()[-1] if out.strip() else ""
    st.setdefault("qa", []).append({"label": label, "summary": last, "failed": [f for f, _ in fails]})
    sim.log(st, "qa_zhang", f"验收 {label}：{last}")
    sim.save(st)
    return fails


def file_bugs(st: dict[str, Any], fails: list[tuple[str, str]], round_no: int) -> list[str]:
    keys = []
    # 同一模块的失败放进一个缺陷任务（按用例名前缀分组），最多 5 个任务
    groups: dict[str, list[tuple[str, str]]] = {}
    for name, msg in fails:
        prefix = name.split("_")[1] if name.count("_") >= 2 else name
        groups.setdefault(prefix, []).append((name, msg))
    for i, (prefix, items) in enumerate(list(groups.items())[:5], start=1):
        key = f"bug{round_no}_{i}"
        lines = "\n".join(f"- {n}：{m}" for n, m in items)
        goal = (COMMON + "\n测试团队按 docs/PRD.md 写的黑盒验收用例发现以下失败（验收用例不提供源码，只给失败信息）：\n"
                + lines + "\n请对照 PRD 找出产品代码的问题并修复，为每个问题补一条回归测试。不要为了迎合用例去改 PRD 没写的行为。")
        sim.create_task(st, key, "qa_zhang", f"QA 第 {round_no} 轮缺陷：{prefix} 相关 {len(items)} 个用例失败", goal)
        keys.append(key)
    return keys


def summary(st: dict[str, Any], started: float) -> dict[str, Any]:
    rows = []
    for key, t in st["tasks"].items():
        d = sim.detail(st, key, LEAD)
        task = d["task"]
        raw_in = raw_out = cached = billable = calls = 0
        for s in d.get("spans") or []:
            if s.get("span_kind") not in {"LLM_CALL", "SUBAGENT_LLM_CALL"}:
                continue
            attrs = s.get("attributes") or {}
            raw_in += int(attrs.get("input_tokens") or 0)
            raw_out += int(attrs.get("output_tokens") or 0)
            cached += int(attrs.get("cached_tokens") or 0)
            billable += int(attrs.get("billable_tokens", s.get("tokens_used") or 0) or 0)
            calls += 1
        metrics = [e["payload"] for e in d.get("events") or [] if e["event_type"] == "AGENT_LOOP_FINISHED"]
        rows.append({
            "key": key, "title": t["title"], "status": task["status"], "merged": bool(t.get("merged")),
            "abandoned": t.get("abandoned"), "raw_tokens": raw_in + raw_out, "input_tokens": raw_in, "cached_tokens": cached,
            "billable_tokens": billable, "llm_calls": calls, "steps": task.get("steps_used"),
            "patch_versions": len(d.get("approvals") or []), "approvals": len(t.get("history") or []),
            "verify_fixes": t.get("verify_fixes", 0), "resumes": t.get("resumes", 0), "syncs": t.get("syncs", 0),
            "review_changes": t.get("review_changes", 0), "conflicts": t.get("conflicts", 0),
            "folded_outputs": sum(int(m.get("folded_outputs") or 0) for m in metrics),
            "submit_rejections": sum(int(m.get("submit_rejections") or 0) for m in metrics),
        })
    usage = sim.call(st, LEAD, "GET", f"/api/v1/projects/{PROJECT_ID}/usage?days=7")
    out = {
        "elapsed_min": round((time.time() - started) / 60, 1),
        "tasks": rows,
        "totals": {
            "raw_tokens": sum(r["raw_tokens"] for r in rows),
            "billable_tokens": sum(r["billable_tokens"] for r in rows),
            "cached_tokens": sum(r["cached_tokens"] for r in rows),
            "input_tokens": sum(r["input_tokens"] for r in rows),
            "merged": sum(1 for r in rows if r["merged"]),
            "abandoned": sum(1 for r in rows if r["abandoned"]),
        },
        "qa": st.get("qa", []),
        "usage_report": usage,
    }
    (sim.RUN / "auto_summary.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    started = time.time()
    st = sim.load()
    if not st.get("tasks"):
        sim.setup()  # 已经跑过一部分（中途停了再接着跑）就不重复初始化
        st = sim.load()
    sim.call(st, LEAD, "PATCH", f"/api/v1/projects/{PROJECT_ID}/settings", EXTRA_SETTINGS)
    sim.log(st, LEAD, f"开启：{EXTRA_SETTINGS}（第一轮中途才打开的设置，这次一开始就打开）")
    for wave in sorted(WAVES):
        for key, user, title, goal in WAVES[wave]:
            if key not in st["tasks"]:
                sim.create_task(st, key, user, title, goal)
        drive(st, [k for k, *_ in WAVES[wave]], f"阶段 {wave}")
        st = sim.load()
    for round_no in (1, 2):
        fails = qa_round(st, f"auto{round_no}")
        if not fails:
            break
        keys = file_bugs(st, fails, round_no)
        drive(st, keys, f"QA 第 {round_no} 轮缺陷修复")
        st = sim.load()
    else:
        qa_round(st, "auto3")
    out = summary(st, started)
    print(json.dumps(out["totals"], ensure_ascii=False))
    print("用时（分钟）：", out["elapsed_min"], "；验收：", [q["summary"] for q in out["qa"]])


if __name__ == "__main__":
    main()
