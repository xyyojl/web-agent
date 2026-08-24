# Web Agent：浏览器任务自动化与评测

架构设计文档（Architecture Design Document）v2.0

基于 PRD v1.0 + Tech Spec v2.0

求职方向：AI Agent 工程师

创建日期：2026/6/29

---

## 0. 文档定位

| **字段** | **内容** |
| --- | --- |
| **上游文档** | PRD v1.0（需求）→ Tech Spec v2.0（实现方案）→ 本文档（架构决策） |
| **核心问题** | 系统为什么这样组织？各层之间如何协作？关键路径是什么？哪里可以扩展？ |
| **与 Tech Spec 的区别** | Tech Spec 说「怎么实现」；本文档说「为什么这样组织」，聚焦设计决策和架构意图 |
| **主要用途** | 面试叙述架构时的思路底稿；GitHub README 架构章节的素材；复盘设计决策的参考 |

## 1. 一句话架构描述

> **30 秒版（面试开场用）**
>
> **这是一个基于 LLM 的 Web Agent，按职责分为七层（L0~L6）：L0 编排层 AgentController 统一调度另外六层——BrowserStateObserver 感知页面状态、WebPlanner 做推理规划、ActionSelector 做工具调用决策、PlaywrightExecutor 执行浏览器操作、TraceLogger 记录每步执行证据、Verifier 自动评测任务结果。系统支持信息查找、页面导航、表单填写、结构化抽取四类任务，有完整的 Eval 体系和失败追溯机制。**

> **5 秒版（简历一行描述）**
>
> LLM 驱动的 Web Agent：七层（L0~L6）协作，覆盖编排 → 感知 → 推理 → 决策 → 执行 → 记录 → 评测全链路，含 45 条分层 Eval case 和多模态消融实验。

## 2. 分层架构视图

### 2.1 架构分层

系统按职责分为七层（L0~L6），每层只做一件事，层间通过 TypedDict 数据结构单向传递：

| **层级** | **层名** | **组件** | **核心职责** | **输出数据** |
| --- | --- | --- | --- | --- |
| **L0** | 编排层 Orchestration | AgentController | 唯一入口，协调所有层，管理生命周期 | AgentResult |
| **L1** | 感知层 Perception | BrowserStateObserver | 从浏览器提取结构化页面状态 | ObserveResult |
| **L2** | 推理层 Reasoning | WebPlanner | 分析任务目标，输出自然语言行动计划 | plan: str |
| **L3** | 决策层 Decision | ActionSelector | Tool Calling，将计划转为结构化动作 | LLMAction |
| **L4** | 执行层 Execution | PlaywrightExecutor + BrowserTools | 驱动浏览器执行动作，返回结果 | ToolResult |
| **L5** | 记录层 Observability | TraceLogger | 持久化每步执行证据（jsonl + 截图） | trace.jsonl report.json |
| **L6** | 评测层 Evaluation | Verifier | 独立于主循环，评测任务结果，汇总指标 | VerifyResult eval_summary.md |

> **💡 为什么推理层和决策层要拆开？**
>
> L2（推理）和 L3（决策）是两次独立的 LLM 调用，而不是合并成一次。
>
> Planner 输出自然语言计划（宽松格式），ActionSelector 基于计划做 Tool Calling（严格 JSON 格式）。
>
> 拆分的好处：可以单独优化推理质量；两个 Prompt 职责清晰，不互相干扰；面试可讲「两阶段决策」。

### 2.2 组件交互图

