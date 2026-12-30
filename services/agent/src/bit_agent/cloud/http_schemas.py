"""HTTP 接口的请求体定义和少量通用工具（从 http_app.py 拆出）。"""

from __future__ import annotations

import json
import os
from datetime import date
from typing import Annotated, Any

from fastapi import HTTPException
from pydantic import AfterValidator, BaseModel, Field

from bit_agent.cloud.paths import PROJECT_ROOT
from bit_agent.cloud.rbac import ProjectRole

# 数据库的整数列放得下的最大值：更大的数直接按参数错误退回，不能带进 SQL
MAX_DB_INT = 2**31 - 1
RowNumber = Annotated[int, Field(ge=1, le=MAX_DB_INT)]


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    return default if not raw else raw in {"1", "true", "yes", "on"}


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=1, max_length=200)
    # 浏览器登录只用 HttpOnly Cookie；脚本、命令行等需要令牌时显式要求在响应里返回
    token_in_body: bool = False


class SetupBody(BaseModel):
    """全新安装时创建第一个管理员账号。"""

    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    display_name: str = Field(default="", max_length=120)
    password: str = Field(min_length=8, max_length=200)


class InviteBody(BaseModel):
    """生成邀请链接：max_uses 为 0 表示不限次数。"""

    role: str = Field(default="developer", pattern="^(developer|maintainer|viewer)$")
    days: int = Field(default=7, ge=1, le=90)
    max_uses: int = Field(default=0, ge=0, le=500)


class InviteTokenBody(BaseModel):
    token: str = Field(min_length=10, max_length=100)


class InviteRegisterBody(InviteTokenBody):
    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    display_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=8, max_length=200)


class GuideBody(BaseModel):
    """新手教程：看完了哪几段；off 不传表示不改。"""

    done: list[Annotated[str, Field(pattern=r"^[a-z][a-z-]{0,39}$")]] = Field(default_factory=list, max_length=30)
    off: bool | None = None


class NotifySettingsBody(BaseModel):
    email_enabled: bool
    kinds: list[str] = Field(default_factory=list, max_length=20)


class EmailBody(BaseModel):
    email: str = Field(min_length=3, max_length=200)


class EmailCodeBody(BaseModel):
    code: str = Field(min_length=4, max_length=12)


class ProjectSettingsBody(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=120)
    daily_token_budget: int | None = Field(default=None, ge=500, le=100_000_000)
    max_steps_per_task: int | None = Field(default=None, ge=2, le=100)
    # 单个任务（含每轮返工）最多花多少 Token
    task_token_budget: int | None = Field(default=None, ge=10_000, le=5_000_000)
    # 允许 Agent 修改已有测试：改动会在审批时单独列出，必须有维护者批准
    allow_test_edits: bool | None = None
    # 封版原因：不为空时只有所有者能合并；空字符串解除
    merge_freeze: str | None = Field(default=None, max_length=200)
    # 装依赖的命令，可以多行；空字符串表示自动判断
    setup_command: str | None = Field(default=None, max_length=2000)
    # 不许发给 AI 的文件或目录，一行一个，写法和审批规则一样
    private_paths: str | None = Field(default=None, max_length=4000)
    # Agent 跑命令和测试时能不能联网
    sandbox_network: bool | None = None
    # 测试命令：空字符串表示自动判断；None 表示不改
    test_command: str | None = Field(default=None, max_length=300)


class WebhookBody(BaseModel):
    kind: str = Field(pattern=r"^(wecom|feishu|generic)$")
    name: str = Field(min_length=1, max_length=40)
    url: str = Field(min_length=10, max_length=500)
    secret: str = Field(default="", max_length=200)
    events: list[str] = Field(default_factory=list, max_length=20)


class WebhookPatchBody(BaseModel):
    enabled: bool | None = None
    events: list[str] | None = Field(default=None, max_length=20)


class AdminFlagBody(BaseModel):
    is_admin: bool


class AdminPasswordBody(BaseModel):
    new_password: str = Field(min_length=8, max_length=200)


class ChangePasswordBody(BaseModel):
    old_password: str
    new_password: str = Field(min_length=8, max_length=200)


class CreateProjectBody(BaseModel):
    project_id: str = Field(min_length=2, max_length=64)
    name: str = Field(min_length=2, max_length=120)
    owner_id: str = ""  # 已忽略：创建者自动成为所有者
    daily_token_budget: int = Field(default=250_000, ge=500, le=100_000_000)
    max_steps_per_task: int = Field(default=20, ge=2, le=100)
    seed_files: dict[str, str] | None = None
    # 导入已有代码：服务器上的仓库路径，或 https:// / git@ 开头的 Git 地址；留空就建一个空仓库
    source_repo: str = Field(default="", max_length=500)
    # 私有仓库的访问令牌（https 地址用）；只存在服务器上，不会返回给页面
    repo_token: str = Field(default="", max_length=500)


