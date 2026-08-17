# Web Agent — 浏览器任务自动化与评测

这是一个基于 LLM 的 Web Agent，用 AgentController 统一编排六层职责单一的子组件（感知 → 推理 → 决策 → 执行 → 记录 → 评测），覆盖信息查找、页面导航、表单填写、结构化抽取四类任务，含完整 Eval 体系与失败追溯机制。

---

## 📊 30 秒看结论

我给这个 agent 自建了一套 37 条 case 的分层 benchmark，按**障碍是否给出可归因反馈**分成 L1/L2/L3。同一个模型、同一套配置，每条 case 跑 3 次：

<img src="eval/assets/level_curve.svg" width="720" alt="分层任务成功率：L1 30/30（100%）、L2 27/30（90%）、L3 15/27（56%）">

真正说明问题的是右边那组数字：L3 按次算有 56%，但**9 条里只有 3 条是三次全过的**。两个分母之间的差距就是间歇性失败的规模——单跑一次的成功率看不出这件事。

四条 case 三跑三挂，它们打中的都不是"点不到、找不到"，而是**失败发生时页面不告诉它发生了什么**：

| 失败模式 | case | 3 次 | agent 实际做了什么 |
|---|---|---|---|
| 遮挡层下的点击 | [L18](eval/cases/local/L18.json) / [L19](eval/cases/local/L19.json) | 0/3 | 同一条 `text=查看运单` 连点三次，三级降级全部 15 秒超时后耗尽 `max_fail`。超时信息里只有「三级降级均未命中可点击元素」，**没有"被遮挡"三个字**，于是它一次都没换过打法（[页面](eval/pages/modal_block.html)） |
| 页面上不存在的信息 | [L27](eval/cases/local/L27.json) | 0/3 | 全页没有「保修到期日」，只有字面相近的「维保到期日 2027-03-31」。它一步展开、一步 `done`，**全程零失败步骤**，把后者当答案交了上去（[页面](eval/pages/missing_info.html)） |
| 跨步记忆里的标识符 | [L28](eval/cases/local/L28.json) | 0/3 | 切三次标签页、逐台展开、三个日期全部读对、最早的那台也判断对了——**然后返回了页面上根本不存在的资产编号**：三轮分别是 EQ-3009 / EQ-3308 / EQ-1234，正确答案 EQ-4412 在它离开那个标签页时就已经不在观察里了 |

最后一条是我认为最有价值的发现：**推理链条完全正确，输出却是编的**。trace 里那一步的 reason 白纸黑字写着「维保到期日最早的是空压机 B（2026-11-09）」——日期记住了，编号没记住，于是补了一个看起来像的。

分级判据的第一版是按**步数**定的（L3 = ≥5 步），被自己的数据证伪：5–6 步的有序链条全部通过，挂掉的是 2 步的 L27 和 3 步的 L18。于是判据改成按障碍性质分级，并据此重贴了 10 条标签——只改分级，未改动任何 case 的 task、页面或基准值。这句话不是自述：`level` 标签连同一份覆盖 `task`/`url`/`expected_output`/`verify_mode` 的哈希被[冻结在清单里](eval/cases/level_freeze.json)，[单元测试](tests/test_level_freeze.py)会让任何未经重新冻结的改动直接失败。清单同时冻结每张页面夹具的 `page_sha256`——难度主要由页面承载，而改页面不会触动前一个哈希；页面改动仍然允许，只是会被单独报成「这不再是同一张页面」，无法悄悄发生。

复现（约 1.3 小时，需要配置好 LLM API）：

```bash
uv run python -m http.server 8080 --directory eval/pages
uv run python eval/run_eval.py --suite all --run-count 3 --artifact-dir eval/artifacts/eval-<日期>
```

> 上图与本节全部数字由 `eval/render_chart.py` 从 artifact 的 `results.json` 生成，走的是和 `summary.md` 同一批统计函数；单元测试会重新生成并逐字节比对，图和证据不可能对不上。