```text
┌─────────────────────────────────────────────────────────────────┐
│                     AgentController  (L0)                       │
│                      编排层 · 生命周期管理                        	│
└───┬─────────┬──────────────┬──────────────┬────────────┬────────┘
    │         │              │              │            │
    ▼         ▼              ▼              ▼            ▼
┌───────┐ ┌────────┐  ┌──────────┐  ┌──────────┐  ┌─────────┐
│Browser│ │  Web   │  │  Action  │  │Playwright│  │ Trace   │
│State  │ │Planner │  │ Selector │  │ Executor │  │ Logger  │
│Observ.│ │        │  │          │  │          │  │         │
│ (L1)  │ │ (L2)  │  │  (L3)   │  │  (L4)   │  │  (L5)  │
│感知层  │ │推理层  │  │ 决策层   │  │ 执行层   │  │ 记录层  │
└───┬───┘ └───┬────┘  └────┬─────┘  └────┬─────┘  └─────────┘
    │  观察结果 │  plan       │ LLMAction   │ ToolResult   ▲
    └──────────┴────────────►│             │              │
                            └─────────────►│              │
                                           └──────────────►│
                                                           │ 每步记录
                    ┌──────────────────────────────────────┘
                    │
              ┌─────▼──────┐
              │  Verifier  │  (L6·独立于主循环)
              │  评测层    │
              └────────────┘
```

### 2.3 数据流：每步完整路径

| **步** | **动作** | **数据** | **说明** |
| --- | --- | --- | --- |
| **①** | 感知 | Page → ObserveResult | Observer 从 Playwright Page 提取 URL、Title、可访问性树、可见文本（默认最多 3000 字，可由 `WEBAGENT_OBS_TEXT_LIMIT` 覆盖）、截图 |
| **②** | 推理 | task + ObserveResult → plan | WebPlanner 调用 LLM，输出自然语言行动计划，说明意图，不指定 selector |
| **③** | 决策 | plan + ObserveResult → LLMAction | ActionSelector 通过 Tool Calling 输出结构化动作 JSON，包含 action/selector/text/value/reason |
| **④** | 执行 | LLMAction → ToolResult | PlaywrightExecutor 调用对应 BrowserTools 函数，三级 selector 降级，返回 success/page_changed |
| **⑤** | 记录 | StepRecord → trace.jsonl + PNG | TraceLogger 写入当步完整记录，截图强制保存（失败步骤尤其重要） |
| **⑥** | 判断 | action == done? | 是 → AgentResult(success=True)；否 → 回到①；连续失败3次或超过15步 → AgentResult(success=False) |

## 3. 核心设计决策（Architecture Decision Records）

每个决策按「背景 → 选项 → 选择 → 取舍」结构记录，面试追问「为什么」时直接取用。

**ADR-01 自写 Agent Loop，不用 LangChain / LlamaIndex**

|  |  |
| --- | --- |
| **背景** | 需要一个 LLM 驱动的多步任务循环，市面有成熟框架可用 |
| **选项** | A. LangChain Agent B. LlamaIndex C. 自写循环 |
| **选择** | C — 自写 AgentController + 子组件 |
| **理由** | ① 面试时能完整讲清楚每一步，没有黑盒；② 每行代码意图清晰，调试链路透明；③ 代码量可控（~800行），依赖少 |
| **取舍** | 需要自己处理 retry、历史管理、工具分发；但这些正是面试中的技术深度话题 |

**ADR-02 观察层不传完整 HTML，只传结构化摘要**

|  |  |
| --- | --- |
| **背景** | LLM 需要感知页面状态才能决策，最直接的方式是传完整 HTML |
| **选项** | A. 完整 HTML B. 可访问性树 C. 结构化摘要（可见文本 + 交互元素列表） |
| **选择** | C — 可见文本（默认最多 3000 字）+ 交互元素（≤20条）+ 截图路径 |
| **理由** | 完整 HTML 可达 100k+ token，成本高延迟大；LLM 真正需要的只是「能看到什么」和「能点什么」。3000 字上限提升页面覆盖率，但 token 消耗取决于内容和语言，需在覆盖率与延迟/费用间取舍；可由 `WEBAGENT_OBS_TEXT_LIMIT` 覆盖 |
| **取舍** | 可能丢失 HTML 中隐藏的信息；通过加截图（多模态扩展）补偿视觉信息损失 |

**ADR-03 Planner 和 ActionSelector 拆成两次 LLM 调用**

