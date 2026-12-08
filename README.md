# BitAgent Cloud — 云端多人协同研发 Agent 平台

从单机桌面编程助手演进的多人共享项目研发 Agent 平台。主 Agent 基于 OpenAI Agents SDK 工具调用循环读码、改码、在沙箱里跑测试并多轮修正；平台通过 **`git worktree` 同仓并发隔离、PostgreSQL 异步状态机与单调游标接力、Docker 禁网容器预热池（增量基线差分验收）以及动静分离三级风控 MCP 网关**，解决多人并发操作同一代码仓库时的工作区锁冲突、发起人离线阻塞审批与宿主机执行逃逸问题。

---

## 核心工程能力

1. **主 Agent 工具调用循环（OpenAI Agents SDK，`cloud/agent_loop.py`）**
   - 工具集：`list_files / read_file / search_code / write_file / replace_in_file / run_tests / delegate_investigation / submit_patch`。写操作只进入有状态 MCP 会话的暂存区，维护者审批前不落盘；改写已有测试文件或 `pyproject.toml`、`pytest.ini`、`conftest.py` 等测试配置会被网关拒绝并写入审计。
   - `run_tests` 把“工作区 + 暂存改动”打包进 Docker 禁网热池执行 pytest，Agent 根据结果多轮修正，最后调用 `submit_patch` 结束循环。
   - 只读调查子 Agent 有三种模式：`off`（不提供）/ `optional`（主 Agent 自行决定）/ `investigate_first`（编排器先固定派出 3 个子 Agent 并行调查）。每个子 Agent 都是真实的模型调用，只拿到只读工具，同一任务内并发上限 3（`asyncio.Semaphore`）。
   - 预算：每次调用模型前按“估算输入 + 预留输出”预检，余额不足直接熔断、不发请求；调用后把真实用量（含子 Agent）原子记账，超限立即熔断，熔断异常不会被 SDK 当成普通工具错误吞掉；项目每日预算按 UTC 日期自动清零。
   - 上下文：每次调用前经 `ContextManager` 做 75% -> 60% 水位线压缩与超长工具输出 SHA-256 外置；系统指令 = 静态契约 + 项目稳定结构，跨轮次不变，便于命中模型侧前缀缓存。

2. **有界槽位调度器（`cloud/scheduler.py`）**
   - Agent 运行与沙箱验收都要领取执行槽位；任务进入 `WAITING_APPROVAL` 后立即归还槽位，等人审批期间不占资源，批准后验收阶段重新排队。槽位数同时限定并发 Agent 数与并发沙箱数，避免任务洪峰时无限拉起容器。

3. **PostgreSQL 状态机与并发一致性**
   - `QUEUED -> RUNNING -> WAITING_APPROVAL -> RESUMING -> VERIFYING -> SUCCEEDED / FAILED / CANCELLED`，状态跃迁按 `version` 做 CAS，状态变更与对应事件在同一事务提交。
   - 事件追加先锁任务行，再用单条 `INSERT … SELECT MAX(seq)+1` 生成序号，保证 `(task_id, seq)` 连续，供 SSE 游标断线回放；Token 计量改为 `SET x = x + ?` 原子更新；PostgreSQL 走连接池。
   - 跨成员接力审批：补丁审批单乐观锁 CAS，两人同时批准只放行一人（另一人 409）。

4. **四级 RBAC 与 `git worktree` 同仓并发隔离**
   - `owner / maintainer / developer / viewer` 四级权限；每个任务 `git worktree add -b agent/<task_id>` 派生独立工作目录并共享对象库，合并前做快进 / 三方冲突预检。
   - 创建 worktree 后校验其确实挂在该项目主仓库上；提交前再次校验目录是独立 worktree，防止 git 向上解析到外层仓库、把提交写错地方（压测中实际暴露过该问题，见下文）。

5. **Docker 禁网沙箱预热池与增量基线差分验收**
   - 容器运行于 `--network none`、`--cpus=1.0`、`--memory=512m`、`--pids-limit=64`、只读根文件系统与非 root 用户，`.git` 与测试配置以 root 只读方式挂入；预热容器领用即毁、异步补池，后台巡检清理超时孤儿容器。
   - 验收时并行跑基线提交与补丁分支，区分**历史存量失败**、**本轮修复**与**新增回归**，有新增回归即阻止合并并回滚工作区。

6. **动静分离 MCP 网关与三层团队记忆**
   - 公共无状态 MCP 校验绑定 `project_id` 的短期 HMAC 令牌，拦截跨项目越权；有状态 MCP 严格绑定单任务 worktree；网关三级风险门禁并落库 `security_audit_logs`。
   - `personal -> task -> project_shared` 三层团队记忆，CAS 审批与按版本回滚。

7. **多人协同 Web 控制台（`apps/cloud-web`）**：React 19 + TypeScript + Vite。

---

## 本仓库实测基准记录

原始数据均在 `benchmarks/results/`（PostgreSQL 16、Redis 7.4、Docker Engine 29.7、模型 `deepseek-flash`）。

### Phase 4：30 个修 bug 任务端到端评测（`phase4_bugfix_eval.json`，2026-12-06）