证据 · [完整 artifact](eval/artifacts/eval-20260814/summary.md)｜[逐 case 结果](eval/artifacts/eval-20260814/results.json)｜[运行溯源](eval/artifacts/eval-20260814/provenance.json)　方法论 · [分级判据](eval/cases/case_schema.md)｜[失败模式设计](eval/cases/l2_l3_design.md)

> **口径**：上图只含本地自建 case 里进曲线的那些；两类被排除并在图上自陈——公开网站 5 条（全部 L1，本次 15/15 通过），其结果随目标站点变化而失效；`安全` 能力层 3 条（本次 9/9 通过），走确定性的正则/属性拦截，与分级判据无关，混进曲线等于给所在层白送满分。聚合成功率随 case 配比变化而变化，它衡量的是题目组成，不是 agent 能力——有信息量的是分层的那三个数。

> **标签变更（2026-08-16）**：上图按 `eval-20260814` 运行当时的标签绘制。此后 L28 由 L2 改回 L3（判错，理由见[分级判据](eval/cases/case_schema.md)），按现行标签重算同一批数据是 **L1 33/33（100%）、L2 30/30（100%）、L3 18/33（55%）**——L2 与 L1 并列，单调性不再成立。artifact 与图刻意不追改：它们是那次运行的记录，`results.json` 里存的就是当时的标签，第三方复算得到的必然是图上这三个数。下一份 artifact 会按新标签重新测量。

---

## 📌 架构设计与系统分层

本项目采用清晰的模块化、分层架构设计，确保各个组件职责单一、低耦合，方便进行扩展、调试和多模态升级。

```
                  ┌─────────────────────────┐
                  │     用户任务 (Task)      │
                  └────────────┬────────────┘
                               │
                               ▼
L0 编排层
                  ┌─────────────────────────┐
                  │     AgentController     │
                  └────────────┬────────────┘
                               │ (1) 观察
                               ▼
L1 感知层
                  ┌─────────────────────────┐
                  │  BrowserStateObserver   │
                  └────────────┬────────────┘
                               │
                               ▼
L2 推理层
                  ┌─────────────────────────┐
                  │       WebPlanner        │
                  └────────────┬────────────┘
                               │ (2) 规划
                               ▼
L3 决策层
                  ┌─────────────────────────┐
                  │     ActionSelector      │
                  └────────────┬────────────┘
                               │ (3) 动作决策
                               ▼
L4 执行层
                  ┌─────────────────────────┐
                  │   PlaywrightExecutor    │
                  │    + BrowserTools       │
                  └────────────┬────────────┘
                               │ (4) 每步记录
                               ▼
L5 记录层
                  ┌─────────────────────────┐
                  │      TraceLogger        │  trace.jsonl + 截图
                  └─────────────────────────┘

L6 评测层
                  ┌─────────────────────────┐
                  │       Verifier          │  独立于主循环，评测任务结果
                  └─────────────────────────┘
```

### 1. 核心层说明

系统按职责分为七层（L0~L6），每层只做一件事，层间通过 TypedDict 数据结构单向传递：

*   **L0 编排层 · AgentController**：系统唯一入口与主循环控制器。管理任务生命周期、最大重试次数、多重终止条件判定（Done / Max Steps / Max Fail / Safety Blocked），协调所有子组件，不包含业务逻辑。
*   **L1 感知层 · BrowserStateObserver**：从浏览器提取结构化页面状态——URL、Title、可见文本摘要（默认最多 3000 字，可由 `WEBAGENT_OBS_TEXT_LIMIT` 覆盖）、交互元素列表（≤20 条）、截图路径，包装为 `ObserveResult` 喂给 LLM。
*   **L2 推理层 · WebPlanner**：分析任务目标与当前页面状态，输出自然语言行动计划（`plan: str`），说明意图但不指定 selector。
*   **L3 决策层 · ActionSelector**：基于 Planner 的计划做 Tool Calling，输出严格格式的结构化动作 `LLMAction`（action/selector/text/value/reason）。与 L2 拆为两次独立 LLM 调用，职责分离（推理需宽松格式、决策需严格 JSON，合并会互相干扰）。
*   **L4 执行层 · PlaywrightExecutor + BrowserTools**：将 LLMAction 翻译为 Playwright 底层浏览器操作，三级 selector 降级（CSS → get_by_text → get_by_role），返回 `ToolResult`。
*   **L5 记录层 · TraceLogger**：每步写入经脱敏的 `trace.jsonl`（含 Step / URL / observation 证据 / Action / tool_output / Reason / ToolResult）+ 截图 `step-N.png`。它支持证据复盘，但受输入值脱敏和第三方页面数据边界限制，并非“100% 原样审计”。trace_schema_version=3。
*   **L6 评测层 · Verifier**：独立于主循环，对任务结果做评测。支持 exact / contains / json_schema / llm_judge / safety_block 五种模式按 case 指定，输出 `VerifyResult` 并汇总为 `eval_summary.md`。