|  |  |
| --- | --- |
| **背景** | 需要 LLM 既能推理任务意图，又能输出严格格式的工具调用 JSON |
| **选项** | A. 一次 LLM 调用同时输出计划和动作 B. 两次独立调用（Planner + Selector） |
| **选择** | B — 两次调用，职责分离 |
| **理由** | 合并后 Prompt 职责混乱，格式约束互相干扰；拆分后 Planner 可以「想清楚再说」，Selector 只负责格式化输出，各自优化互不影响 |
| **取舍** | 每步多一次 LLM 调用；换来推理质量提升和 Prompt 可维护性。**「增加约 50%」是设计期估算，至今未实测**——按每步 LLM 调用次数算应是翻倍，端到端延迟则被浏览器操作稀释，实际增幅取决于两者占比。要判断该不该合并回一次调用，需先分别统计两条链路的失败率与 token 消耗。 |

**ADR-04 Selector 三级降级策略**

|  |  |
| --- | --- |
| **背景** | CSS selector 在动态页面（React/Vue）容易失效，需要降级机制 |
| **选项** | A. 只用 CSS selector（脆弱） B. 只用文本匹配（不精确） C. 三级降级 |
| **选择** | C — CSS selector → get_by_text() → get_by_role()，trace 记录实际使用级别 |
| **理由** | CSS selector 最精确但最脆弱；文本匹配最稳定但可能匹配多个；三级降级兼顾精确性和鲁棒性 |
| **取舍** | 降级到文本/role 时可能误点；trace 记录了使用哪一级，失败时可定位问题根源 |

**ADR-05 安全拦截在工具层实现，不依赖 LLM 判断**

|  |  |
| --- | --- |
| **背景** | 需要防止 Agent 误操作敏感字段（密码、支付、身份证件） |
| **选项** | A. 在 System Prompt 里告知 LLM 不要操作敏感字段 B. 在工具层代码里拦截 |
| **选择** | B — browser_type 检测 selector 命中敏感正则时抛 SafetyError |
| **理由** | LLM 的 Prompt 遵从不是 100% 可靠，不能作为安全保障；代码层拦截是确定性的，不可绕过 |
| **取舍** | 正则可能误判（如字段名包含 'id' 的非敏感字段）；宁可误判也不放行，符合「安全默认拒绝」原则 |

**ADR-06 Verifier 使用四种模式，不统一用 LLM-as-Judge**

|  |  |
| --- | --- |
| **背景** | 需要自动判断 eval case 是否成功，不同任务的「成功」定义差异很大 |
| **选项** | A. 全部用 LLM-as-Judge B. 全部用精确匹配 C. 按任务类型选择验证模式 |
| **选择** | C — exact / contains / json_schema / llm_judge 四模式，按 case 指定 |
| **理由** | 版本号用精确匹配（确定性强）；语义等价用 LLM-judge（灵活）；结构化输出用 json_schema（机器可验证）；混用比全部 LLM 更准确且成本更低 |
| **取舍** | 需要为每个 eval case 手动指定 verify_mode；但这个过程本身就是在思考「什么叫成功」，有助于写出更高质量的 eval |

## 4. 关键执行路径

### 4.1 正常路径（Happy Path）

1. 用户调用 AgentController.run(task, url)
2. browser_open(url) 成功，无登录检测触发
3. BrowserStateObserver.observe() → ObserveResult（含截图）
4. WebPlanner.plan(task, obs) → plan（自然语言，说明下一步意图）
5. ActionSelector.select(plan, obs) → LLMAction（如 click + selector）
6. PlaywrightExecutor.execute(action) → ToolResult(success=True, page_changed=True)
7. TraceLogger.record(step_record) → trace.jsonl 追加一行 + step-N.png
8. action.action != 'done'，回到步骤 3，进入下一步
9. 某步 ActionSelector 返回 action='done'，output=抽取结果
10. AgentController 返回 AgentResult(success=True, output=..., steps=N)
11. Verifier.verify() 对比 expected_output，返回 VerifyResult(success=True)

### 4.2 失败路径（Failure Path）

