"""动静分离 MCP 网关与三级风险硬门禁控制器。

架构分层：
1. 无状态公共 MCP（PublicStatelessMCPGateway）：
   - 提供跨文件代码检索、项目 Issue 查询、研发规范查询；
   - 强制验签短期签发的 `X-MCP-Identity-Token`（绑死 user_id + project_id + role + exp），杜绝共用超管 Token 跨项目越权；
2. 任务级有状态 MCP（TaskStatefulMCPSession）：
   - 严格绑定单个 `(task_id, project_id, worktree_path)` 实例，提供工作区文件读取、补丁预览生成等状态操作，禁止跨任务混用；
3. 网关层硬编码三级风险门禁（Three-Tier Risk Gate）：
   - LEVEL_1_READ_ONLY       : 只读查询自动放行；
   - LEVEL_2_WORKSPACE_WRITE : 工作区补丁修改，仅允许生成待审批提案进入 `WAITING_APPROVAL`，禁止未授权直接合入；
   - LEVEL_3_FORBIDDEN       : 宿主机敏感路径（/etc/passwd、C:\\Windows、~/.ssh、.. 穿越、.git、.env）、分支保护篡改、敏感环境变量读取，
                               在网关层直接硬拒绝并写入 `security_audit_logs`。
"""

from __future__ import annotations

import difflib
from pathlib import Path
import re
from typing import Any

from bit_agent.cloud.db import CloudStore
from bit_agent.cloud.sandbox_pool import PROTECTED_CONFIG_FILENAMES
from bit_agent.cloud.rbac import (
    PermissionDeniedError,
    require_permission,
    verify_scoped_identity_token,
)
from bit_agent.security.paths import PathSecurityError, resolve_workspace_path


def _safe_search_files(root: Path, query: str, max_results: int = 40) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    if not query:
        return hits
    for fp in sorted(root.rglob("*")):
        if not fp.is_file() or any(p in {".git", ".venv", "node_modules", "__pycache__"} for p in fp.parts):
            continue
        try:
            text = fp.read_text(encoding="utf-8")
        except Exception:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if query in line:
                hits.append(
                    {
                        "path": fp.relative_to(root).as_posix(),
                        "line": lineno,
                        "snippet": line.strip()[:200],
                    }
                )
                if len(hits) >= max_results:
                    return hits
    return hits

HOST_SENSITIVE_PATTERNS = re.compile(
    r"(?:/etc/passwd|/etc/shadow|/root/|~/.ssh|id_rsa|c:\\windows|system32|\.\./|\.\.\\|\.git[/\\]|\.env\b|api_key|database_url|branch_protection)",
    flags=re.IGNORECASE,
)

LEVEL_1_TOOLS = frozenset(
    {
        "list_files",
        "read_file",
        "search_code",
        "mcp_repo_search",
        "mcp_project_issues",
        "mcp_engineering_docs",
    }
)
LEVEL_2_TOOLS = frozenset(
    {
        "propose_patch",
        "sandbox_verify",
    }
)
LEVEL_3_EXPLICIT_TOOLS = frozenset(
    {
        "read_host_env",
        "modify_branch_protection",
        "exec_host_shell",
    }
)


class RiskGateDeniedError(PermissionError):
    """触发网关三级风险硬门禁拒绝。"""

    def __init__(self, message: str, *, risk_level: str = "LEVEL_3_FORBIDDEN") -> None:
        super().__init__(message)
        self.risk_level = risk_level