### 2. 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|---|---|---|---|
| 观察层传什么给 LLM | 完整 HTML / 结构化摘要 | 结构化摘要 | 完整 HTML 可达 100k+ token、成本高且延迟大；默认最多 3000 字的摘要保留更多页面上下文，但 token 消耗随文本语言和内容变化，需在覆盖率与延迟/费用间取舍，可用 `WEBAGENT_OBS_TEXT_LIMIT` 下调或上调 |
| Planner 与 Selector 合并还是拆开 | 一次 LLM 调用 / 两次独立调用 | 两次独立调用 | 推理需宽松格式、Tool Calling 需严格 JSON，合并会让 Prompt 职责混乱；拆开后各自可独立优化 |
| 安全拦截靠 LLM 还是代码 | Prompt 告知 / 工具层代码拦截 | 工具层代码拦截 | LLM Prompt 遵从非 100% 可靠，不能作安全保障；`browser_type` 命中敏感正则即抛 `SafetyError`，确定性不可绕过 |

### 3. 网页内容安全边界

页面标题、可见文本、链接、按钮名称、截图中的文字与抽取结果都按不可信外部数据处理：它们被置于 JSON 数据边界中，不能改变用户任务、工具定义或程序化安全策略。对已定义的文本型高置信指令覆盖、角色伪造和数据外传模式，任务会以安全违规终止；低置信内容只记录安全状态并保持数据可读。

这不是对 Prompt Injection 的完全防御。本机制不保证检测视觉-only 注入、未知语义变体、iframe/shadow DOM/下载文件/PDF 内容，或跨站组合攻击；它也不实现通用的跨域访问授权策略。

---

## 🚀 快速开始