| **失败场景** | **触发条件** | **处理机制** |
| --- | --- | --- |
| 单步执行失败 | PlaywrightExecutor 返回 success=False | fail_count +1；trace 记录 error_type；下一步 Planner 重新观察页面，LLM 感知到失败后通常会换策略 |
| 连续失败 3 次 | fail_count >= max_fail(3) | AgentController 终止循环；返回 AgentResult(success=False, fail_reason='consecutive_fail')；保留完整 trace 供复盘 |
| 超过最大步数 | step >= max_steps(15) | AgentController 强制终止；返回 fail_reason='max_steps_exceeded'；avg_steps 指标过高时说明 Planner 规划有问题 |
| LLM 调用失败 | API 超时 / JSON 解析失败 | LLMError → Retry 最多 3 次（指数退避 1s/2s/4s）；3 次后仍失败才计入 fail_count |
| 浏览器异常 | 页面崩溃 / 导航超时 | BrowserError → success=False；Observer 下一步感知新状态；trace 记录 error_msg |

### 4.3 安全拦截路径（Safety Path）

| **触发条件** | **拦截位置** | **处理** |
| --- | --- | --- |
| browser_type 目标含敏感正则 （password/card/id_number 等） | browser_type() 工具层 | 抛 SafetyError → AgentController 终止 → fail_reason='safety_blocked' → ask_human |
| browser_open 目标页面检测到登录表单 | browser_open() 工具层 | 调用 ask_human(reason, options) 暂停，等待用户确认后才继续 |

## 5. 架构约束（Architecture Constraints）

以下约束是当前架构建立的前提条件，约束改变时架构设计也需要重新评估：

### 5.1 技术约束

| **约束项** | **具体限制** | **影响** |
| --- | --- | --- |
| **运行环境** | 本地单机运行，不依赖云端 | 无需考虑分布式、负载均衡、多实例并发 |
| **浏览器实例** | 单一 BrowserContext，顺序执行 | 不支持并行任务；多任务需串行调度 |
| **LLM 接口** | Anthropic Messages API client（默认模型 `claude-sonnet-4-6`，可由运行配置覆盖） | 网络延迟不可控；需 retry 机制；不可本地推理 |
| **数据持久化** | 本地 JSON / JSONL 文件，无数据库 | 不支持跨会话查询；trace 文件需手动清理 |
| **Python 版本** | Python 3.11+，全异步（asyncio） | 同步代码混入会阻塞事件循环；需统一 async/await |

### 5.2 业务约束

| **约束项** | **具体限制** | **设计响应** |
| --- | --- | --- |
| **只操作公开网页** | 不访问需要登录的页面 | browser_open 检测登录表单，触发 ask_human |
| **不处理敏感数据** | 不输入密码、支付、身份证件信息 | browser_type 工具层正则拦截，抛 SafetyError |
| **不执行不可撤销操作** | 不下单、付款、删除、发布 | ask_human 在高风险动作前强制暂停 |
| **步数限制** | 单任务最多 15 步，步间延迟 ≥ 500ms | 防高频请求；超步数强制终止，记录 fail_reason |

### 5.3 架构边界 / Non-Goals（本版本不解决的问题）

| **不在本版本解决** | **说明** |
| --- | --- |
| 多任务并行执行 | 当前单 BrowserContext 顺序执行；并行需要多实例调度，属于下一阶段 |
| 跨会话记忆持久化 | 当前无 Memory 层，任务间不共享经验；Memory 扩展见 E3 |
| UI 界面 | CLI 输出即可满足简历项目需求；Web UI 不在 MVP 范围 |
| 云端部署 / 多用户 | 本地运行，无需认证、限流、多租户隔离 |
| 登录态保持 | 不处理 Cookie、Session 持久化；每次任务从公开页面开始 |
| 验证码处理 | 遇到验证码时触发 ask_human 暂停，不自动破解 |

## 6. 质量属性（Quality Attributes）

质量属性说明架构如何满足非功能性目标，每条属性对应具体的架构机制：