class AddMemberBody(BaseModel):
    actor_id: str = ""  # 已忽略
    user_id: str = Field(default="", max_length=64)
    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    display_name: str = Field(default="", max_length=60)
    role: ProjectRole
    initial_password: str | None = Field(default=None, min_length=8, max_length=200)


class ChangeRoleBody(BaseModel):
    role: ProjectRole


class MarkReadBody(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=200)


DUE_ON = r"^(\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01]))?$"


def _real_date(v: str | None) -> str | None:
    """格式对但不存在的日期（2026-02-30）也要拦住。"""
    if v:
        try:
            date.fromisoformat(v)
        except ValueError as exc:
            raise ValueError("日期不存在") from exc
    return v


DueOn = Annotated[str, Field(pattern=DUE_ON), AfterValidator(_real_date)]


class CreateTaskBody(BaseModel):
    project_id: str
    creator_id: str = ""  # 已忽略
    title: str = Field(min_length=2, max_length=160)
    goal: str = Field(min_length=4, max_length=4000)
    # 派给谁；空或自己表示自己做、马上开始。派给别人时先等对方点“开始”
    assignee_id: str = Field(default="", max_length=100)
    priority: int = Field(default=2, ge=0, le=3)
    due_on: DueOn = ""
    # 先出方案：Agent 先只读代码写一页方案，审批人同意后才写代码
    plan_first: bool = False
    # 前置任务：全部合进主干后才能开始
    depends_on: list[str] = Field(default_factory=list, max_length=20)
    auto_run_phase1: bool = True
    use_live_llm: bool = True
    offline_patch_override: dict[str, str] | None = None
    # True 时立即返回任务，Agent 在后台运行，进度经 /stream 推送
    run_in_background: bool = False


class TaskScheduleBody(BaseModel):
    priority: int | None = Field(default=None, ge=0, le=3)
    due_on: DueOn | None = None
    depends_on: list[str] | None = Field(default=None, max_length=20)


class AssignTaskBody(BaseModel):
    assignee_id: str = Field(min_length=1, max_length=100)


class CancelTaskBody(BaseModel):
    reason: str = Field(default="", max_length=500)


class TaskMessageBody(BaseModel):
    author_id: str = ""  # 已忽略
    content: str = Field(min_length=1, max_length=4000)


class DecideApprovalBody(BaseModel):
    reviewer_id: str = ""  # 已忽略
    expected_version: RowNumber
    decision: str = Field(pattern="^(APPROVED|REJECTED)$")
    comment: str = ""
    # 网页传 true：批准后立即返回，验收在后台跑（跑完有提醒）；脚本不传则等验收结果
    background: bool = False


class ApprovalRuleBody(BaseModel):
    pattern: str = Field(min_length=1, max_length=200)
    approver_ids: list[str] = Field(default_factory=list, max_length=20)
    required_approvals: int = Field(default=1, ge=1, le=5)


class MergeTaskBody(BaseModel):
    merger_id: str = ""  # 已忽略
    # 测试跑不起来（Docker 没开）时仍要合并
    force: bool = False
    target_branch: str | None = None


class PublicMCPCallBody(BaseModel):
    target_project_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    task_id: str = ""


class IssueTokenBody(BaseModel):
    user_id: str = ""  # 已忽略
    project_id: str
    ttl_seconds: int = Field(default=300, ge=5, le=3600)


class CreateMemoryBody(BaseModel):
    project_id: str
    author_id: str = ""  # 已忽略
    tier: str = Field(default="task", pattern="^(personal|task|project_shared)$")
    module_tag: str = "general"
    title: str = Field(min_length=2, max_length=160)
    content: str = Field(min_length=4, max_length=3000)


class ReviewMemoryBody(BaseModel):
    reviewer_id: str = ""  # 已忽略
    expected_version: RowNumber
    action: str = Field(pattern="^(approve|reject)$")
    module_tag: str | None = None
    title: str | None = Field(default=None, min_length=2, max_length=160)  # 发布时顺手改的措辞
    content: str | None = Field(default=None, min_length=4, max_length=3000)


class RollbackMemoryBody(BaseModel):
    operator_id: str = ""  # 已忽略
    to_version: RowNumber


_BENCH_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}


def _read_bench_json(filename: str) -> dict[str, Any] | None:
    """读基准结果文件；文件没变就用上次读到的（概览每 10 秒被每个页面刷新一次，不必每次都读盘解析）。"""
    p = PROJECT_ROOT / "benchmarks" / "results" / filename
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return None
    hit = _BENCH_CACHE.get(filename)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        data = None
    _BENCH_CACHE[filename] = (mtime, data)
    return data


def _forbidden(exc: Exception) -> HTTPException:
    return HTTPException(status_code=403, detail=str(exc))