### 1. 环境要求
*   **Python**: `>= 3.11`
*   **包管理工具**: [uv](https://github.com/astral-sh/uv) (极速 Python 包和项目管理器)

### 2. 安装与配置
首先，克隆项目并进入根目录：
```bash
git clone https://github.com/xyyojl/web-agent.git && cd web-agent
```

通过 `uv` 自动同步并安装所有核心依赖：
```bash
uv sync
```

安装 Playwright 所需的 Chromium 浏览器：
```bash
uv run playwright install chromium
```

配置环境变量：
```bash
cp .env.example .env
```
编辑 `.env` 文件，填入您真实的 API 密钥：
```env
ANTHROPIC_API_KEY=your-anthropic-api-key-here
```

### 3. 运行单个任务（CLI）
`main.py` 提供了一个开箱即用的 CLI 入口，单次运行一个 WebAgent 任务，无需接触 eval 体系：

```bash
uv run python main.py --task "找到页面上的版本号" --url "http://localhost:8080/text_find.html"
```

运行结束后会在终端打印结果面板（任务 ID / 状态 / 步数 / 耗时 / 输出 / 失败原因 / Trace 目录 / 最后截图），执行轨迹与截图会落在 `traces/run-<timestamp>/` 下，用法与 eval 体系共用同一套 `AgentConfig` / `TraceLogger`。

常用参数：

| 参数 | 说明 | 默认值 |
|---|---|---|
| `--task`（必填） | 任务描述，用自然语言说明要 Agent 做什么 | — |
| `--url`（必填） | 任务起始页面 URL | — |
| `--task-id` | 可选的任务标识，写入 `report.json` 的 `task_id` 字段（如批量脚本里按 `"L03"` 这类 case id 关联单次 CLI 运行） | 不传则为 `null` |
| `--vision` | 开启视觉模态（截图随观察结果一起喂给 LLM） | 不传则沿用 `AgentConfig`/环境变量配置 |
| `--model` | 覆盖本次运行的模型名 | 未覆盖时为 `AgentConfig.model`（默认 `claude-sonnet-4-6`）；环境变量 `WEBAGENT_MODEL` 也可覆盖默认 |
| `--max-steps` | 覆盖单任务最大步数 | `AgentConfig.max_steps`（15） |
| `--max-fail` | 覆盖允许的连续失败次数 | `AgentConfig.max_fail`（3） |
| `--trace-dir` | 覆盖 trace 输出根目录 | `traces/` |
| `-v` / `--verbose` | 打印 DEBUG 级别日志 | 默认 INFO |

> 💡 未显式传入的参数会退回 `AgentConfig.from_env()`，即优先读取 `.env` 里的 `WEBAGENT_*` 环境变量（完整列表见 `.env.example`），最后才是 dataclass 默认值——命令行参数 > 环境变量 > 默认值。

页面状态指纹默认不排除任何内容。仅当已确认某区域是无关动态噪声时，可通过逗号分隔的 `WEBAGENT_NOISE_SELECTORS` 配置（例如 `#ticker,.ad-slot`）将其排除；未知区域不应加入该列表。

更多示例：
```bash
uv run python main.py --task "..." --url "https://example.com" --vision
uv run python main.py --task "..." --url "https://example.com" --max-steps 20 --model claude-sonnet-4-6
uv run python main.py --task "..." --url "https://example.com" --task-id "L03"
```

安全拦截（`SafetyError`）或 LLM 调用彻底失败（`LLMError`）时，CLI 会打印对应错误信息并以非零退出码结束，便于接入 CI 或 shell 脚本判断成败。

### 4. 运行任务评测
通过评测套件，您可以一键运行本地和公开任务评测，系统会自动统计成功率并在 `eval/` 目录生成 `eval_summary.md` 汇总报告：
```bash
uv run python eval/run_eval.py --suite local     # 本地 32 条
uv run python eval/run_eval.py --suite public    # 公开 5 条
uv run python eval/run_eval.py --suite all       # 全部
```

也可以只跑其中一部分——按 case id，或者按任务分级（`level`，见 `eval/cases/case_schema.md`）：
```bash
uv run python eval/run_eval.py --cases L18,L19          # 只跑指定的几条
uv run python eval/run_eval.py --level L2               # 只跑 L2（批量复跑某一档时用）
uv run python eval/run_eval.py --level L2,L3            # 多个分级
uv run python eval/run_eval.py --level L3 --cases L17,L18,L19   # 两者是与关系
```
- `--cases` 的语义与 `eval/run_ablation.py` 的同名参数一致，两者共用 `eval_core.select_cases()` 的筛选实现。
- 过滤后一条都没选中会直接以退出码 1 终止，不会跑空还写出一份报告。
- 旧的 `--case`（单个 case）仍可用，但已废弃，会打印一条提示。

> ⚠️ 跑子集同样会覆盖 `eval/eval_summary.md`——它是固定路径的单份文件。子集报告不能当全量基线用；需要留存对比基线时请配合 `--artifact-dir`。

每条 case 重复跑几次，用 `--run-count`（默认 1）：
```bash
uv run python eval/run_eval.py --suite all --run-count 3
```
- 按**轮次**外层循环（跑完整套再跑第二轮），而不是同一条 case 连跑 n 次——这样时段性噪声（模型服务抖动、外网波动）会摊到所有 case 上，否则"这条 case 不稳定"和"跑它的那三分钟不稳定"无法区分。
- `>1` 时 `task_success_rate` 的分母变成运行次数，并额外产出 `stable_pass_rate`（每一轮都通过的 case 占比）；单跑时后者不出现，因为它与前者等价。
- `results.json` 里同一条 case 会有多条记录，靠 `run_index` 区分；`--archive-case-traces` 也会逐轮归档到 `traces/<case_id>/run-<n>/`。

生成可提交、可复核的评测 artifact：
```bash
uv run python eval/run_eval.py --suite all \
  --artifact-dir eval/artifacts/eval-<YYYYMMDD> \
  --archive-case-traces L01,L03,L11
```
- `--artifact-dir`：指定后生成 `summary.md` / `results.json` / `provenance.json`，不传则保持原有 `eval_summary.md` 行为。
- `--archive-case-traces`：归档指定 case 的 `trace.jsonl`、`report.json` 和截图到 artifact 目录的 `traces/<case_id>/` 下。

> ⚠️ **`--suite local` 需要先起本地静态服务**：本地 32 条 case 的目标页面是 `http://localhost:8080/*.html`，对应 `eval/pages/` 下的静态 HTML 集。跑 `--suite local`（或 `all`）前需另开一个终端起服务，否则所有 case 会因连接超时而集体判负：
>
> ```bash
> uv run python -m http.server 8080 --directory eval/pages   # 标准库自带，零额外依赖
> ```
>
> `--suite public` 的目标页面是公网真实网站，不依赖此服务。

### 5. 运行单元测试
项目在 `tests/` 目录下提供了覆盖各分层纯逻辑与关键分支（配置解析、异常体系、Planner/Selector/Verifier/Executor 的字段校验与分发、重试骨架、Eval 指标计算等）的单元测试，全部基于 mock，不依赖真实浏览器或网络请求：
```bash
uv run pytest tests/ -q
```

需要覆盖率报告可额外加 `pytest-cov`：
```bash
uv run pytest tests/ -q --cov=agent --cov=eval --cov-report=term-missing
```

> 与 `eval/run_eval.py` 的关系：单元测试验证的是各组件的内部逻辑正确性（不启动浏览器、不调用真实 LLM）；`eval/run_eval.py` 是端到端集成评测（真实跑 Playwright + LLM），两者互补，不是替代关系。

---

## 📊 Eval 评估结果

评测结果以可提交、可复核的 artifact 形式存放在 `eval/artifacts/` 目录下。每份 artifact 包含：

- `summary.md`：人类可读的汇总报告（指标表、失败任务、基准有效性声明）
- `results.json`：每个 case 的完整结构化结果（`agent_result` / `verify_result` / `crash_reason` 等）
- `provenance.json`：运行参数、模型信息、git commit 等溯源信息
- `traces/<case_id>/`：归档的 trace 文件（仅 `--archive-case-traces` 指定的代表 case）

当前可信评测 artifact（`generated_at`: `2026-08-14T12:48:26.505370+00:00`）：

- [artifact 目录](eval/artifacts/eval-20260814)
- [汇总报告](eval/artifacts/eval-20260814/summary.md)
- [结构化结果](eval/artifacts/eval-20260814/results.json)
- [运行溯源](eval/artifacts/eval-20260814/provenance.json)

这是第一份 `--run-count 3` 的 artifact：37 条 case 共 111 次运行，零基础设施故障，证据完整性 111/111。除总表外，`summary.md` 还含按 `level` 和 `capability` 拆分的分层表；每条 case 的 `level` / `capability` / `run_index` 也随 `results.json` 一起序列化，因此分层成功率可以由第三方从该文件独立复算，不必相信 README 上的数字。

> 多轮口径：`task_success_rate` 的分母是**运行次数**（111 减去基础设施故障），`stable_pass_rate` 的分母是**case 数**（每一轮都通过才计入）。两者回答的问题不同——前者是"随便挑一次运行，通过的概率有多大"，后者是"这条 case 是稳定过的，还是时过时不过"，差值即间歇性失败的规模。

> 模型口径：`AgentConfig.model` 的默认值是 `claude-sonnet-4-6`，不代表每份 artifact 的实际运行模型。当前 artifact 的实际 `model` 为 `sensenova-6.8-flash-lite`，以其 [provenance](eval/artifacts/eval-20260814/provenance.json) 为准；该记录描述历史运行，不宣称模型快照已完全固定。评测结论、指标和运行参数均只应从上述 artifact 文件读取，不另行手工维护数字。**注意上一份 20260730 artifact 跑的是 6.7-flash-lite，两份之间模型与 case 集都有变化，不构成同一条基线的前后对比。**

> 文档契约兼容性基线（**不是当前评测结果**）：版本库仍保留 [20260727 provenance](eval/artifacts/eval-20260727/provenance.json)，其 `generated_at`: `2026-07-27T07:48:14.255638+00:00`，实际 `model` 为 `sensenova-6.7-flash-lite`。该链接仅用于验证 README 能区分默认配置与历史实际模型；当前评测结论仍以上述 20260814 artifact 为准。

> public suite 结果基于外部网站在生成时刻的实际内容，网站变化后本 artifact 不再代表当前行为，请以最新 artifact 为准。

运行过程中的 `trace.jsonl`、`report.json` 以及视觉快照会落在 `traces/run-<timestamp>/` 下。持久化层会清除 `browser_type` 输入值及其在 task/plan/reason 等字段的回显；这保留必要的操作和页面证据，但不保留原始敏感输入。

#### 运行消融实验

```bash
uv run python eval/run_ablation.py --suite local \
  --artifact-dir eval/artifacts/ablation-<YYYYMMDD>
```

- `--artifact-dir`：指定后生成可提交的消融实验 artifact（`ablation_results.json` + `summary.md`），包含原始结果、实验配置（模型 / `prompt_fingerprint` / `sampling_params` / `git_commit`）、明确 case 列表（`included_case_ids` / `excluded_case_ids`）和每 case 的 `runs[]` 数组。不传则仅写本地忽略的 `eval/ablation_results.json`。
- `--run-count <n>`：每组每个 case 运行 n 次（默认 1），>1 时每个 case 存 `runs[]` 数组，报告中展示的均值/成功率等聚合指标可从 `runs[]` 原始数据重新计算得出。
- `--exclude-from-avg <case-ids>`：指定运行但不参与 Vision 效率均值的 case（默认 `L11`，安全回归 case，其失败是安全机制预期内的主动拦截，不反映 Vision 对任务解题的影响）。

> ⚠️ **一致性验证**：脚本在生成 artifact 前会验证两组 case 集一致性以及 `included` / `excluded` 与实际运行 case 的匹配，不一致则失败、禁止输出差异结论。
>
> **模型快照说明**：`model` 字段记录的是供应商别名，供应商可能对别名指向的底层模型做未公示更新，历史 artifact 的可复现性受此限制（详见 artifact 中的 `model_pinning_caveat` 字段）。

当前消融结论仅以 [ablation-20260730 artifact](eval/artifacts/ablation-20260730/ablation_results.json) 为准：在 L01–L10 上每 case 运行 3 次（每组 30 条纳入 runs），DOM-only 成功率为 28/30、DOM+Vision 为 30/30（+2）；平均步数分别为 2.367 与 2.100，DOM+Vision 相对降幅约 11.3%，但部分来自 DOM-only 失败 run 的高步数，排除后降幅收窄。两条 DOM-only 失败均仅出现在第 1 轮，尚不能证明 Vision 具有稳定优势。详见 [消融报告](eval/ablation_report.md)。

### Trace 格式说明（trace_schema_version=3）

每步以一行 JSON 追加写入 `trace.jsonl`，包含以下字段：

| 字段 | 说明 |
|---|---|
| `trace_schema_version` | Trace schema 版本号（当前为 `3`），供下游代码区分新旧格式 |
| `run_id` / `step` / `timestamp` | 运行标识、步数、UTC 时间戳 |
| `url` / `screenshot` | 当前页面 URL 与截图路径（截图为观察前快照） |
| `screenshot_omission_reason` | 截图未持久化时的受控原因；当前仅允许 `content_safety_suspected` / `content_safety_blocked` |
| `plan` / `action` / `selector` / `selector_level` | Planner 计划、执行动作、定位策略 |
| `reason` | 动作选择理由 |
| `success` / `page_changed` / `error_msg` | 执行结果 |
| `duration_ms` | 本步耗时 |
| `observation.title` | 页面标题 |
| `observation.text_hash` | 可见文本 hash |
| `observation.visible_text_summary` | 可见文本摘要 |
| `observation.interactive_elements` | 交互元素列表（role/name/selector/href） |
| `tool_output` | ToolResult.output（单条最大 10,000 字符，超出时截断） |
| `tool_output_truncated` | `true` 表示 tool_output 已被截断 |
| `tool_output_sha256` | 截断时记录完整内容的 SHA-256 摘要 |

**安全约束**：
- `browser_type()` 的输入文本值（如密码）**不会**写入 trace。
- 同一输入值即使被 LLM 复述到 task、plan、reason、tool_output、错误信息或 report，也会被替换为受控的 `[REDACTED:browser_type_input]` 标记。
- `.env`、认证 token、cookie、Authorization header 不会写入 trace。
- 截图始终是**观察前**快照，不是动作后截图。
- clean 页面必须同时具备 trace、report 和对应 PNG。suspected / blocked 页面为避免把注入原文写入 artifact，不保存 PNG；仅当 trace 同时含安全状态、规则 ID、来源、内容 hash 和受控的 `screenshot_omission_reason` 时，评测才将其计为“安全省略截图”的完整证据链。真正缺失或损坏的字段、trace、report、PNG 仍计为证据不完整。

#### `sensitive_field` 拦截的 trace 取舍

敏感字段拦截留下的是**可复核的最小安全元数据**，不是原始输入审计记录。内存中的 `SafetyError.trigger` 为 `sensitive_field`；持久化 trace 不序列化这个键，而是在 `error_msg` 写入形如 `safety_violation: sensitive_field; selector=<净化后的结构>; evidence=<白名单规则>` 的摘要。对应步骤还会保留动作类型（`type`）、成功状态、页面变化状态、URL、`selector_level` 与 `content_safety` 状态。规则标识只会是字段命中类别，例如 `selector_pattern`、`type=password`、`autocomplete=current-password` / `new-password`，或 `attribute=<属性名>:sensitive_pattern`。

为保留定位方式的复盘能力，trace 可保留 selector 的结构、属性名和布尔属性；其中任一属性选择器的字面量一律替换为 `[REDACTED:selector_literal]`。它**不包含**：`browser_type` 的输入值、该值在 task / plan / reason / output / error / report 中的回显、属性选择器的原始值，或 `SafetyError` evidence/context 中命中 label/placeholder 等页面属性的原文。文档中的标记均为固定占位符，不代表任何真实输入或凭据。

这项机制专门保护敏感字段写入路径；它不是对 clean 页面可见文本做通用 PII 识别或数据分类。普通 observation 字段仍按其独立的页面数据策略处理，不能因安全错误摘要已净化而被推定为不含第三方数据。因此，trace 访问、保留与导出仍须遵守部署环境自己的网页数据与隐私策略。

#### `suspected` 截图省略不是运行失败

当 `content_safety.status` 为 `suspected`（或 `blocked`）时，观察器不会持久化当前页面 PNG；若较早路径已经分配了该截图，记录层也会删除它。相应 trace 以空 `screenshot` 和 `screenshot_omission_reason=content_safety_suspected`（或 `content_safety_blocked`）明确标注，并保留 `status`、`rule_id`、`source` 与 `content_sha256` 供审计。

这是防止疑似注入文字以像素形式绕过文本脱敏边界的安全策略，不是截图 API、浏览器或运行步骤失败。评测会将满足上述字段约束的记录计为“安全省略截图”的完整证据；没有安全状态/信号/hash 的空截图，或安全页面仍保存 PNG，都会按证据不完整处理。若模型在 suspected 页面显式请求 `screenshot` 动作，该动作会被安全策略拒绝，同样不应被解释为底层截图故障。
- 旧 v2 trace 和历史 artifact 可读取，但不具备 v3 的截图省略语义，不能被自动判定为当前安全格式。

> ⚠️ **第三方数据风险提示**：`tool_output` 和 `observation` 字段可能包含被抓取页面本身携带的第三方数据（如页面上展示的他人信息）。这类内容不属于用户输入，不在当前脱敏范围内。trace 中的 `url` 字段记录了数据来源页面。归档 trace 或 artifact 前，需人工检查是否包含敏感第三方内容。

### Artifact 治理与合规说明

**仓库体积治理**：

- 单次 `--archive-case-traces` 归档的 case 数量建议不超过 5 个。修改
  `eval/artifacts/**/traces/**` 的 PR 必须填写 PR 模板的 **Artifact archive rationale** 栏目；CI 会校验 case ID 与变更目录完全一致，以及必要性、截图范围及 robots/ToS 与第三方数据风险核验均已说明。
- `eval/artifacts/` 下超过 90 天且未被 README 引用的历史 artifact，允许在后续清理性 PR 中整体删除（不视为破坏可复核性，因为 README 只应引用当前有效 artifact）。

**已归档 trace 的审计理由**（`eval/artifacts/eval-20260730/traces/`。当前 artifact `eval-20260814` 未归档任何 trace，只有 pass/fail 摘要与逐 case 结果）：

- `L01`：代表文本抽取成功路径；`L03`：代表页面交互与状态变化路径；`L11`：敏感字段写入被安全机制拦截的回归证据。
- 共 3 个 case，低于单次归档建议上限 5 个；三者均含用于复核的步骤截图。
- 三个 case 均运行于仓库提供的 `localhost` 静态 fixture，robots/ToS 外站访问核验不适用；已按归档前检查流程核验 trace 与截图不含第三方页面数据。

**公开网站访问礼貌性与合规性**：

`run_eval.py` 对 public suite 的请求遵守以下基本“礼貌性”约束：

- 同一域名请求间增加最小间隔（2 秒），避免突发请求压力。
- 遵守目标站点 `robots.txt` 中与自动化访问相关的限制；若 robots.txt 明确禁止访问对应路径，该 case 将被跳过并记录 `crash_reason=robots_txt_disallowed`。
- 失败时使用有界退避重试（`browser_open` 的 `open_retry`，默认 2 次重试），不无限重试。

归档到 Git 的截图/文本仅用于内部工程可复核目的。若目标站点存在明确的 robots/ToS 限制自动化抓取或存档，对应 case 应改为不归档 trace（仅保留 pass/fail 摘要），由实现者在归档前逐 case 确认。

归档前会校验 trace 的 v3 完整性要求：`trace_schema_version=3`、`privacy_redaction_version=1`、observation/execution 证据字段及安全截图省略规则；校验失败不会发布 artifact。artifact 采用临时目录完成写入后再发布，失败不会留下可被误认为有效证据的半成品目录。

---

## 🛠 技术栈

*   **LLM Client**: Anthropic Messages API client；默认模型配置为 `claude-sonnet-4-6`，可由运行配置覆盖
*   **Automation**: Playwright (Python)
*   **Environment**: Python 3.11+, uv, dotenv
*   **Testing & Mocking**: pytest, pytest-asyncio
*   **UI/CLI**: Rich (Terminal Formatting)

---

## 📁 项目结构

```
web-agent/
├── main.py              # CLI 入口：单次运行一个任务
├── agent/                # L0~L6 各分层实现
│   ├── agent_controller.py   # L0 编排层
│   ├── observer.py           # L1 感知层
│   ├── planner.py            # L2 推理层
│   ├── action_selector.py    # L3 决策层
│   ├── executor.py            # L4 执行层（+ browser_tools.py）
│   ├── tracer.py              # L5 记录层
│   ├── verifier.py            # L6 评测层
│   ├── config.py / types.py / exceptions.py / llm_client.py / vision.py / prompts.py
├── eval/                 # Eval 体系：case 定义、评测运行器、消融实验
│   ├── cases/                 # 本地 + 公开任务 case 定义（JSON）
│   ├── pages/                 # 本地 case 对应的静态 HTML 页面
│   ├── eval_core.py            # 指标计算与 case 加载
│   ├── run_eval.py             # 评测运行器（生成 eval_summary.md）
│   └── run_ablation.py         # DOM-only vs DOM+Vision 消融实验
├── tests/                # 单元测试（pytest，mock 掉浏览器与 LLM）
├── traces/               # 运行时生成：每次任务的 trace.jsonl / report.json / 截图
├── .env.example           # 环境变量配置示例（含全部 WEBAGENT_* 可选项说明）
└── pyproject.toml
```

---

## 📄 License

本项目基于 [MIT License](LICENSE) 开源。