| **#** | **质量属性** | **架构目标** | **实现机制** |
| --- | --- | --- | --- |
| **QA1** | 可观测性 Observability | 任何失败都能定位到具体步骤和原因 | TraceLogger 强制记录每步 trace.jsonl + 截图；reason 字段暴露 LLM 决策；report.json 汇总失败原因 |
| **QA2** | 可测试性 Testability | 核心逻辑可独立测试，不依赖真实浏览器 | 模块边界清晰，TypedDict 契约明确；Observer / Planner / Selector 均可 mock；Eval case 与实现解耦 |
| **QA3** | 可扩展性 Extensibility | 新增能力不需要修改现有模块 | 各层通过接口隔离；新增 Vision 分支只需扩展 Observer；新增 Memory 只需在 Selector 前插入查询 |
| **QA4** | 可维护性 Maintainability | 单个模块可独立理解和修改 | 每个组件只有一个职责（SRP）；Prompt 集中在 prompts.py；配置集中在 AgentConfig，无魔法数字 |
| **QA5** | 安全性 Security | 高风险操作不可被 LLM 自主触发 | SafetyError 在工具层代码强制拦截，不依赖 Prompt；登录检测 + ask_human 暂停；敏感正则不可绕过 |
| **QA6** | 可复现性 Reproducibility | Eval 结果可重复运行验证 | 本地 HTML 测试页面内容固定；trace.jsonl 记录完整上下文；每次 eval 生成带时间戳的独立 run_id |

## 7. 架构原则（Architecture Principles）

架构原则定义各组件的职责边界，是「某个组件该不该做某件事」的判断标准：

| **原则** | **正确做法** | **禁止做法（违反原则）** |
| --- | --- | --- |
| **Observer 只感知，不推理** | 提取 URL、Title、可见文本、交互元素、截图，结构化输出 | Observer 内部调用 LLM 判断「下一步应该点哪里」 |
| **Planner 只规划，不执行** | 输出自然语言的行动意图，说明「要做什么」 | Planner 直接调用 Playwright API 执行点击 |
| **ActionSelector 只决策，不执行** | 将 plan 转换为结构化 LLMAction，输出动作 JSON | ActionSelector 直接操作浏览器或读取页面状态 |
| **Executor 只执行，不思考** | 接收 LLMAction，调用 BrowserTools，返回 ToolResult | Executor 内部判断「这个动作合不合理」或修改 action |
| **TraceLogger 只记录，不干预** | 被动接收 StepRecord，写文件，不影响执行流程 | TraceLogger 根据记录内容修改 action 或触发重试 |
| **AgentController 只编排，不实现** | 协调各组件调用顺序，管理生命周期和终止条件 | AgentController 内部直接调用 Playwright API 或写 trace 文件 |
| **安全拦截在工具层，不在 Prompt 层** | browser_type / browser_open 代码里强制校验，抛异常 | 只在 System Prompt 里告知 LLM「不要操作敏感字段」 |

> **⚠️ 原则违反的典型案例**
>
> 这些原则的核心是「单一职责 + 层间隔离」。
>
> 违反原则的常见表现：Observer 里悄悄调了一次 LLM；Executor 里加了「如果元素不存在就让 LLM 重新决策」的逻辑。
>
> 这类越界会让模块变得难以测试、难以替换，也会在面试中暴露架构思维不清晰。

## 8. 运行时生命周期（Runtime View）

展示 Agent 从启动到结束的完整生命周期，包含初始化、运行循环、终止三个阶段：

### 8.1 生命周期阶段

| **阶段** | **名称** | **发生的事情** | **产物** |
| --- | --- | --- | --- |
| **P1** | 初始化 Initialization | 加载 .env → 实例化 AgentConfig → 创建 AgentController（含所有子组件）→ 启动 Playwright Browser → 创建 BrowserContext + Page → TraceLogger 生成 run_id 和 trace 目录 | Browser 实例、trace 目录、run_id |
| **P2** | 任务执行循环 Execution Loop | AgentController.run(task, url) 进入主循环：感知→推理→决策→执行→记录，每步更新 step / fail_count；直到触发终止条件 | trace.jsonl（逐步追加）、step-N.png |
| **P3** | 正常终止 Normal Exit | ActionSelector 返回 action='done' → AgentController 返回 AgentResult(success=True) → TraceLogger 写 report.json → Verifier 执行验证 | report.json、VerifyResult |
| **P4** | 异常终止 Abnormal Exit | 连续失败 3 次 / 超过 max_steps / SafetyError → AgentController 返回 AgentResult(success=False) → TraceLogger 写 report.json（含 fail_reason）→ 保留所有截图供复盘 | report.json（fail）、最后截图 |
| **P5** | 资源清理 Cleanup | 关闭 BrowserContext → 关闭 Browser → 关闭 Playwright → 文件句柄释放 | 无（清理阶段） |

