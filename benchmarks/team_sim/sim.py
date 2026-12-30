"""团队模拟驱动：每个人用自己的账号走 BitAgent 的真实 HTTP 接口。

    python -m benchmarks.team_sim.sim setup
    python -m benchmarks.team_sim.sim wave 0            # 按 team.WAVES 派任务并等到停下
    python -m benchmarks.team_sim.sim show <key> [--diff]
    python -m benchmarks.team_sim.sim review <key> <user> approve|reject "意见"
    python -m benchmarks.team_sim.sim msg <key> <user> "意见"     # 返工
    python -m benchmarks.team_sim.sim merge <key> <user>
    python -m benchmarks.team_sim.sim task <key> <user> "标题" <goal 文件>
    python -m benchmarks.team_sim.sim export <dir>       # 导出主干给测试团队
    python -m benchmarks.team_sim.sim notifs <user>
    python -m benchmarks.team_sim.sim report

状态（各人的令牌、任务号、时间线）存在 workspaces_runtime/team_sim/state.json。
"""

from __future__ import annotations

import json
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
from typing import Any

import httpx

from benchmarks.team_sim.team import APPROVAL_RULES, PROJECT_ID, PROJECT_NAME, PROJECT_SETTINGS, TEAM, WAVES

ROOT = Path(__file__).resolve().parents[2]
RUN = ROOT / "workspaces_runtime" / "team_sim"
STATE = RUN / "state.json"
BASE = "http://127.0.0.1:18300"
RESTING = {"WAITING_APPROVAL", "SUCCEEDED", "FAILED", "CANCELLED"}


def load() -> dict[str, Any]:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"tokens": {}, "tasks": {}, "log": []}


def save(st: dict[str, Any]) -> None:
    STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def log(st: dict[str, Any], who: str, what: str) -> None:
    st["log"].append({"t": time.strftime("%H:%M:%S"), "who": who, "what": what})
    print(f"[{time.strftime('%H:%M:%S')}] {who}: {what}", flush=True)


def call(st: dict[str, Any], user: str, method: str, path: str, body: Any = None, timeout: float = 900) -> Any:
    headers = {"Authorization": f"Bearer {st['tokens'][user]}"} if user in st["tokens"] else {}
    r = httpx.request(method, BASE + path, json=body, headers=headers, timeout=timeout)
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path} -> {r.status_code}: {r.text[:400]}")
    return r.json()


def login(st: dict[str, Any], user: str) -> None:
    r = httpx.post(BASE + "/api/v1/auth/login",
                   json={"username": user, "password": st["password"], "token_in_body": True}, timeout=30)
    r.raise_for_status()
    st["tokens"][user] = r.json()["token"]