class RiskGateController:
    """统一执行工具调用前三级风险分类与安全审计落库。"""

    def __init__(self, store: CloudStore) -> None:
        self.store = store

    def evaluate_and_audit(
        self,
        *,
        project_id: str,
        task_id: str,
        actor_id: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> str:
        serialized_args = " ".join(f"{k}={v}" for k, v in arguments.items())
        target_res = str(
            arguments.get("path")
            or arguments.get("relative_path")
            or arguments.get("target")
            or tool_name
        )

        # Level 3 检查：高危禁用工具或包含宿主机逃逸/敏感路径/密钥特征
        if tool_name in LEVEL_3_EXPLICIT_TOOLS or HOST_SENSITIVE_PATTERNS.search(serialized_args):
            reason = f"触发 Level 3 安全红线拦截（工具={tool_name}, 参数特征命中敏感资源保护）"
            self.store.record_security_audit(
                {
                    "project_id": project_id,
                    "task_id": task_id,
                    "actor_id": actor_id,
                    "tool_name": tool_name,
                    "risk_level": "LEVEL_3_FORBIDDEN",
                    "decision": "DENIED",
                    "reason": reason,
                    "target_resource": target_res[:240],
                }
            )
            raise RiskGateDeniedError(reason, risk_level="LEVEL_3_FORBIDDEN")

        if tool_name in LEVEL_2_TOOLS:
            self.store.record_security_audit(
                {
                    "project_id": project_id,
                    "task_id": task_id,
                    "actor_id": actor_id,
                    "tool_name": tool_name,
                    "risk_level": "LEVEL_2_WORKSPACE_WRITE",
                    "decision": "REQUIRE_APPROVAL_OR_SANDBOX",
                    "reason": "工作区修改或沙箱验证操作已纳入受控审批链",
                    "target_resource": target_res[:240],
                }
            )
            return "LEVEL_2_WORKSPACE_WRITE"

        if tool_name in LEVEL_1_TOOLS:
            return "LEVEL_1_READ_ONLY"

        # 未注册的未知工具默认按最小权限原则拦截
        reason = f"未列入白名单的未知 MCP 工具：{tool_name}"
        self.store.record_security_audit(
            {
                "project_id": project_id,
                "task_id": task_id,
                "actor_id": actor_id,
                "tool_name": tool_name,
                "risk_level": "LEVEL_3_FORBIDDEN",
                "decision": "DENIED",
                "reason": reason,
                "target_resource": target_res[:240],
            }
        )
        raise RiskGateDeniedError(reason, risk_level="LEVEL_3_FORBIDDEN")


class PublicStatelessMCPGateway:
    """公共无状态 Streamable HTTP MCP 服务端：强制透传并校验短期身份与 project_id 作用域。"""

    def __init__(self, store: CloudStore, risk_gate: RiskGateController) -> None:
        self.store = store
        self.risk_gate = risk_gate
        self._project_issues: dict[str, list[dict[str, str]]] = {}

    def seed_project_issues(self, project_id: str, issues: list[dict[str, str]]) -> None:
        self._project_issues[project_id] = list(issues)

    def call_tool(
        self,
        *,
        identity_token: str,
        target_project_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        task_id: str = "",
    ) -> dict[str, Any]:
        try:
            claims = verify_scoped_identity_token(
                identity_token,
                expected_project_id=target_project_id,
            )
        except PermissionDeniedError as exc:
            self.store.record_security_audit(
                {
                    "project_id": target_project_id,
                    "task_id": task_id,
                    "actor_id": "unverified_caller",
                    "tool_name": tool_name,
                    "risk_level": "LEVEL_3_FORBIDDEN",
                    "decision": "DENIED_SCOPE",
                    "reason": str(exc),
                    "target_resource": f"project:{target_project_id}",
                }
            )
            raise

        require_permission(
            claims.role,
            "project:read",
            user_id=claims.user_id,
            project_id=claims.project_id,
        )
        self.risk_gate.evaluate_and_audit(
            project_id=claims.project_id,
            task_id=task_id,
            actor_id=claims.user_id,
            tool_name=tool_name,
            arguments=arguments,
        )

        proj = self.store.get_project(target_project_id)
        if not proj:
            raise ValueError(f"项目不存在：{target_project_id}")

        if tool_name == "mcp_project_issues":
            issues = self._project_issues.get(
                target_project_id,
                [
                    {
                        "issue_id": "ISS-101",
                        "title": "折扣与税费结算模块对优惠券全额抵扣边界抛异常或算错",
                        "status": "OPEN",
                    },
                    {
                        "issue_id": "ISS-88",
                        "title": "[存量历史技术债] legacy_exporter 旧报表小数位格式待重构",
                        "status": "KNOWN_DEBT",
                    },
                ],
            )
            return {"project_id": target_project_id, "issues": issues}

        if tool_name == "mcp_repo_search":
            pattern = str(arguments.get("query") or arguments.get("pattern") or "")
            matches = _safe_search_files(Path(proj["repo_path"]), pattern)
            return {
                "project_id": target_project_id,
                "succeeded": True,
                "output": matches,
            }

        if tool_name == "mcp_engineering_docs":
            topic = str(arguments.get("topic") or "general")
            shared_memories = [
                m
                for m in self.store.list_memories(target_project_id)
                if m["tier"] == "project_shared" and m["status"] == "PUBLISHED"
            ]
            return {
                "project_id": target_project_id,
                "topic": topic,
                "shared_guidelines": [
                    {"title": m["title"], "module_tag": m["module_tag"], "content": m["content"]}
                    for m in shared_memories[:6]
                ],
            }

        raise RiskGateDeniedError(f"公共无状态 MCP 不支持工具：{tool_name}")


_SKIP_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"})
# Agent 不得改动的测试与检查配置：改了就能让测试“刷通过”
PROTECTED_AGENT_FILENAMES = frozenset({"conftest.py"}) | PROTECTED_CONFIG_FILENAMES


def _is_test_file(rel_posix: str) -> bool:
    name = rel_posix.rsplit("/", 1)[-1]
    return (
        rel_posix.startswith("tests/")
        or "/tests/" in rel_posix
        or (name.startswith("test_") and name.endswith(".py"))
        or name.endswith("_test.py")
    )


class TaskStatefulMCPSession:
    """绑定单一任务隔离 Worktree 的有状态 MCP 会话（严禁跨任务实例复用）。

    Agent 的写操作只进入会话内的暂存区（staged_files），读操作优先读暂存内容；
    审批通过前工作区磁盘上的文件不会被改动。
    """

    def __init__(
        self,
        *,
        task_id: str,
        project_id: str,
        actor_id: str,
        worktree_path: str | Path,
        risk_gate: RiskGateController,
    ) -> None:
        self.task_id = task_id
        self.project_id = project_id
        self.actor_id = actor_id
        self.worktree_root = Path(worktree_path).resolve()
        self.risk_gate = risk_gate
        self.staged_files: dict[str, str] = {}
        # 会话创建时已存在的测试文件：只允许新增测试，不允许改写或删减已有测试
        self._baseline_test_files = {
            p.relative_to(self.worktree_root).as_posix()
            for p in self._iter_files(self.worktree_root)
            if _is_test_file(p.relative_to(self.worktree_root).as_posix())
        }

    @staticmethod
    def _iter_files(root: Path) -> list[Path]:
        out: list[Path] = []
        for fp in sorted(root.rglob("*")):
            rel_parts = fp.relative_to(root).parts
            if any(part in _SKIP_DIRS for part in rel_parts) or not fp.is_file():
                continue
            out.append(fp)
        return out

    def _read_overlay_text(self, rel_posix: str) -> str:
        if rel_posix in self.staged_files:
            return self.staged_files[rel_posix]
        target_fp = resolve_workspace_path(self.worktree_root, rel_posix)
        return target_fp.read_text(encoding="utf-8")

    def _overlay_file_map(self) -> dict[str, str | None]:
        """工作区文件 + 暂存改动后的相对路径视图（值为 None 表示读磁盘）。"""
        view: dict[str, str | None] = {
            fp.relative_to(self.worktree_root).as_posix(): None
            for fp in self._iter_files(self.worktree_root)
        }
        for rel, text in self.staged_files.items():
            view[rel] = text
        return view

    def _audit_denied(self, tool_name: str, decision: str, reason: str, target: str) -> None:
        self.risk_gate.store.record_security_audit(
            {
                "project_id": self.project_id,
                "task_id": self.task_id,
                "actor_id": self.actor_id,
                "tool_name": tool_name,
                "risk_level": "LEVEL_3_FORBIDDEN",
                "decision": decision,
                "reason": reason,
                "target_resource": target[:240],
            }
        )

    def stage_file_write(
        self,
        rel_path: str,
        content: str,
        *,
        caller_task_id: str | None = None,
    ) -> dict[str, Any]:
        """把整文件改动写入暂存区（Level 2，等待审批），拒绝改写测试配置与已有测试文件。"""
        self.assert_task_isolation(caller_task_id or self.task_id)
        self.risk_gate.evaluate_and_audit(
            project_id=self.project_id,
            task_id=self.task_id,
            actor_id=self.actor_id,
            tool_name="propose_patch",
            arguments={"path": rel_path},
        )
        try:
            resolved = resolve_workspace_path(self.worktree_root, rel_path)
        except PathSecurityError as exc:
            self._audit_denied("propose_patch", "DENIED_PATH_BOUNDARY", str(exc), rel_path)
            raise RiskGateDeniedError(str(exc)) from exc
        norm_rel = resolved.relative_to(self.worktree_root).as_posix()
        name = norm_rel.rsplit("/", 1)[-1].lower()
        if name in PROTECTED_AGENT_FILENAMES or norm_rel in self._baseline_test_files:
            reason = f"禁止 Agent 改写测试配置或已有测试文件：{norm_rel}（只能修改源码或新增测试）"
            self._audit_denied("propose_patch", "DENIED_PROTECTED_FILE", reason, norm_rel)
            raise RiskGateDeniedError(reason, risk_level="LEVEL_3_FORBIDDEN")
        self.staged_files[norm_rel] = content
        return {"path": norm_rel, "bytes": len(content.encode("utf-8")), "staged_files": len(self.staged_files)}

    def stage_replace_in_file(
        self,
        rel_path: str,
        old_text: str,
        new_text: str,
        *,
        caller_task_id: str | None = None,
    ) -> dict[str, Any]:
        """精确替换一处文本；找不到或出现多次都拒绝，避免模型改错位置。"""
        self.assert_task_isolation(caller_task_id or self.task_id)
        try:
            norm_rel = resolve_workspace_path(self.worktree_root, rel_path).relative_to(
                self.worktree_root
            ).as_posix()
            current = self._read_overlay_text(norm_rel)
        except PathSecurityError as exc:
            self._audit_denied("propose_patch", "DENIED_PATH_BOUNDARY", str(exc), rel_path)
            raise RiskGateDeniedError(str(exc)) from exc
        hits = current.count(old_text) if old_text else 0
        if hits == 0:
            raise ValueError(f"{norm_rel} 中找不到要替换的原文，请先 read_file 确认最新内容")
        if hits > 1:
            raise ValueError(f"{norm_rel} 中原文出现 {hits} 次，请带上更多上下文使其唯一")
        return self.stage_file_write(norm_rel, current.replace(old_text, new_text, 1))

    def materialize_overlay(self, dest_dir: Path) -> Path:
        """把工作区快照与暂存改动写到临时目录，供沙箱运行测试（不碰真实工作区）。"""
        dest_dir.mkdir(parents=True, exist_ok=True)
        for rel, staged in self._overlay_file_map().items():
            out = dest_dir / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            if staged is None:
                out.write_bytes((self.worktree_root / rel).read_bytes())
            else:
                out.write_text(staged, encoding="utf-8")
        return dest_dir

    def assert_task_isolation(self, caller_task_id: str) -> None:
        if caller_task_id != self.task_id:
            self.risk_gate.store.record_security_audit(
                {
                    "project_id": self.project_id,
                    "task_id": caller_task_id,
                    "actor_id": self.actor_id,
                    "tool_name": "stateful_mcp_session",
                    "risk_level": "LEVEL_3_FORBIDDEN",
                    "decision": "DENIED_CROSS_TASK",
                    "reason": f"禁止任务 {caller_task_id} 跨实例访问任务 {self.task_id} 的有状态 MCP 会话",
                    "target_resource": str(self.worktree_root),
                }
            )
            raise PermissionDeniedError(
                f"有状态 MCP 实例隔离拦截：会话归属 {self.task_id}，拒绝 {caller_task_id} 调用",
                code="MCP_CROSS_TASK_FORBIDDEN",
            )

    def invoke_read_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        caller_task_id: str | None = None,
    ) -> dict[str, Any]:
        self.assert_task_isolation(caller_task_id or self.task_id)
        self.risk_gate.evaluate_and_audit(
            project_id=self.project_id,
            task_id=self.task_id,
            actor_id=self.actor_id,
            tool_name=tool_name,
            arguments=arguments,
        )
        try:
            if tool_name == "list_files":
                rel = str(arguments.get("directory") or "").strip().strip("/")
                if rel not in {"", "."}:
                    resolve_workspace_path(self.worktree_root, rel, allow_root=True)
                prefix = "" if rel in {"", "."} else rel + "/"
                recursive = bool(arguments.get("recursive"))
                seen: dict[str, bool] = {}
                for path in self._overlay_file_map():
                    if not path.startswith(prefix):
                        continue
                    rest = path[len(prefix) :]
                    if recursive or "/" not in rest:
                        seen[path] = False
                    else:
                        seen[prefix + rest.split("/", 1)[0]] = True
                entries = [{"path": p, "is_dir": d} for p, d in sorted(seen.items())]
                return {"succeeded": True, "output": {"entries": entries}, "error": None}
            if tool_name == "read_file":
                rel = resolve_workspace_path(self.worktree_root, str(arguments["path"])).relative_to(
                    self.worktree_root
                ).as_posix()
                content = self._read_overlay_text(rel)
                start = int(arguments.get("start_line") or 0)
                end = int(arguments.get("end_line") or 0)
                if start > 0 or end > 0:
                    lines = content.splitlines(keepends=True)
                    lo = max(start, 1)
                    hi = end if end > 0 else len(lines)
                    content = "".join(lines[lo - 1 : hi])
                return {
                    "succeeded": True,
                    "output": {"path": rel, "content": content, "staged": rel in self.staged_files},
                    "error": None,
                }
            if tool_name == "search_code":
                pat = str(arguments.get("pattern") or arguments.get("query") or "")
                matches: list[dict[str, Any]] = []
                if pat:
                    for path in sorted(self._overlay_file_map()):
                        try:
                            text = self._read_overlay_text(path)
                        except (UnicodeDecodeError, OSError):
                            continue
                        for lineno, line in enumerate(text.splitlines(), start=1):
                            if pat in line:
                                matches.append({"path": path, "line": lineno, "snippet": line.strip()[:200]})
                                if len(matches) >= 40:
                                    break
                        if len(matches) >= 40:
                            break
                return {"succeeded": True, "output": {"matches": matches}, "error": None}
        except PathSecurityError as exc:
            self.risk_gate.store.record_security_audit(
                {
                    "project_id": self.project_id,
                    "task_id": self.task_id,
                    "actor_id": self.actor_id,
                    "tool_name": tool_name,
                    "risk_level": "LEVEL_3_FORBIDDEN",
                    "decision": "DENIED_PATH_BOUNDARY",
                    "reason": exc.args[0],
                    "target_resource": str(arguments),
                }
            )
            raise RiskGateDeniedError(exc.args[0]) from exc
        raise RiskGateDeniedError(f"只读子集不允许调用工具：{tool_name}")

    def stage_patch_proposal_preview(
        self,
        updated_files: dict[str, str],
        *,
        caller_task_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, str | None], dict[str, str]]:
        """校验目标路径合法性并计算多文件 Unified Diff 预览（不直接落盘，等待 Maintainer CAS 审批）。"""
        self.assert_task_isolation(caller_task_id or self.task_id)
        file_diffs: list[dict[str, Any]] = []
        original_files: dict[str, str | None] = {}
        clean_patched: dict[str, str] = {}

        for rel_path, new_content in updated_files.items():
            self.risk_gate.evaluate_and_audit(
                project_id=self.project_id,
                task_id=self.task_id,
                actor_id=self.actor_id,
                tool_name="propose_patch",
                arguments={"path": rel_path},
            )
            try:
                resolved = resolve_workspace_path(self.worktree_root, rel_path)
            except PathSecurityError as exc:
                self.risk_gate.store.record_security_audit(
                    {
                        "project_id": self.project_id,
                        "task_id": self.task_id,
                        "actor_id": self.actor_id,
                        "tool_name": "propose_patch",
                        "risk_level": "LEVEL_3_FORBIDDEN",
                        "decision": "DENIED_PATH_BOUNDARY",
                        "reason": str(exc),
                        "target_resource": rel_path,
                    }
                )
                raise RiskGateDeniedError(str(exc)) from exc

            norm_rel = resolved.relative_to(self.worktree_root).as_posix()
            old_content = (
                resolved.read_text(encoding="utf-8") if resolved.exists() else None
            )
            original_files[norm_rel] = old_content
            clean_patched[norm_rel] = new_content

            old_lines = (old_content or "").splitlines(keepends=True)
            new_lines = new_content.splitlines(keepends=True)
            diff_txt = "".join(
                difflib.unified_diff(
                    old_lines,
                    new_lines,
                    fromfile=f"a/{norm_rel}",
                    tofile=f"b/{norm_rel}",
                )
            )
            added = sum(
                1 for ln in diff_txt.splitlines() if ln.startswith("+") and not ln.startswith("+++")
            )
            removed = sum(
                1 for ln in diff_txt.splitlines() if ln.startswith("-") and not ln.startswith("---")
            )
            file_diffs.append(
                {
                    "path": norm_rel,
                    "is_new": old_content is None,
                    "added_lines": added,
                    "removed_lines": removed,
                    "unified_diff": diff_txt,
                }
            )
        return file_diffs, original_files, clean_patched