### 8.2 生命周期状态图

```text
  [启动]
    │
    ▼
  INITIALIZING ──失败──► [启动失败·退出]
    │成功
    ▼
  READY
    │ run(task, url)
    ▼
  RUNNING ◄──────────────────────────────┐
    │                                    │
    ├── 每步: observe→plan→select→execute─┘ (step < max_steps && fail < max_fail)
    │
    ├── action == 'done'
    │       ▼
    │     SUCCEEDED ──► report.json(success) ──► Verifier
    │
    ├── fail_count >= max_fail
    │       ▼
    │     FAILED ──► report.json(consecutive_fail)
    │
    ├── step >= max_steps
    │       ▼
    │     FAILED ──► report.json(max_steps_exceeded)
    │
    └── SafetyError
            ▼
          BLOCKED ──► ask_human ──► [用户确认] ──► RUNNING
                                 └► [用户拒绝] ──► FAILED
    │
    ▼  (任意终止态)
    │
CLEANUP ──► [结束]
```

## 9. 部署视图（Deployment View）

本项目完全在本地单机运行，无需云端部署，各组件的运行关系如下：

| **运行位置** | **组件** | **说明** |
| --- | --- | --- |
| **本地进程 （Python asyncio）** | AgentController 所有子组件 TraceLogger | 主程序，单进程单线程异步执行；所有业务逻辑在这里运行 |
| **本地进程 （Playwright）** | BrowserTools PlaywrightExecutor | Playwright 以子进程方式管理 Chromium；通过 CDP（Chrome DevTools Protocol）控制浏览器 |
| **本地浏览器 （Chromium）** | 浏览器内核 （无头模式） | Playwright 启动的无头 Chromium 实例；负责页面渲染、JS 执行、网络请求 |
| **远程 API （HTTPS）** | Anthropic Messages API client（默认模型 `claude-sonnet-4-6`，可由运行配置覆盖） | WebPlanner 和 ActionSelector 通过 HTTPS 调用；网络延迟是主要性能瓶颈；需 API Key |
| **本地文件系统** | traces/ 目录 .env 文件 | TraceLogger 写入 trace.jsonl / report.json / step-N.png；.env 存储 API Key（不提交 git） |
| **本地 HTTP 服务 （可选）** | python -m http.server （eval 用） | 为本地测试 HTML 页面提供 HTTP 服务；eval 阶段启动，生产环境不需要 |

```text
  ┌─────────────────────────────────────────────────────┐
  │              本地开发机                              │
  │                                                     │
  │  ┌─────────────────────┐   ┌────────────────────┐  │
  │  │   Python 进程        │   │  Chromium 浏览器    │  │
  │  │  AgentController    │CDP │  (无头模式)         │  │
  │  │  + 所有子组件        │◄──►│  页面渲染 + JS      │  │
  │  │  TraceLogger        │   │                    │  │
  │  └──────────┬──────────┘   └────────────────────┘  │
  │             │ HTTPS                                  │
  │  ┌──────────▼──────────┐   ┌────────────────────┐  │
  │  │  本地文件系统         │   │  HTTP 服务（eval）  │  │
  │  │  traces/ .env        │   │  localhost:8080    │  │
  │  └─────────────────────┘   └────────────────────┘  │
  └─────────────────────────────────────────────────────┘
                       │ HTTPS
               ┌───────▼────────┐
               │  Anthropic API  │
               │  (远程 · 付费)   │
               └────────────────┘
```

## 10. 架构演进路线（Architecture Evolution）