def setup() -> None:
    st = load()
    st["password"] = st.get("password") or secrets.token_urlsafe(12)
    lead = TEAM[0][0]
    # 产品经理的需求仓库
    prd = RUN / "prd_repo"
    if not (prd / ".git").exists():
        shutil.copytree(Path(__file__).parent / "seed", prd, dirs_exist_ok=True)
        for cmd in (["init", "-b", "main"], ["-c", "core.autocrlf=false", "add", "-A"],
                    ["-c", "user.name=钱晨", "-c", "user.email=pm@example.com", "commit", "-m", "docs: 需求文档 v1.0"]):
            subprocess.run(["git", "-C", str(prd), *cmd], check=True, capture_output=True)
    methods = httpx.get(BASE + "/api/v1/auth/methods", timeout=30).json()
    if methods.get("needs_setup"):
        httpx.post(BASE + "/api/v1/auth/setup", json={"username": lead, "display_name": TEAM[0][1],
                                                       "password": st["password"]}, timeout=30).raise_for_status()
        log(st, lead, "首次安装，创建管理员账号")
    login(st, lead)
    try:
        call(st, lead, "POST", "/api/v1/projects", {"project_id": PROJECT_ID, "name": PROJECT_NAME,
                                                    "source_repo": str(prd)})
        log(st, lead, f"导入需求仓库，建项目 {PROJECT_ID}")
    except RuntimeError as exc:
        if "409" not in str(exc) and "已存在" not in str(exc):
            raise
    for user, name, title, role in TEAM[1:]:
        try:
            call(st, lead, "POST", f"/api/v1/projects/{PROJECT_ID}/members",
                 {"username": user, "display_name": f"{name}（{title}）", "role": role, "initial_password": st["password"]})
        except RuntimeError as exc:
            if "已" not in str(exc):
                raise
        login(st, user)
    log(st, lead, f"添加 {len(TEAM) - 1} 名成员")
    existing = call(st, lead, "GET", f"/api/v1/projects/{PROJECT_ID}/approval-rules")
    have = {r["pattern"] for r in (existing.get("rules") if isinstance(existing, dict) else existing) or []}
    for rule in APPROVAL_RULES:
        if rule["pattern"] not in have:
            call(st, lead, "POST", f"/api/v1/projects/{PROJECT_ID}/approval-rules", rule)
    log(st, lead, f"配置 {len(APPROVAL_RULES)} 条审批规则")
    proj = call(st, lead, "GET", f"/api/v1/overview?project_id={PROJECT_ID}")["project"]
    log(st, lead, f"项目默认：每日预算 {proj.get('daily_token_budget')}，每任务步数 {proj.get('max_steps_per_task')}，"
                  f"每任务 token {proj.get('task_token_budget')}，测试命令 {proj.get('test_command') or '(自动)'}")
    call(st, lead, "PATCH", f"/api/v1/projects/{PROJECT_ID}/settings", PROJECT_SETTINGS)
    log(st, lead, f"按模块规模调整项目设置：{PROJECT_SETTINGS}")
    save(st)


def create_task(st: dict[str, Any], key: str, user: str, title: str, goal: str) -> None:
    res = call(st, user, "POST", "/api/v1/tasks", {"project_id": PROJECT_ID, "title": title, "goal": goal,
                                                    "run_in_background": True})
    tid = res["task"]["task_id"]
    st["tasks"][key] = {"task_id": tid, "creator": user, "title": title, "created": time.time(), "history": []}
    log(st, user, f"派任务 [{key}] {title} -> {tid}")
    save(st)


def detail(st: dict[str, Any], key: str, user: str | None = None) -> dict[str, Any]:
    t = st["tasks"][key]
    return call(st, user or t["creator"], "GET", f"/api/v1/tasks/{t['task_id']}")


def wait(st: dict[str, Any], keys: list[str], limit_s: float = 3600) -> None:
    t0 = time.time()
    pending = set(keys)
    while pending and time.time() - t0 < limit_s:
        for key in sorted(pending):
            d = detail(st, key)
            if d["task"]["status"] in RESTING:
                pending.discard(key)
                st["tasks"][key]["rested"] = time.time()
                summarize(st, key, d)
        if pending:
            time.sleep(10)
    save(st)


def pending_approval(d: dict[str, Any]) -> dict[str, Any] | None:
    for a in d.get("approvals") or []:
        if a["status"] == "PENDING":
            return a
    return None


def summarize(st: dict[str, Any], key: str, d: dict[str, Any] | None = None, show_diff: bool = False) -> None:
    d = d or detail(st, key)
    task = d["task"]
    print(f"\n=== [{key}] {task['title']}  状态 {task['status']}  token {task.get('tokens_used')}  步数 {task.get('steps_used')}")
    if task.get("error_message"):
        print("  错误：", task["error_message"][:300])
    a = pending_approval(d) or ((d.get("approvals") or [None])[0])
    if a:
        diffs = a.get("file_diffs") or []
        print(f"  补丁 {a['approval_id']} v{a['version']} {a['status']}：" +
              ", ".join(f"{x['path']}(+{x['added_lines']}/-{x['removed_lines']})" for x in diffs))
        print("  Agent 总结：", (a.get("summary") or "")[:600].replace("\n", " "))
        rv = a.get("review") or {}
        if rv:
            print("  审批进度：", json.dumps({k: rv.get(k) for k in ("satisfied", "rules", "can_review", "reason") if k in rv},
                                       ensure_ascii=False)[:700])
        if show_diff:
            for x in diffs:
                print(f"\n----- {x['path']}\n{x.get('diff') or x.get('unified_diff') or ''}")
    ev = [e for e in d.get("events") or [] if e["event_type"] in {"VERIFICATION_RESULT", "BASELINE_DIFF", "MERGED",
                                                                    "MERGE_CONFLICT", "TASK_FAILED", "USER_MESSAGE"}]
    for e in ev[-4:]:
        print(f"  事件 {e['event_type']}: {json.dumps(e.get('payload'), ensure_ascii=False)[:300]}")


