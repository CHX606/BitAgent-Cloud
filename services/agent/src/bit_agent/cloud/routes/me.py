"""个人：站内提醒、提醒设置、邮箱验证。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import Depends, HTTPException, Query

from bit_agent.cloud.db import DEFAULT_EMAIL_KINDS
from bit_agent.cloud.http_schemas import EmailBody, EmailCodeBody, GuideBody, MarkReadBody, NotifySettingsBody
from bit_agent.cloud.mailer import KIND_LABELS, MailError


def register(app: Any, c: Any) -> None:
    current_user = c.current_user
    mail_cfg = c.mail_cfg
    mailer = c.mailer
    store = c.store

    # ===== 提醒设置与邮件 =====

    def mail_http(exc: MailError) -> HTTPException:
        return HTTPException(status_code=exc.status, detail=str(exc))

    def settings_out(user_id: str) -> dict[str, Any]:
        prof = store.get_profile(user_id)
        kinds = json.loads(prof["email_kinds_json"]) if prof["email_kinds_json"] else list(DEFAULT_EMAIL_KINDS)
        return {
            "mail_available": mailer.enabled,
            "allowed_domains": mail_cfg.allowed_domains,
            "email": prof["email"] if int(prof["email_verified"]) else "",
            "pending_email": prof["pending_email"] if prof["pending_code_hash"] else "",
            "email_enabled": bool(int(prof["email_enabled"])),
            "kinds": kinds,
            "all_kinds": [{"kind": k, "label": v} for k, v in KIND_LABELS.items()],
        }

    @app.put("/api/v1/me/guide")
    def put_guide(body: GuideBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        return store.save_guide(user["user_id"], body.done, body.off)

    @app.get("/api/v1/me/notification-settings")
    def get_notify_settings(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        return settings_out(user["user_id"])

    @app.put("/api/v1/me/notification-settings")
    def put_notify_settings(body: NotifySettingsBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        bad = [k for k in body.kinds if k not in KIND_LABELS]
        if bad:
            raise HTTPException(status_code=400, detail=f"不认识的提醒类型：{'、'.join(bad)}")
        store.update_profile(
            user["user_id"],
            email_enabled=1 if body.email_enabled else 0,
            email_kinds_json=json.dumps(sorted(set(body.kinds))),
        )
        return settings_out(user["user_id"])

    @app.post("/api/v1/me/email")
    def request_email_code(body: EmailBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        try:
            mailer.request_verification(user["user_id"], body.email)
        except MailError as exc:
            raise mail_http(exc) from exc
        return settings_out(user["user_id"])

    @app.post("/api/v1/me/email/verify")
    def verify_email_code(body: EmailCodeBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        try:
            mailer.confirm(user["user_id"], body.code)
        except MailError as exc:
            raise mail_http(exc) from exc
        return settings_out(user["user_id"])

    @app.delete("/api/v1/me/email")
    def remove_email(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        store.update_profile(
            user["user_id"], email="", email_verified=0, pending_email="", pending_code_hash="",
            pending_expires_at="", pending_attempts=0,
        )
        return settings_out(user["user_id"])

    @app.post("/api/v1/me/email/test")
    def send_test_email(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        try:
            to = mailer.send_test(user["user_id"])
        except MailError as exc:
            raise mail_http(exc) from exc
        return {"ok": True, "to": to}

    @app.get("/api/v1/me/emails")
    def my_emails(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        rows = store.list_emails(user["user_id"], limit=20)
        return {
            "items": [
                {
                    "outbox_id": r["outbox_id"],
                    "subject": r["subject"],
                    "status": r["status"],
                    "attempts": int(r["attempts"]),
                    "created_at": r["created_at"],
                    "sent_at": r["sent_at"],
                }
                for r in rows
            ]
        }

    # ===== 站内提醒：只看得到、只改得了自己的 =====

    @app.get("/api/v1/notifications")
    def list_my_notifications(
        project_id: str | None = Query(default=None), user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        return {
            "items": store.list_notifications(user["user_id"], project_id=project_id),
            "unread": store.count_unread_notifications(user["user_id"], project_id=project_id),
        }

    @app.post("/api/v1/notifications/read")
    def mark_my_notifications(body: MarkReadBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        store.mark_notifications_read(user["user_id"], body.ids or None)
        return {"unread": store.count_unread_notifications(user["user_id"])}