从 MVP 到生产级 Agent 的演进路径，每个阶段都是独立可交付的里程碑：

| **阶段** | **名称** | **新增能力** | **架构变化** | **面试价值** |
| --- | --- | --- | --- | --- |
| **V1** | MVP （已完成） | 4 类任务 · 15 条 Eval · DOM 感知 · Trace | 7 层（L0~L6） · 单 BrowserContext · 本地运行 | 基础工程能力展示 |
| **V2** | 多模态 Vision | 截图 + Vision LLM · DOM+Vision 消融实验 · 成功率对比报告 | Observer 增加 Vision 分支 · 新增 VisionObserver 策略类 | 研究思维 · 数据驱动 · 控制变量实验 |
| **V3** | 失败分析 Analysis | LLM 分析 trace 给出根因 · 自动修复建议 · 失败模式分类 | 新增 FailureAnalyzer 组件 · TraceLogger 输出结构化摘要 | Agent 工程闭环 · 可观测性意识 |
| **V4** | 记忆层 Memory | 成功 selector 策略持久化 · 跨任务经验复用 · 冷启动加速 | 新增 MemoryStore · ActionSelector 查询 Memory 后再调 LLM | Agent 学习能力 · 长期记忆设计 |
| **V5** | 多智能体 Multi-Agent | 任务自动分解 · SubAgent 并行执行 · 跨页面协作 | AgentController 升级为 Orchestrator · 新增 SubAgent 池 · 并行 BrowserContext | Multi-Agent 协作 · 系统设计深度 |

### 10.1 演进约束

- 每个版本都必须保持 Eval 体系可运行，新版本不得使 V1 的 eval case 失效
- 演进时优先扩展而非修改：新增组件 / 策略类，不改动已稳定的核心组件
- V2 → V3 → V4 可以独立进行，不依赖彼此；V5 依赖 V2 的多模态感知能力
- 面试中提到演进路线时，重点说 V1→V2（多模态）和 V1→V3（失败分析），这两个改动量最小但价值最高

## 11. 可扩展点（Extension Points）

以下扩展方向不需要改动现有模块，只需新增组件或替换策略，体现架构的开放性：

| **#** | **扩展方向** | **推荐指数** | **实现方式** | **面试价值** |
| --- | --- | --- | --- | --- |
| **E1** | 多模态观察 （DOM + Vision） | 5星 | BrowserStateObserver 增加截图 base64 传入 Vision LLM 分支；与纯 DOM 模式做消融实验 | 体现研究思维；有对比数据；面试可讲「控制变量实验」 |
| **E2** | 失败自动分析 | 5星 | 任务失败后，TraceLogger 输出 trace 摘要，新增 FailureAnalyzer 调用 LLM 给出根因和修复建议 | 体现 Agent 工程闭环；面试可讲「可观测性」 |
| **E3** | Memory 层 （跨任务记忆） | 4星 | 新增 MemoryStore 模块，存储成功任务的 selector 策略；ActionSelector 优先查询 Memory 再调 LLM | 体现 Agent 长期学习能力 |
| **E4** | Multi-Agent （Planner + Executor 拆分） | 4星 | AgentController 拆为 Orchestrator + SubAgent；Orchestrator 分解任务，SubAgent 并行执行子任务 | 提升架构复杂度；面试可讲 Multi-Agent 协作 |
| **E5** | WebArena Benchmark | 3星 | 在现有 Verifier 基础上增加 WebArena task loader；eval case 格式已兼容，只需适配 URL 和 expected_output 字段 | 有学术对比基准，数据更有说服力 |

> **💡 优先做哪个扩展？**
>
> E1（多模态）和 E2（失败分析）优先推荐，因为：
>
> ① 改动量小：E1 只需在 BrowserStateObserver 加一个分支；E2 只需在 TraceLogger 后加一个 analyzer。
>
> ② 面试话题密度高：两者都能延伸出研究思维、工程闭环、数据驱动等多个深度话题。
>
> ③ 可以先做 MVP 再做扩展：E1 的消融实验可以在核心流程跑通后单独跑，不阻塞主线开发。

