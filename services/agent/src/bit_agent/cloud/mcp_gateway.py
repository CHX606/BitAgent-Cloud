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

from bit_agent.cloud import lessons
from bit_agent.cloud.db import CloudStore
from bit_agent.cloud.disclosure import DENIED, PrivateFiles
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
                    "reason": "只改任务自己的工作副本，合并前要审批",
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
            issues = self._project_issues.get(target_project_id, [])  # 没接需求系统就是空的，不能拿演示数据充数
            return {"project_id": target_project_id, "issues": issues}

        if tool_name == "mcp_repo_search":
            pattern = str(arguments.get("query") or arguments.get("pattern") or "")
            matches = _safe_search_files(Path(proj["repo_path"]), pattern)
            private = PrivateFiles(str(proj.get("private_paths") or ""), Path(proj["repo_path"]))
            matches = [m for m in matches if not private.match(str(m.get("path") or ""))] if private else matches
            return {
                "project_id": target_project_id,
                "succeeded": True,
                "output": matches,
            }

        if tool_name == "mcp_engineering_docs":
            topic = str(arguments.get("topic") or "general")
            shared_memories = lessons.applied(self.store.list_memories(target_project_id))
            return {
                "project_id": target_project_id,
                "topic": topic,
                "shared_guidelines": [
                    {"title": m["title"], "module_tag": m["module_tag"], "content": m["content"]}
                    for m in shared_memories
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
        allow_test_edits: bool = False,
        extra_editable: set[str] | None = None,
        private_paths: str = "",
    ) -> None:
        self.task_id = task_id
        # 同步主干时有冲突的文件：不管是不是测试或配置，都必须能改（要删掉冲突标记）
        self.extra_editable = set(extra_editable or ())
        # 项目开启后允许改写已有测试（测试配置和 conftest 仍然禁止）；改了哪些记在 modified_tests 里
        self.allow_test_edits = allow_test_edits
        self.modified_tests: set[str] = set()
        self.project_id = project_id
        self.actor_id = actor_id
        self.worktree_root = Path(worktree_path).resolve()
        self.private = PrivateFiles(private_paths, self.worktree_root)  # 不许发给 AI 的文件
        self.risk_gate = risk_gate
        # 值为 None 表示删除这个文件
        self.staged_files: dict[str, str | None] = {}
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
            if (text := self.staged_files[rel_posix]) is None:
                raise FileNotFoundError(f"{rel_posix} 已经被你删除了")
            return text
        target_fp = resolve_workspace_path(self.worktree_root, rel_posix)
        return target_fp.read_text(encoding="utf-8")

    def _overlay_file_map(self) -> dict[str, str | None]:
        """工作区文件 + 暂存改动后的相对路径视图（值为 None 表示读磁盘）。"""
        view: dict[str, str | None] = {
            fp.relative_to(self.worktree_root).as_posix(): None
            for fp in self._iter_files(self.worktree_root)
        }
        for rel, text in self.staged_files.items():
            if text is None:
                view.pop(rel, None)
            else:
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
        self._check_editable(norm_rel, content)
        self.staged_files[norm_rel] = content
        return {"path": norm_rel, "bytes": len(content.encode("utf-8")), "staged_files": len(self.staged_files)}

    def stage_delete(self, rel_path: str) -> dict[str, Any]:
        """删除一个文件（改名就是删旧的、写新的）；受保护的规则和改文件一样。"""
        try:
            resolved = resolve_workspace_path(self.worktree_root, rel_path)
        except PathSecurityError as exc:
            self._audit_denied("propose_patch", "DENIED_PATH_BOUNDARY", str(exc), rel_path)
            raise RiskGateDeniedError(str(exc)) from exc
        norm_rel = resolved.relative_to(self.worktree_root).as_posix()
        if not resolved.is_file():
            if self.staged_files.pop(norm_rel, None) is None:
                raise ValueError(f"没有这个文件：{norm_rel}")
            return {"path": norm_rel, "staged_files": len(self.staged_files)}  # 这一轮自己新建的，撤掉就行
        try:
            resolved.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"{norm_rel} 是二进制文件，平台还不支持删除") from exc
        self._check_editable(norm_rel, None)
        self.staged_files[norm_rel] = None
        return {"path": norm_rel, "staged_files": len(self.staged_files)}

    def _deny_private(self, norm_rel: str, tool: str) -> None:
        if self.private.match(norm_rel):
            self._audit_denied(tool, "DENIED_PRIVATE_FILE", DENIED, norm_rel)
            raise RiskGateDeniedError(f"{norm_rel}：{DENIED}")

    def _check_editable(self, norm_rel: str, content: str | None) -> None:
        self._deny_private(norm_rel, "propose_patch")
        name = norm_rel.rsplit("/", 1)[-1].lower()
        if norm_rel in self.extra_editable:
            if norm_rel in self._baseline_test_files:
                self.modified_tests.add(norm_rel)
        elif norm_rel in self._baseline_test_files and name not in PROTECTED_AGENT_FILENAMES and self.allow_test_edits:
            self.modified_tests.add(norm_rel)
        elif name == "pyproject.toml" and content is not None and self._same_pytest_settings(norm_rel, content):
            pass  # 加依赖、改版本是正常开发；只有动到测试配置那几段才拦
        elif name in PROTECTED_AGENT_FILENAMES or norm_rel in self._baseline_test_files:
            what = "pyproject.toml 里的测试配置（[tool.pytest]、[tool.ruff]），依赖等其他内容可以改" if name == "pyproject.toml" else "测试配置或已有测试文件"
            reason = f"禁止 Agent 改写{what}：{norm_rel}"
            self._audit_denied("propose_patch", "DENIED_PROTECTED_FILE", reason, norm_rel)
            raise RiskGateDeniedError(reason, risk_level="LEVEL_3_FORBIDDEN")

    def _same_pytest_settings(self, norm_rel: str, content: str) -> bool:
        import tomllib

        def pick(text: str) -> Any:
            tool = tomllib.loads(text).get("tool") or {}
            return {k: tool.get(k) for k in ("pytest", "ruff", "coverage", "tox")}

        fp = self.worktree_root / norm_rel
        try:
            return pick(content) == pick(fp.read_text(encoding="utf-8") if fp.is_file() else "")
        except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError):
            return False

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
            self._deny_private(norm_rel, "propose_patch")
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

    def restage_previous(
        self, files: dict[str, str | None], originals: dict[str, str | None]
    ) -> dict[str, list[str]]:
        """把上一轮的改动（待审批补丁或熔断时存下的草稿）重新放进暂存区，返工从这里接着做。

        不能整文件照搬：上一轮之后磁盘可能变了（典型是“同步主干”把别人的改动合了进来），
        整文件写回会把别人的改动悄悄抹掉。所以以上一轮开始时的内容为基准，三方合并到磁盘现状上：
        - 磁盘已经是上一轮的结果（补丁已提交过）→ 不用暂存；
        - 磁盘还是上一轮开始时的样子 → 原样暂存；
        - 磁盘变了 → 只把上一轮的改动叠加上去；叠不上（有冲突）就以磁盘为准，交给 Agent 处理。
        """
        from bit_agent.cloud.worktree import merge_three_way

        report: dict[str, list[str]] = {"restored": [], "merged": [], "on_disk": [], "conflicts": []}
        for rel, new_text in sorted(files.items()):
            resolved = resolve_workspace_path(self.worktree_root, rel)
            norm_rel = resolved.relative_to(self.worktree_root).as_posix()
            cur = resolved.read_text(encoding="utf-8") if resolved.is_file() else None
            base = originals.get(norm_rel, originals.get(rel))
            if new_text is None and cur is not None and cur != base:
                report["conflicts"].append(norm_rel)  # 上一轮要删，但别人之后改过它：不能悄悄删掉
            elif cur == new_text:
                report["on_disk"].append(norm_rel)
            elif cur == base:
                self.staged_files[norm_rel] = new_text
                report["restored"].append(norm_rel)
            elif cur is None:
                # 上一轮之后这个文件在磁盘上被删了：不擅自复活
                report["conflicts"].append(norm_rel)
            else:
                merged, clean = merge_three_way(base or "", cur, new_text)
                if not clean:
                    report["conflicts"].append(norm_rel)
                elif merged == cur:
                    report["on_disk"].append(norm_rel)
                else:
                    self.staged_files[norm_rel] = merged
                    report["merged"].append(norm_rel)
        return report

    def materialize_overlay(self, dest_dir: Path) -> Path:
        """把工作区快照与暂存改动写到临时目录，供沙箱运行测试（不碰真实工作区）。"""
        dest_dir.mkdir(parents=True, exist_ok=True)
        for rel, staged in self._overlay_file_map().items():
            out = dest_dir / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            if staged is None:
                out.write_bytes((self.worktree_root / rel).read_bytes())
            else:
                out.write_text(staged, encoding="utf-8", newline="")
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
                self._deny_private(rel, "read_file")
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
                        if self.private.match(path):
                            continue
                        try:
                            text = self._read_overlay_text(path)
                        except (UnicodeDecodeError, OSError, PathSecurityError):
                            # .env 这类不许读的文件跳过就行，不能让整次搜索失败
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
        updated_files: dict[str, str | None],
        *,
        caller_task_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, str | None], dict[str, str | None]]:
        """校验目标路径合法性并计算多文件 Unified Diff 预览（不直接落盘，等待 Maintainer CAS 审批）。"""
        self.assert_task_isolation(caller_task_id or self.task_id)
        file_diffs: list[dict[str, Any]] = []
        original_files: dict[str, str | None] = {}
        clean_patched: dict[str, str | None] = {}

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
            new_lines = (new_content or "").splitlines(keepends=True)
            diff_lines = list(
                difflib.unified_diff(
                    old_lines,
                    new_lines,
                    fromfile=f"a/{norm_rel}",
                    tofile=f"b/{norm_rel}",
                )
            )
            # 文件末尾没有换行时 difflib 不补换行，删除行和新增行会粘成一行；按 git 的写法补上说明
            diff_txt = "".join(ln if ln.endswith("\n") else ln + "\n\\ No newline at end of file\n" for ln in diff_lines)
            # 前两行是文件头；正文里以 ++ / -- 开头的代码行照常计数
            added = sum(1 for ln in diff_lines[2:] if ln.startswith("+"))
            removed = sum(1 for ln in diff_lines[2:] if ln.startswith("-"))
            file_diffs.append(
                {
                    "path": norm_rel,
                    "is_new": old_content is None,
                    "is_deleted": new_content is None,
                    "added_lines": added,
                    "removed_lines": removed,
                    "unified_diff": diff_txt,
                }
            )
        # 返工时又改回原样的文件不算改动：留着会误报“改了已有测试”、多要一位审批人，还会误报和别的任务改了同一文件
        unchanged = {p for p, text in clean_patched.items() if original_files[p] == text}
        if unchanged and len(unchanged) < len(clean_patched):
            file_diffs = [d for d in file_diffs if d["path"] not in unchanged]
            for p in unchanged:
                del original_files[p], clean_patched[p]
        return file_diffs, original_files, clean_patched