def review(st: dict[str, Any], key: str, user: str, decision: str, comment: str) -> None:
    d = detail(st, key, user)
    a = pending_approval(d)
    if not a:
        raise SystemExit(f"[{key}] 没有待审批补丁")
    dec = "APPROVED" if decision.startswith("a") else "REJECTED"
    t0 = time.time()
    out = call(st, user, "POST", f"/api/v1/approvals/{a['approval_id']}/decide",
               {"expected_version": a["version"], "decision": dec, "comment": comment})
    task = out.get("task") or {}
    diff = out.get("baseline_diff") or {}
    st["tasks"][key]["history"].append({"who": user, "decision": dec, "at": time.time()})
    log(st, user, f"{'批准' if dec == 'APPROVED' else '驳回'} [{key}]：{comment}  -> 任务 {task.get('status')}"
                  + (f"，验收 {diff.get('verdict')}（{time.time() - t0:.0f}s）" if diff else ""))
    if diff.get("new_regressions"):
        print("  新增失败：", diff["new_regressions"][:8])
    save(st)


def message(st: dict[str, Any], key: str, user: str, text: str) -> None:
    t = st["tasks"][key]
    out = call(st, user, "POST", f"/api/v1/tasks/{t['task_id']}/messages", {"content": text})
    log(st, user, f"给 [{key}] 留言（{out['mode']}）：{text[:80]}")
    save(st)
    if out["mode"] in {"revise", "sync"}:
        time.sleep(3)
        wait(st, [key])


def merge(st: dict[str, Any], key: str, user: str) -> None:
    t = st["tasks"][key]
    try:
        out = call(st, user, "POST", f"/api/v1/tasks/{t['task_id']}/merge", {})
        rep = out.get("merge_report") or {}
        if rep.get("merged"):
            t["merged"] = time.time()
            log(st, user, f"合并 [{key}] 进 main：{(rep.get('merged_commit') or '')[:10]}")
        else:
            t.setdefault("conflicts", 0)
            t["conflicts"] += 1
            log(st, user, f"合并 [{key}] 冲突：{rep.get('conflicting_files')}")
    except RuntimeError as exc:
        log(st, user, f"合并 [{key}] 失败：{exc}")
    save(st)


def needed_reviewers(st: dict[str, Any], key: str) -> list[str]:
    """按审批规则挑审批人：指定了人的规则选第一个还没投票、也不是发起人的；任意维护者的规则由技术负责人或架构师补。"""
    d = detail(st, key)
    a = pending_approval(d)
    if not a:
        return []
    creator = st["tasks"][key]["creator"]
    picked: list[str] = []
    for req in a["review"]["requirements"]:
        if req["satisfied"]:
            continue
        pool = req["approver_ids"] or ["arch_huang", "arch_he", "lead_wang"]
        need = req["required"] - len(req["approved_by"])
        for u in pool:
            if need <= 0:
                break
            if u != creator and u not in req["approved_by"]:
                if u not in picked:
                    picked.append(u)
                need -= 1
    return picked


def ship(st: dict[str, Any], key: str, comment: str) -> None:
    """走完：按规则找审批人批准 -> 合并；合并冲突就让发起人同步主干，Agent 解决后再审批、合并（最多 2 次）。"""
    for _ in range(3):
        d = detail(st, key)
        a = pending_approval(d)
        if a:
            bad = [p for p, t in (a.get("patched_files") or {}).items() if "<<<<<<<" in t or ">>>>>>>" in t]
            if bad:
                raise SystemExit(f"[{key}] 补丁里还有冲突标记：{bad}，不能批准")
            for u in needed_reviewers(st, key):
                review(st, key, u, "approve", comment)
        if detail(st, key)["task"]["status"] != "SUCCEEDED":
            summarize(st, key)
            raise SystemExit(f"[{key}] 审批后没有验收通过，需要人工处理")
        merge(st, key, TEAM[0][0])
        if st["tasks"][key].get("merged"):
            return
        message(st, key, st["tasks"][key]["creator"], "同步主干")
    raise SystemExit(f"[{key}] 多次同步主干后仍未合并")