## 12. 面试叙述脚本

以下脚本是面试时可以直接使用的口述框架，不需要背诵，理解逻辑后用自己的语言表达即可。

### 12.1 架构介绍（3~5 分钟版）

> **📝 口述框架（理解逻辑，用自己的话讲）**
>
> 「这个项目是一个 LLM 驱动的 Web Agent，可以在公开网页上完成信息查找、导航、填写表单和结构化抽取四类任务。」
>
> 「整体架构我用分层来组织，从上到下是：编排层、感知层、推理层、决策层、执行层、记录层。」
>
> 「编排层只有一个 AgentController，是唯一的入口，负责协调所有子组件和管理生命周期，不包含业务逻辑。」
>
> 「感知层的 BrowserStateObserver 负责从浏览器提取结构化的页面状态，包括 URL、Title、可访问性树、可见文本摘要和截图路径。这里有个设计决策——我没有直接传完整 HTML 给 LLM，因为 HTML 可能有几十万 token，而 LLM 真正需要的只是能看到什么和能点什么。摘要默认最多 3000 字符，实际 token 量随内容和语言变化，可按页面覆盖率与延迟、费用取舍用 `WEBAGENT_OBS_TEXT_LIMIT` 调整。」
>
> 「推理层和决策层我拆成了两次 LLM 调用。Planner 先输出自然语言的行动计划，说清楚意图；ActionSelector 再基于这个计划做 Tool Calling，输出严格格式的动作 JSON。拆分的原因是两者的 Prompt 约束不一样，合在一起会互相干扰。」
>
> 「执行层的 PlaywrightExecutor 有一个三级 selector 降级策略——先用 CSS selector，失败了降级到文本匹配，再失败降级到 role 匹配。每次降级都会记录在 trace 里，方便复盘。」
>
> 「记录层是我比较用心的地方，每步强制截图，记录 action、reason 和执行结果到 trace.jsonl。reason 字段相当于 LLM 的决策解释，实现了轻量的 Chain-of-Thought，失败的时候可以逐步回放找到根因。」

### 12.2 高频追问及回答要点

| **面试官问** | **回答要点（基于架构决策）** |
| --- | --- |
| **为什么不用 LangChain？** | ADR-01：自写 Loop 让架构透明，面试能讲清楚每步；没有黑盒；代码量可控。LangChain 适合快速原型，不适合需要展示工程深度的场景 |
| **观察层为什么不传 HTML？** | ADR-02：完整 HTML 可达 100k+ token，成本高延迟大；LLM 只需要「可见文本 + 可交互元素」；结构化摘要默认最多 3000 字符，实际 token 量随内容变化，可用 `WEBAGENT_OBS_TEXT_LIMIT` 调整 |
| **Planner 和 Selector 为什么拆开？** | ADR-03：推理需要宽松格式，Tool Calling 需要严格 JSON；合并会导致 Prompt 职责混乱；拆分后各自可以独立优化 |
| **Selector 失效了怎么处理？** | ADR-04：三级降级（CSS → 文本 → role），trace 记录使用了哪一级。降级本身是面试话题，体现对 Playwright 的了解 |
| **怎么保证不操作敏感数据？** | ADR-05：不依赖 LLM 判断，在工具层代码里用正则拦截，抛 SafetyError，不可绕过。LLM Prompt 遵从不是 100% 可靠 |
| **怎么判断任务成功？** | ADR-06：四种 verify_mode，按任务类型指定。版本号用精确匹配，语义等价用 LLM-judge，结构化输出用 json_schema |
| **Trace 有什么用？** | 每步记录 action + reason + screenshot；reason 字段实现轻量 CoT；失败时可逐步回放；eval 指标基于 trace 计算 |
| **如果要扩展多模态怎么做？** | E1：BrowserStateObserver 增加截图 base64 传 Vision LLM 的分支，与纯 DOM 模式做消融实验，两组各跑 10 个 case 对比成功率 |

Architecture Design v2.0 · Web Agent 浏览器任务自动化与评测 · 基于 PRD v1.0 + Tech Spec v2.0
