"""FlowDesk 黑盒验收用例（测试团队：张悦、马丽、林涛）。只依据 docs/PRD.md 编写，不看实现。

运行：把主干导出到目录，在该目录下 `python -m pytest <本文件>`。
用例编号对应 PRD 功能点；P0 = 隔离、权限、SLA、审计、幂等。
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import io
import json

import pytest

from flowdesk.clock import FixedClock
from flowdesk.context import build_context
from flowdesk.errors import AppError

UTC = timezone.utc
PW = "Passw0rd2027"
# 2027-01-04 是周一；租户 UTC+8，工作时间 09:00-18:00 = UTC 01:00-10:00
MON_0900_LOCAL = datetime(2027, 1, 4, 1, 0, tzinfo=UTC)


def code(exc_info) -> str:
    return exc_info.value.code


def field(obj, name):
    """PRD 没规定审计条目是对象还是字典：两种都接受。"""
    return obj[name] if isinstance(obj, dict) else getattr(obj, name)


@pytest.fixture
def env():
    """一个租户 + 一个运维团队：admin、team_lead、两名 agent、requester、auditor。"""
    clock = FixedClock(MON_0900_LOCAL)
    sent: list[tuple[str, bytes, dict]] = []

    def transport(url, body, headers):
        sent.append((url, body, headers))
        return 200

    ctx = build_context(db_path=":memory:", clock=clock, webhook_transport=transport)
    t = ctx.tenants.create_tenant("子公司A", utc_offset_minutes=480)
    ctx.identity.bootstrap_admin(t.tenant_id, "admin@a.com", "管理员", PW)
    admin = ctx.identity.authenticate(ctx.identity.login(t.tenant_id, "admin@a.com", PW))
    team = ctx.identity.create_team(admin, "运维组")
    users = {}
    for email, roles, tid in [
        ("lead@a.com", ["team_lead"], team.team_id),
        ("agent1@a.com", ["agent"], team.team_id),
        ("agent2@a.com", ["agent"], team.team_id),
        ("user@a.com", ["requester"], None),
        ("user2@a.com", ["requester"], None),
        ("audit@a.com", ["auditor"], None),
        ("admin2@a.com", ["admin"], None),
        ("admin3@a.com", ["admin"], None),
    ]:
        ctx.identity.create_user(admin, email, email.split("@")[0], PW, roles, team_id=tid)
        users[email.split("@")[0]] = ctx.identity.authenticate(ctx.identity.login(t.tenant_id, email, PW))
    users["admin"] = admin
    if ctx.workflow is not None:  # 默认路由到运维组（F5），分派、可见范围都依赖团队
        ctx.workflow.set_route(admin, "*", team.team_id)
    return {"ctx": ctx, "clock": clock, "tenant": t, "team": team, "u": users, "sent": sent}


def new_ticket(env, who="user", type_="incident", priority="P3", category="network", title="网络断了"):
    return env["ctx"].tickets.create(env["u"][who], type_, title, "办公室网络无法访问", priority, category)


# ---------------- F12 迁移 / 3.1 组装 ----------------

def test_f12_db_version_positive_and_idempotent(tmp_path):
    db = str(tmp_path / "fd.db")
    v1 = build_context(db_path=db, clock=FixedClock(MON_0900_LOCAL)).db_version()
    v2 = build_context(db_path=db, clock=FixedClock(MON_0900_LOCAL)).db_version()
    assert v1 > 0 and v1 == v2


# ---------------- F1 身份 ----------------

def test_f1_bootstrap_only_once(env):
    with pytest.raises(AppError) as e:
        env["ctx"].identity.bootstrap_admin(env["tenant"].tenant_id, "x@a.com", "x", PW)
    assert code(e) == "FORBIDDEN"


def test_f1_duplicate_email_case_insensitive(env):
    with pytest.raises(AppError) as e:
        env["ctx"].identity.create_user(env["u"]["admin"], "USER@A.COM", "dup", PW, ["requester"])
    assert code(e) == "DUPLICATE"


@pytest.mark.parametrize("pw", ["short1", "onlyletterslong", "1234567890123"])
def test_f1_password_policy(env, pw):
    with pytest.raises(AppError) as e:
        env["ctx"].identity.create_user(env["u"]["admin"], "new@a.com", "n", pw, ["requester"])
    assert code(e) == "VALIDATION"


def test_f1_agent_requires_team(env):
    with pytest.raises(AppError) as e:
        env["ctx"].identity.create_user(env["u"]["admin"], "n2@a.com", "n", PW, ["agent"])
    assert code(e) == "VALIDATION"


def test_f1_non_admin_cannot_create_user(env):
    with pytest.raises(AppError) as e:
        env["ctx"].identity.create_user(env["u"]["lead"], "n3@a.com", "n", PW, ["requester"])
    assert code(e) == "FORBIDDEN"


def test_f1_login_lockout_after_5_failures(env):
    ctx, tid = env["ctx"], env["tenant"].tenant_id
    for _ in range(5):
        with pytest.raises(AppError) as e:
            ctx.identity.login(tid, "user@a.com", "wrongpass123")
        assert code(e) == "UNAUTHENTICATED"
    with pytest.raises(AppError) as e:
        ctx.identity.login(tid, "user@a.com", PW)
    assert code(e) == "ACCOUNT_LOCKED"
    env["clock"].advance(minutes=16)
    assert ctx.identity.login(tid, "user@a.com", PW)


def test_f1_token_expires_after_8_hours(env):
    ctx = env["ctx"]
    tok = ctx.identity.login(env["tenant"].tenant_id, "user@a.com", PW)
    env["clock"].advance(minutes=8 * 60 + 1)
    with pytest.raises(AppError) as e:
        ctx.identity.authenticate(tok)
    assert code(e) == "UNAUTHENTICATED"


def test_f1_tampered_token_rejected(env):
    tok = env["ctx"].identity.login(env["tenant"].tenant_id, "user@a.com", PW)
    bad = tok[:-2] + ("A" if tok[-2] != "A" else "B") + tok[-1]
    with pytest.raises(AppError) as e:
        env["ctx"].identity.authenticate(bad)
    assert code(e) == "UNAUTHENTICATED"


def test_f1_deactivate_revokes_existing_token(env):
    ctx = env["ctx"]
    tok = ctx.identity.login(env["tenant"].tenant_id, "user2@a.com", PW)
    ctx.identity.deactivate_user(env["u"]["admin"], env["u"]["user2"].user_id)
    with pytest.raises(AppError) as e:
        ctx.identity.authenticate(tok)
    assert code(e) == "UNAUTHENTICATED"


# ---------------- F2 / 隔离（P0） ----------------

def test_p0_cross_tenant_ticket_is_not_found(env):
    ctx = env["ctx"]
    t = new_ticket(env)
    tb = ctx.tenants.create_tenant("子公司B")
    ctx.identity.bootstrap_admin(tb.tenant_id, "admin@b.com", "B管理员", PW)
    admin_b = ctx.identity.authenticate(ctx.identity.login(tb.tenant_id, "admin@b.com", PW))
    with pytest.raises(AppError) as e:
        ctx.tickets.get(admin_b, t.id)
    assert code(e) == "NOT_FOUND"


def test_p0_same_email_allowed_in_other_tenant(env):
    ctx = env["ctx"]
    tb = ctx.tenants.create_tenant("子公司B")
    ctx.identity.bootstrap_admin(tb.tenant_id, "admin@a.com", "同名管理员", PW)
    assert ctx.identity.login(tb.tenant_id, "admin@a.com", PW)


def test_p0_requester_cannot_see_others_ticket(env):
    t = new_ticket(env, who="user")
    with pytest.raises(AppError) as e:
        env["ctx"].tickets.get(env["u"]["user2"], t.id)
    assert code(e) == "NOT_FOUND"


def test_p0_auditor_is_read_only(env):
    t = new_ticket(env)
    assert env["ctx"].tickets.get(env["u"]["audit"], t.id).id == t.id
    with pytest.raises(AppError) as e:
        env["ctx"].tickets.comment(env["u"]["audit"], t.id, "我来看看")
    assert code(e) == "FORBIDDEN"


# ---------------- F3 工单 ----------------

def test_f3_ids_per_type(env):
    a = new_ticket(env, type_="incident")
    b = new_ticket(env, type_="request")
    c = new_ticket(env, type_="incident")
    assert (a.id, b.id, c.id) == ("INC-000001", "REQ-000001", "INC-000002")


def test_f3_validation(env):
    with pytest.raises(AppError) as e:
        new_ticket(env, title="   ")
    assert code(e) == "VALIDATION"
    with pytest.raises(AppError) as e:
        new_ticket(env, priority="P5")
    assert code(e) == "VALIDATION"


def test_f3_version_conflict(env):
    ctx, u = env["ctx"], env["u"]
    t = new_ticket(env)
    t2 = ctx.tickets.assign(u["lead"], t.id, u["agent1"].user_id, t.version)
    with pytest.raises(AppError) as e:
        ctx.tickets.transition(u["agent1"], t.id, "in_progress", t.version)
    assert code(e) == "CONFLICT"
    t3 = ctx.tickets.transition(u["agent1"], t.id, "in_progress", t2.version)
    assert t3.status == "in_progress" and t3.version == t2.version + 1


def test_f3_invalid_transition(env):
    t = new_ticket(env)
    with pytest.raises(AppError) as e:
        env["ctx"].tickets.transition(env["u"]["admin"], t.id, "closed", t.version)
    assert code(e) == "INVALID_TRANSITION"


def test_f3_assign_to_non_member_rejected(env):
    t = new_ticket(env)
    with pytest.raises(AppError) as e:
        env["ctx"].tickets.assign(env["u"]["lead"], t.id, env["u"]["user"].user_id, t.version)
    assert code(e) == "VALIDATION"


def test_f3_requester_cannot_post_internal_comment(env):
    t = new_ticket(env)
    with pytest.raises(AppError) as e:
        env["ctx"].tickets.comment(env["u"]["user"], t.id, "内部", internal=True)
    assert code(e) == "FORBIDDEN"


def test_f3_requester_cannot_see_internal_comments(env):
    ctx, u = env["ctx"], env["u"]
    t = new_ticket(env)
    t = ctx.tickets.assign(u["lead"], t.id, u["agent1"].user_id, t.version)
    ctx.tickets.comment(u["agent1"], t.id, "内部备注", internal=True)
    ctx.tickets.comment(u["agent1"], t.id, "您好，已收到")
    bodies = [c.body for c in ctx.tickets.comments(u["user"], t.id)]
    assert "您好，已收到" in bodies and "内部备注" not in bodies


def test_f3_first_public_agent_comment_sets_first_response(env):
    ctx, u = env["ctx"], env["u"]
    t = new_ticket(env)
    ctx.tickets.comment(u["agent1"], t.id, "内部", internal=True)
    assert ctx.tickets.get(u["admin"], t.id).first_response_at is None
    env["clock"].advance(minutes=5)
    ctx.tickets.comment(u["agent1"], t.id, "收到")
    assert ctx.tickets.get(u["admin"], t.id).first_response_at == MON_0900_LOCAL + timedelta(minutes=5)


def test_f3_reopen_within_7_days_only(env):
    ctx, u = env["ctx"], env["u"]
    t = new_ticket(env)
    t = ctx.tickets.assign(u["lead"], t.id, u["agent1"].user_id, t.version)
    t = ctx.tickets.transition(u["agent1"], t.id, "in_progress", t.version)
    t = ctx.tickets.transition(u["agent1"], t.id, "resolved", t.version)
    env["clock"].advance(minutes=8 * 24 * 60)
    with pytest.raises(AppError) as e:
        ctx.tickets.transition(u["user"], t.id, "in_progress", t.version)
    assert code(e) == "INVALID_TRANSITION"


def test_f3_change_ticket_starts_pending_approval(env):
    t = new_ticket(env, type_="change", who="agent1")
    assert t.id.startswith("CHG-") and t.status == "pending_approval"


# ---------------- F4 SLA（P0） ----------------

def test_f4_p1_is_24x7(env):
    env["clock"].set(datetime(2027, 1, 9, 12, 0, tzinfo=UTC))  # 周六
    t = new_ticket(env, priority="P1")
    assert t.response_due == datetime(2027, 1, 9, 12, 15, tzinfo=UTC)
    assert t.resolution_due == datetime(2027, 1, 9, 16, 0, tzinfo=UTC)


def test_f4_business_minutes_skip_night_and_weekend(env):
    tid = env["tenant"].tenant_id
    fri_1700_local = datetime(2027, 1, 8, 9, 0, tzinfo=UTC)
    # 周五 17:00 + 120 工作分钟 = 周一 10:00 当地 = 周一 02:00 UTC
    assert env["ctx"].sla.add_business_minutes(tid, fri_1700_local, 120) == datetime(2027, 1, 11, 2, 0, tzinfo=UTC)


def test_f4_start_outside_hours_counts_from_next_window(env):
    tid = env["tenant"].tenant_id
    sun = datetime(2027, 1, 10, 4, 0, tzinfo=UTC)
    assert env["ctx"].sla.add_business_minutes(tid, sun, 60) == datetime(2027, 1, 11, 2, 0, tzinfo=UTC)


def test_f4_holiday_skipped():
    clock = FixedClock(MON_0900_LOCAL)
    ctx = build_context(db_path=":memory:", clock=clock)
    t = ctx.tenants.create_tenant("节假日租户", utc_offset_minutes=480, holidays=(datetime(2027, 1, 5).date(),))
    # 周一 17:00 当地 + 120 → 周一剩 60，周二放假，周三 10:00
    start = datetime(2027, 1, 4, 9, 0, tzinfo=UTC)
    assert ctx.sla.add_business_minutes(t.tenant_id, start, 120) == datetime(2027, 1, 6, 2, 0, tzinfo=UTC)


def test_f4_p2_due_on_business_calendar(env):
    t = new_ticket(env, priority="P2")
    assert t.response_due == MON_0900_LOCAL + timedelta(minutes=60)
    assert t.resolution_due == MON_0900_LOCAL + timedelta(minutes=480)


def test_f4_pending_customer_pauses_resolution_clock(env):
    ctx, u = env["ctx"], env["u"]
    t = new_ticket(env, priority="P2")
    due = t.resolution_due
    t = ctx.tickets.assign(u["lead"], t.id, u["agent1"].user_id, t.version)
    t = ctx.tickets.transition(u["agent1"], t.id, "in_progress", t.version)
    t = ctx.tickets.transition(u["agent1"], t.id, "pending_customer", t.version)
    env["clock"].advance(minutes=90)
    t = ctx.tickets.transition(u["agent1"], t.id, "in_progress", t.version)
    # P2 走工作日历：暂停 90 分钟（都在工作时间内）= 顺延 90 个工作分钟（会跨到第二个工作日）
    assert t.resolution_due == ctx.sla.add_business_minutes(env["tenant"].tenant_id, due, 90)


def test_f4_priority_change_recalculates(env):
    ctx, u = env["ctx"], env["u"]
    t = new_ticket(env, priority="P4")
    t = ctx.tickets.update(u["agent1"], t.id, t.version, priority="P2")
    assert t.resolution_due == MON_0900_LOCAL + timedelta(minutes=480)


# ---------------- F5 流程 ----------------

def test_f5_route_and_least_loaded_assign(env):
    ctx, u = env["ctx"], env["u"]
    ctx.workflow.set_route(u["admin"], "network", env["team"].team_id)
    ctx.workflow.set_auto_assign(u["admin"], env["team"].team_id, "least_loaded")
    a = new_ticket(env)
    b = new_ticket(env)
    assert a.team_id == env["team"].team_id and a.status == "assigned"
    assert {a.assignee_id, b.assignee_id} == {u["agent1"].user_id, u["agent2"].user_id}


def test_f5_change_two_level_approval(env):
    ctx, u = env["ctx"], env["u"]
    ctx.workflow.set_route(u["admin"], "*", env["team"].team_id)
    t = new_ticket(env, type_="change", who="agent1")
    with pytest.raises(AppError) as e:
        ctx.workflow.decide_change(u["admin2"], t.id, "approve", "先 CAB")
    assert code(e) in {"INVALID_TRANSITION", "FORBIDDEN"}
    ctx.workflow.decide_change(u["lead"], t.id, "approve", "一级同意")
    ctx.workflow.decide_change(u["admin2"], t.id, "approve", "CAB 1")
    with pytest.raises(AppError) as e:
        ctx.workflow.decide_change(u["admin2"], t.id, "approve", "重复")
    assert code(e) == "DUPLICATE"
    ctx.workflow.decide_change(u["admin3"], t.id, "approve", "CAB 2")
    assert ctx.tickets.get(u["admin"], t.id).status == "approved"


def test_f5_requester_cannot_approve_own_change(env):
    ctx, u = env["ctx"], env["u"]
    ctx.workflow.set_route(u["admin"], "*", env["team"].team_id)
    t = new_ticket(env, type_="change", who="lead")
    with pytest.raises(AppError) as e:
        ctx.workflow.decide_change(u["lead"], t.id, "approve", "自批")
    assert code(e) == "FORBIDDEN"


# ---------------- F6 通知 ----------------

def test_f6_webhook_https_only(env):
    with pytest.raises(AppError) as e:
        env["ctx"].notifications.add_webhook(env["u"]["admin"], "http://hook.example.com", ["ticket.created"], "s")
    assert code(e) == "VALIDATION"


def test_f6_webhook_signature_and_body(env):
    ctx = env["ctx"]
    ctx.notifications.add_webhook(env["u"]["admin"], "https://hook.example.com/x", ["ticket.created"], "s3cret")
    t = new_ticket(env)
    ctx.notifications.dispatch()
    hooks = [s for s in env["sent"] if s[0] == "https://hook.example.com/x"]
    assert hooks, "webhook 没有投递"
    url, body, headers = hooks[0]
    sig = {k.lower(): v for k, v in headers.items()}["x-flowdesk-signature"]
    assert sig == "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    payload = json.loads(body)
    assert payload["event"] == "ticket.created" and payload["ticket_id"] == t.id


def test_f6_webhook_retry_then_dead():
    clock = FixedClock(MON_0900_LOCAL)
    ctx = build_context(db_path=":memory:", clock=clock, webhook_transport=lambda *a: 500)
    t = ctx.tenants.create_tenant("T")
    ctx.identity.bootstrap_admin(t.tenant_id, "a@t.com", "a", PW)
    admin = ctx.identity.authenticate(ctx.identity.login(t.tenant_id, "a@t.com", PW))
    ctx.notifications.add_webhook(admin, "https://h.example.com", ["ticket.created"], "k")
    ctx.tickets.create(admin, "incident", "x", "y", "P3", "c")
    for minutes in (0, 1, 2, 4, 8):
        clock.advance(minutes=minutes)
        ctx.notifications.dispatch()
    hooks = [m for m in ctx.notifications.outbox() if field(m, "channel") == "webhook"]
    assert hooks and field(hooks[0], "status") == "dead" and field(hooks[0], "attempts") == 5


def test_f6_internal_comment_does_not_notify_requester(env):
    ctx, u = env["ctx"], env["u"]
    t = new_ticket(env)
    before = len([m for m in ctx.notifications.outbox() if field(m, "to") == "user@a.com"])
    ctx.tickets.comment(u["agent1"], t.id, "内部", internal=True)
    after = len([m for m in ctx.notifications.outbox() if field(m, "to") == "user@a.com"])
    assert after == before


# ---------------- F7 查询 ----------------

def test_f7_cursor_pagination_stable_under_inserts(env):
    ctx, u = env["ctx"], env["u"]
    ids = []
    for i in range(7):
        env["clock"].advance(minutes=1)
        ids.append(new_ticket(env, title=f"工单{i}").id)
    p1 = ctx.search.tickets(u["admin"], limit=3)
    env["clock"].advance(minutes=1)
    new_ticket(env, title="翻页时插入")
    seen = [t.id for t in p1.items]
    cur = p1.next_cursor
    while cur:
        p = ctx.search.tickets(u["admin"], limit=3, cursor=cur)
        seen += [t.id for t in p.items]
        cur = p.next_cursor
    assert sorted(seen) == sorted(ids) and len(seen) == len(set(seen))


def test_f7_tampered_cursor_and_limit(env):
    new_ticket(env)
    with pytest.raises(AppError) as e:
        env["ctx"].search.tickets(env["u"]["admin"], cursor="garbage!!")
    assert code(e) == "VALIDATION"
    with pytest.raises(AppError) as e:
        env["ctx"].search.tickets(env["u"]["admin"], limit=101)
    assert code(e) == "VALIDATION"


def test_f7_visibility_and_text(env):
    new_ticket(env, who="user", title="打印机卡纸")
    new_ticket(env, who="user2", title="打印机没墨")
    items = env["ctx"].search.tickets(env["u"]["user"], text="打印机").items
    assert [t.title for t in items] == ["打印机卡纸"]


# ---------------- F8 报表 ----------------

def test_f8_export_csv_formula_injection_and_masking(env):
    ctx, u = env["ctx"], env["u"]
    new_ticket(env, title="=HYPERLINK(\"http://evil\")")
    rows = list(csv.reader(io.StringIO(ctx.reports.export_csv(u["audit"], MON_0900_LOCAL - timedelta(days=1),
                                                                MON_0900_LOCAL + timedelta(days=1)))))
    assert rows[0] == ["id", "type", "priority", "status", "title", "requester_email", "assignee_email",
                       "created_at", "resolved_at"]
    assert rows[1][4].startswith("'=")
    assert rows[1][5] == "u***@a.com"


def test_f8_requester_cannot_view_reports(env):
    with pytest.raises(AppError) as e:
        env["ctx"].reports.backlog(env["u"]["user"])
    assert code(e) == "FORBIDDEN"


# ---------------- F9 审计（P0） ----------------

def test_p0_audit_never_contains_password_or_token(env):
    entries = env["ctx"].audit.entries(env["u"]["admin"], limit=1000)
    blob = json.dumps([[field(e, "before"), field(e, "after"), field(e, "action")] for e in entries],
                      ensure_ascii=False, default=str)
    assert PW not in blob and "password_hash" not in blob


def test_p0_audit_tamper_detected(env):
    ctx = env["ctx"]
    new_ticket(env)
    assert ctx.audit.verify(env["tenant"].tenant_id) == (True, None)
    with ctx.db.transaction() as conn:
        row = conn.execute("SELECT id FROM audit_entries WHERE tenant_id = ? ORDER BY rowid LIMIT 1 OFFSET 1",
                           (env["tenant"].tenant_id,)).fetchone()
        conn.execute("UPDATE audit_entries SET actor_id = 'hacker' WHERE id = ?", (row[0],))
    ok, bad = ctx.audit.verify(env["tenant"].tenant_id)
    assert ok is False and bad == row[0]


def test_p0_failed_login_is_audited(env):
    with pytest.raises(AppError):
        env["ctx"].identity.login(env["tenant"].tenant_id, "user@a.com", "wrongpass123")
    actions = [field(e, "action") for e in env["ctx"].audit.entries(env["u"]["admin"], limit=1000)]
    assert any("login" in a and ("fail" in a or "failed" in a) for a in actions), actions[-5:]


# ---------------- F10 定时任务 ----------------

def test_f10_sla_scan_breach_once_and_escalate_p1(env):
    ctx, u = env["ctx"], env["u"]
    ctx.workflow.set_route(u["admin"], "*", env["team"].team_id)
    t = new_ticket(env, priority="P1")
    env["clock"].advance(minutes=20)
    r1 = ctx.jobs.run_sla_scan()
    r2 = ctx.jobs.run_sla_scan()
    assert r1["breaches"] >= 1 and r2["breaches"] == 0
    got = ctx.tickets.get(u["admin"], t.id)
    assert got.response_breached and got.escalated


def test_f10_auto_close_after_7_days(env):
    ctx, u = env["ctx"], env["u"]
    t = new_ticket(env)
    t = ctx.tickets.assign(u["lead"], t.id, u["agent1"].user_id, t.version)
    t = ctx.tickets.transition(u["agent1"], t.id, "in_progress", t.version)
    t = ctx.tickets.transition(u["agent1"], t.id, "resolved", t.version)
    env["clock"].advance(minutes=7 * 24 * 60 + 1)
    assert ctx.jobs.run_auto_close() == 1
    assert ctx.tickets.get(u["admin"], t.id).status == "closed"


# ---------------- F11 导入 ----------------

def test_f11_import_partial_success(env):
    text = ("email,name,roles,team,password\n"
            f"ok1@a.com,好人,requester,,{PW}\n"
            f"bad,坏邮箱,requester,,{PW}\n"
            f"ok1@a.com,重复,requester,,{PW}\n"
            f"ag@a.com,坐席,agent,运维组,{PW}\n")
    r = env["ctx"].importer.import_users(env["u"]["admin"], text)
    assert r["created"] == 2
    assert sorted(f["line"] for f in r["failed"]) == [3, 4]


# ---------------- F13 API（P0：幂等、ETag） ----------------

def _call(app, method, path, token=None, body=None, headers=None):
    raw = json.dumps(body).encode() if body is not None else b""
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path.split("?")[0],
               "QUERY_STRING": path.split("?")[1] if "?" in path else "",
               "CONTENT_LENGTH": str(len(raw)), "CONTENT_TYPE": "application/json",
               "wsgi.input": io.BytesIO(raw), "SERVER_NAME": "t", "SERVER_PORT": "80", "wsgi.url_scheme": "http"}
    if token:
        environ["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    for k, v in (headers or {}).items():
        environ["HTTP_" + k.upper().replace("-", "_")] = v
    out = {}

    def start_response(status, hdrs, exc_info=None):
        out["status"] = int(status.split()[0])
        out["headers"] = {k.lower(): v for k, v in hdrs}

    data = b"".join(app(environ, start_response))
    return out["status"], out["headers"], (json.loads(data) if data else None)


@pytest.fixture
def api(env):
    from flowdesk.api.wsgi import make_wsgi_app

    app = make_wsgi_app(env["ctx"])
    s, _, b = _call(app, "POST", "/api/v1/auth/login",
                    body={"tenant_id": env["tenant"].tenant_id, "email": "user@a.com", "password": PW})
    assert s == 200
    return app, b["token"]


def test_f13_unauthenticated(api):
    app, _ = api
    assert _call(app, "GET", "/api/v1/tickets")[0] == 401


def test_p0_idempotency_key(api):
    app, tok = api
    body = {"type": "incident", "title": "监控告警", "description": "d", "priority": "P2", "category": "network"}
    s1, _, b1 = _call(app, "POST", "/api/v1/tickets", tok, body, {"Idempotency-Key": "k1"})
    s2, _, b2 = _call(app, "POST", "/api/v1/tickets", tok, body, {"Idempotency-Key": "k1"})
    assert s1 == s2 == 201 and b1["id"] == b2["id"]
    s3, _, b3 = _call(app, "POST", "/api/v1/tickets", tok, {**body, "title": "别的"}, {"Idempotency-Key": "k1"})
    assert s3 == 409 and b3["error"]["code"] == "IDEMPOTENCY_MISMATCH"


def test_f13_etag_if_match(api, env):
    app, tok = api
    body = {"type": "incident", "title": "t", "description": "d", "priority": "P3", "category": "c"}
    _, _, t = _call(app, "POST", "/api/v1/tickets", tok, body)
    admin_tok = env["ctx"].identity.login(env["tenant"].tenant_id, "admin@a.com", PW)
    s, h, _ = _call(app, "GET", f"/api/v1/tickets/{t['id']}", admin_tok)
    assert s == 200 and h["etag"] == f'"{t["version"]}"'
    assert _call(app, "PATCH", f"/api/v1/tickets/{t['id']}", admin_tok, {"priority": "P2"})[0] == 428
    assert _call(app, "PATCH", f"/api/v1/tickets/{t['id']}", admin_tok, {"priority": "P2"}, {"If-Match": '"99"'})[0] == 412
    assert _call(app, "PATCH", f"/api/v1/tickets/{t['id']}", admin_tok, {"priority": "P2"},
                 {"If-Match": h["etag"]})[0] == 200


def test_f13_error_mapping_and_bad_json(api):
    app, tok = api
    s, _, b = _call(app, "POST", "/api/v1/tickets", tok, {"type": "incident", "title": "", "description": "d",
                                                           "priority": "P3", "category": "c"})
    assert s == 422 and b["error"]["code"] == "VALIDATION"
    assert _call(app, "GET", "/api/v1/tickets/INC-999999", tok)[0] == 404
    assert _call(app, "GET", "/api/v1/nope", tok)[0] == 404


def test_f13_rate_limit(api):
    app, tok = api
    codes = [_call(app, "GET", "/api/v1/tickets", tok)[0] for _ in range(121)]
    assert codes[:120].count(200) == 120 and codes[120] == 429


# ---------------- 探索性用例（第 1 轮后补充） ----------------

def test_x_login_unknown_email_no_enumeration(env):
    with pytest.raises(AppError) as e:
        env["ctx"].identity.login(env["tenant"].tenant_id, "nobody@a.com", PW)
    assert code(e) == "UNAUTHENTICATED"


def test_x_cross_tenant_search_returns_nothing(env):
    ctx = env["ctx"]
    new_ticket(env)
    tb = ctx.tenants.create_tenant("子公司B")
    ctx.identity.bootstrap_admin(tb.tenant_id, "admin@b.com", "B", PW)
    admin_b = ctx.identity.authenticate(ctx.identity.login(tb.tenant_id, "admin@b.com", PW))
    assert ctx.search.tickets(admin_b).items == []


def test_x_reopen_within_7_days_by_requester(env):
    ctx, u = env["ctx"], env["u"]
    t = new_ticket(env)
    t = ctx.tickets.assign(u["lead"], t.id, u["agent1"].user_id, t.version)
    t = ctx.tickets.transition(u["agent1"], t.id, "in_progress", t.version)
    t = ctx.tickets.transition(u["agent1"], t.id, "resolved", t.version)
    env["clock"].advance(minutes=24 * 60)
    assert ctx.tickets.transition(u["user"], t.id, "in_progress", t.version).status == "in_progress"


@pytest.mark.parametrize("prefix", ["+", "-", "@"])
def test_x_csv_injection_other_prefixes(env, prefix):
    new_ticket(env, title=prefix + "cmd|calc")
    out = env["ctx"].reports.export_csv(env["u"]["admin"], MON_0900_LOCAL - timedelta(days=1), MON_0900_LOCAL + timedelta(days=1))
    rows = list(csv.reader(io.StringIO(out)))
    assert rows[1][4] == "'" + prefix + "cmd|calc"


def test_x_idempotency_key_scoped_per_user(api, env):
    app, tok = api
    tok2 = env["ctx"].identity.login(env["tenant"].tenant_id, "user2@a.com", PW)
    body = {"type": "incident", "title": "同一个键", "description": "d", "priority": "P3", "category": "c"}
    s1, _, b1 = _call(app, "POST", "/api/v1/tickets", tok, body, {"Idempotency-Key": "shared"})
    s2, _, b2 = _call(app, "POST", "/api/v1/tickets", tok2, body, {"Idempotency-Key": "shared"})
    assert s1 == s2 == 201 and b1["id"] != b2["id"] and b2["requester_id"] != b1["requester_id"]


def test_x_requester_cannot_assign(env):
    t = new_ticket(env)
    with pytest.raises(AppError) as e:
        env["ctx"].tickets.assign(env["u"]["user"], t.id, env["u"]["agent1"].user_id, t.version)
    assert code(e) in {"FORBIDDEN", "NOT_FOUND"}


def test_x_audit_chain_valid_after_many_operations(env):
    ctx, u = env["ctx"], env["u"]
    for i in range(5):
        t = new_ticket(env, title=f"批量{i}")
        ctx.tickets.comment(u["agent1"], t.id, "处理中")
    assert ctx.audit.verify(env["tenant"].tenant_id) == (True, None)


def test_x_api_cross_tenant_ticket_404(api, env):
    app, tok = api
    ctx = env["ctx"]
    tb = ctx.tenants.create_tenant("子公司B")
    ctx.identity.bootstrap_admin(tb.tenant_id, "admin@b.com", "B", PW)
    tok_b = ctx.identity.login(tb.tenant_id, "admin@b.com", PW)
    body = {"type": "incident", "title": "A 的工单", "description": "d", "priority": "P3", "category": "c"}
    _, _, t = _call(app, "POST", "/api/v1/tickets", tok, body)
    assert _call(app, "GET", f"/api/v1/tickets/{t['id']}", tok_b)[0] == 404