评测集参照 SWE-bench 的做法自建：10 个小型 Python 项目（购物车计价、限流器、语义化版本、日期工具、LRU 缓存、文本 slug、库存分仓、账单报表、权限策略、重试策略）× 每个 3 个注入缺陷。Agent 只拿到问题描述与可见测试；评分时放入隐藏验收测试，“解决” = 隐藏测试全部通过且原有可见测试不回归。其中 4 个项目（12 个任务）带一条与缺陷无关、修复前就失败的历史用例。评测前脚本自动验证 30 个任务全部有效。流程：Agent 循环 -> 待审批 -> 维护者批准 -> 沙箱基线差分验收 -> 隐藏测试评分，4 个槽位并发。

| 子 Agent 模式 | 解决 | 平均 Token | 前缀缓存命中 | 主 Agent 调用均值 | 单任务 Agent 耗时中位数 |
| --- | --- | --- | --- | --- | --- |
| `off` | 30/30 | 38,925 | 87.5% | 8.9 | 22.1s |
| `optional`（模型 30 个任务都没有主动派子 Agent） | 30/30 | 41,103 | 87.5% | 9.0 | 34.4s |
| `investigate_first`（87 次子 Agent 运行） | 29/30 | 72,332 | 82.3% | 7.4 | 47.2s |

- 验收门禁对比（同一批补丁）：“测试全绿才放行”把 12 个正确补丁全部误拒（均在带历史失败用例的项目里）；基线差分门禁 0 误拒、0 误放。
- `investigate_first` 唯一失败的任务是单任务 Token 预算预检熔断（已用 184,508 + 下一次预估 23,276 > 上限 200,000），请求未发出。
- 结论与局限：这些任务都是小仓库里的单点缺陷，三种模式的解决率都接近封顶，只能说明流程端到端可用，不能代表模型在大型真实仓库上的能力；在这类小仓库上先派子 Agent 调查让 Token 增加 86%、耗时翻倍而解决率没有提升，因此默认使用 `off` / `optional`。更难的任务集（如 SWE-bench Lite 子集）尚未评测。

### Phase 5：多人并发压测（`phase5_concurrency_stress.json`）

40 个任务、4 名开发者同时提交，8 个执行槽位、4 个预热容器；模型用脚本化模型（固定 3 次工具调用，每次 0.3~1.2s 随机延迟），测的是平台本身。每个补丁由两名维护者同时点批准。

- 40/40 任务 `SUCCEEDED`；事件序号无断档、非法状态跃迁 0、40 个分支互不相同；Token 账本：各任务之和 = 项目当日总账 = 预期 110,400；结束后残留沙箱容器 0。
- 40 次“双人同时批准”全部只放行一人（40 次 409）；吞吐 48.4 任务/分钟，槽位利用率 90.1%，Agent 阶段排队 P50 5.5s / P95 10.9s。
- 对照实验（16 线程 × 50 次，原样复制旧实现）：旧版“先读后写”计量 800 次只记上 52 次（丢失 748 次更新），新版原子计量 0 丢失；旧版 `MAX+1` 事件追加 724 次主键冲突，新版 800 次全部写入且序号连续。
- 压测暴露的问题：上一次压测异常退出后，Windows 上 `rmtree(ignore_errors=True)` 删不掉只读的 git 对象文件，残缺仓库导致新建的 worktree 无效，git 解析到了平台自身仓库。已增加 worktree 归属校验与提交前校验，并补充单测。

### Phase 1-3（早期基准）

- 8 个同仓并发分支：`git worktree` 平均 362.61ms，对比完整克隆 461.02ms（`phase1_worktree_handoff_bench.json`）。
- 沙箱：冷启动 `docker run` 端到端 P50 1177.36ms，3 容器热池 P50 849.04ms（`phase2_sandbox_pool_bench.json`）。
- 单任务在线全链路 + 跨会话审批 + 基线差分（`phase3_e2e_agent_workflow.json`，旧版单次调用流程，已被 Phase 4 取代）。

---

## 本地启动与验证

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e . pytest pytest-asyncio
Copy-Item .env.example .env  # 首次配置，设置模型服务的 BASE_URL、API_KEY 和 MODEL

# 1. 启动 PostgreSQL (15432)、Redis (16380) 并构建受限沙箱镜像
docker compose up -d
docker build -t bitagent-sandbox:py-node -f infra/sandbox.Dockerfile .

# 2. 运行全部测试（Agent 循环 / 预算 / 调度 / 并发账本 / RBAC / worktree / 沙箱与 MCP 安全）
.\.venv\Scripts\python.exe -m pytest tests/ -q

# 3. 复现评测（需要 .env 中的 API_KEY / BASE_URL / MODEL）
.\.venv\Scripts\python.exe -m benchmarks.run_phase4_bugfix_eval --slots 4
.\.venv\Scripts\python.exe -m benchmarks.run_phase5_concurrency_stress --tasks 40 --slots 8

# 4. 启动后端服务 (18200) 与前端控制台 (5174)
.\.venv\Scripts\python.exe -m uvicorn bit_agent.cloud_api:app --host 127.0.0.1 --port 18200
cd apps/cloud-web && npm install && npm test && npm run build && npm run dev
```
