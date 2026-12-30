"""对外的无状态 MCP 网关与作用域令牌。"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, Header, HTTPException, Request

from bit_agent.cloud.http_schemas import _forbidden, IssueTokenBody, PublicMCPCallBody
from bit_agent.cloud.mcp_gateway import RiskGateDeniedError
from bit_agent.cloud.rbac import issue_scoped_identity_token, PermissionDeniedError


def register(app: Any, c: Any) -> None:
    current_user = c.current_user
    orchestrator = c.orchestrator
    sec = c.sec
    store = c.store

    # ===== 公共无状态 Streamable HTTP MCP 网关 =====

    @app.post("/api/v1/auth/mcp-token")
    def issue_mcp_token(
        body: IssueTokenBody, request: Request, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        role = store.get_member_role(body.project_id, user["user_id"])
        if not role:
            sec(request, "mcp_token", outcome="denied", user=user, project_id=body.project_id)
            raise HTTPException(status_code=403, detail="非项目成员禁止签发作用域令牌")
        sec(request, "mcp_token", user=user, project_id=body.project_id, detail={"ttl": body.ttl_seconds})
        tok = issue_scoped_identity_token(
            user_id=user["user_id"],
            project_id=body.project_id,
            role=role,  # type: ignore[arg-type]
            ttl_seconds=body.ttl_seconds,
        )
        return {"identity_token": tok, "project_id": body.project_id, "role": role}

    @app.post("/mcp/public")
    def call_public_mcp(
        body: PublicMCPCallBody,
        x_mcp_identity_token: str = Header(default="", alias="X-MCP-Identity-Token"),
    ) -> dict[str, Any]:
        try:
            return orchestrator.public_mcp.call_tool(
                identity_token=x_mcp_identity_token,
                target_project_id=body.target_project_id,
                tool_name=body.tool_name,
                arguments=body.arguments,
                task_id=body.task_id,
            )
        except (PermissionDeniedError, RiskGateDeniedError) as exc:
            raise _forbidden(exc) from exc