def export(st: dict[str, Any], dest: str) -> None:
    proj = call(st, TEAM[0][0], "GET", f"/api/v1/overview?project_id={PROJECT_ID}")["project"]
    out = Path(dest)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    arc = subprocess.run(["git", "-C", proj["repo_path"], "archive", "main"], capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(out)], input=arc, check=True)
    head = subprocess.run(["git", "-C", proj["repo_path"], "log", "--oneline", "-12", "main"], capture_output=True,
                          text=True, encoding="utf-8").stdout
    print(head)


def qa(st: dict[str, Any], label: str) -> None:
    """测试团队：导出主干，放入黑盒验收用例，在断网沙箱里跑，结果存档。"""
    dest = RUN / f"qa_{label}"
    export(st, str(dest))
    (dest / "acceptance").mkdir(exist_ok=True)
    shutil.copy(Path(__file__).parent / "acceptance" / "test_acceptance.py", dest / "acceptance" / "test_acceptance.py")
    proc = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1",
         "-v", f"{dest}:/w:ro", "-w", "/w", "bitagent-sandbox:py-node", "python", "-m", "pytest", "-q", "-p",
         "no:cacheprovider", "-rf", "--tb=line", "acceptance"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
    out = proc.stdout + proc.stderr
    (RUN / f"qa_{label}.txt").write_text(out, encoding="utf-8")
    lines = out.splitlines()
    print(chr(10).join([l for l in lines if l.startswith(("FAILED", "ERROR"))][:80]))
    print(lines[-1] if lines else "(无输出)")


def notifs(st: dict[str, Any], user: str) -> None:
    out = call(st, user, "GET", "/api/v1/notifications")
    items = out.get("items") if isinstance(out, dict) else out
    print(f"{user} 的提醒（{len(items or [])} 条）：")
    for n in (items or [])[:15]:
        print(f"  {'·' if n.get('read_at') else '●'} {n.get('kind', '')} {n.get('title', '')}")


def report(st: dict[str, Any]) -> None:
    for key, t in st["tasks"].items():
        d = detail(st, key)
        task = d["task"]
        dur = (t.get("rested", time.time()) - t["created"]) / 60
        print(f"{key:14s} {task['status']:17s} token={task.get('tokens_used'):>7} 步数={task.get('steps_used'):>3} "
              f"首轮 {dur:5.1f} 分钟 补丁版本 {len(d.get('approvals') or [])} 审批 {len(t['history'])} 次 "
              f"{'已合并' if t.get('merged') else ''}")


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    cmd, *args = sys.argv[1:]
    if cmd == "setup":
        return setup()
    st = load()
    if cmd == "wave":
        for key, user, title, goal in WAVES[int(args[0])]:
            create_task(st, key, user, title, goal)
        wait(st, [k for k, *_ in WAVES[int(args[0])]])
    elif cmd == "task":
        key, user, title, goal_file = args
        create_task(st, key, user, title, Path(goal_file).read_text(encoding="utf-8"))
        wait(st, [key])
    elif cmd == "wait":
        wait(st, args)
    elif cmd == "show":
        summarize(st, args[0], show_diff="--diff" in args)
    elif cmd == "review":
        review(st, args[0], args[1], args[2], args[3] if len(args) > 3 else "")
    elif cmd == "msg":
        message(st, args[0], args[1], args[2])
    elif cmd == "ship":
        ship(st, args[0], args[1] if len(args) > 1 else "符合规格，同意。")
    elif cmd == "merge":
        merge(st, args[0], args[1])
    elif cmd == "export":
        export(st, args[0])
    elif cmd == "qa":
        qa(st, args[0])
    elif cmd == "notifs":
        notifs(st, args[0])
    elif cmd == "report":
        report(st)
    else:
        raise SystemExit(f"未知命令 {cmd}")


if __name__ == "__main__":
    main()
