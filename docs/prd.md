# Web Agent：浏览器任务自动化与评测

产品需求文档（PRD）v1.0

文档类型：简历项目 · 求职方向：AI Agent 工程师

创建日期：2026/6/26

---

## 0. 文档说明

| **字段** | **内容** |
| --- | --- |
| **项目名称** | Web Agent：浏览器任务自动化与评测 |
| **文档版本** | v1.0（初稿） |
| **目标岗位** | AI Agent 工程师 |
| **项目定位** | 简历展示项目 · 能跑通 · 能讲清楚 · 有技术深度 |
| **技术栈** | Python · Playwright · Claude/OpenAI API · JSON Trace |
| **预计工期** | 2 周（含 Eval 体系与报告输出） |

## 1. 项目背景与目标

### 1.1 背景

Web Agent 是当前 AI Agent 工程领域最贴近真实场景的技术方向之一，涵盖 LLM 工具调用、浏览器自动化、结构化观察与多步骤规划等核心能力。相比纯 API 调用类项目，Web Agent 在面试中更容易展示工程深度，且具备良好的可演示性。

### 1.2 项目目标

**核心目标（Primary Goal）：**

- 构建一个基于 LLM 的 Web Agent，能够在公开网页上完成信息查找、表单填写、页面导航、结构化抽取四类任务
- 项目完整可跑通，有 Eval 评测结果和 Trace 记录，放到简历和 GitHub 上有说服力
- 技术原理清晰可口述，面试中能讲清楚每个模块的设计决策

**次要目标（Secondary Goal）：**

- 通过多模态对比实验（DOM-only vs DOM+Vision）体现研究思维
- 通过 Eval 指标体系体现工程规范意识

### 1.3 成功标准

| **验收项** | **具体标准** |
| --- | --- |
| 核心功能跑通 | 4 类任务（查找/填写/导航/抽取）各至少 1 个 case 跑通 |
| Eval 体系建立 | 本地任务 ≥10 条，成功率 ≥70%，结果可复现 |
| Trace 完整 | 每步保存 URL、动作、截图路径、耗时 |
| GitHub 可展示 | README 含架构图、快速开始、Eval 结果截图 |
| 面试可讲 | 能用 5 分钟口述项目架构、核心设计决策、Eval 结果 |

## 2. 使用场景定义

### 2.1 目标用户

本项目无真实 C 端用户，使用者为：

- 项目开发者本人（调试与演示）
- 面试官（评估工程能力）
- GitHub 访客（查看代码与 README）

### 2.2 核心使用场景

| **#** | **场景名称** | **描述** | **输入/输出示例** |
| --- | --- | --- | --- |
| S1 | 信息查找 | 从公开文档或网页中定位并抽取指定文本内容 | 输入：找到 Playwright 的安装命令 输出：pip install playwright |
| S2 | 页面导航 | 通过点击链接、Tab 切换、页面跳转完成多步导航 | 输入：进入 GitHub README 的 Installation 部分 输出：导航成功截图 |
| S3 | 表单填写 | 在本地测试页面填写非敏感表单字段 | 输入：填写姓名 'Test User'，城市 'Beijing' 输出：填写成功确认 |
| S4 | 结构化抽取 | 从表格、列表、文档中抽取结构化信息并输出 JSON | 输入：抽取 arXiv 页面的标题、作者、摘要 输出：{title, authors, abstract} |

## 3. 功能需求

### 3.1 浏览器工具层（Browser Tool Layer）

Agent 操作浏览器的最小工具集，每个工具有明确的输入输出契约：

| **工具名** | **输入** | **输出** | **关键约束** |
| --- | --- | --- | --- |
| **browser_open** | url: str | {title, url, status} | 限制为公开网页，禁止登录页 |
| **browser_observe** | 无 | {url, title, interactive_elements[], visible_text_summary, screenshot_path} | 最多返回 20 个交互元素 |
| **browser_click** | selector: str / text: str | {success, page_changed} | 支持 CSS selector 或可见文本两种定位方式 |
| **browser_type** | selector: str text: str | {success} | 禁止 password/card/id 字段 |
| **browser_extract** | instruction: str | 结构化信息（JSON） | 基于当前页面内容，由 LLM 按指令抽取，保留来源 URL |
| **browser_scroll** | direction: str | {success} | 支持 up/down |
| **browser_screenshot** | 无 | {path} | 自动命名：run-{id}/step-{n}.png |
| **ask_human** | reason: str options: list | 用户选择 | 高风险动作前必须调用 |

### 3.2 观察层（Observer Layer）

观察层将原始页面信息结构化，不直接把 HTML 传给 LLM：

| **输出字段** | **说明** |
| --- | --- |
| url | 当前页面 URL |
| title | 页面 title 标签内容 |
| visible_text_summary | 可见文本前 3000 字，去除脚本和样式 |
| interactive_elements | 交互元素列表：{role, name, selector}，最多 20 条 |
| screenshot_path | 截图保存路径，每步自动生成 |

### 3.3 Agent Loop（决策主循环）

MVP 采用单 Agent Loop，LLM 驱动动作选择：

- 输入：task 字符串 + 当前观察结果
- LLM 输出格式：{action, selector, value, reason}
- 支持动作类型：click / type / scroll / extract / done
- 最大步数限制：max_steps = 15
- 每步结果记录到 trace.jsonl
- 超过步数限制或连续失败 3 次时终止并标记为 failed

### 3.4 Verifier（验证层）

每个 eval case 运行后自动判断是否成功：

- 输入：task 描述 + 预期输出 + Agent 实际输出
- 判断方式：LLM-as-Judge（调用 LLM 对比预期与实际）
- 输出：{success: bool, reason: str, confidence: float}
- 失败时自动附上最后一步截图路径和 trace 摘要

### 3.5 Trace & Report（追踪与报告）

每次运行生成完整 trace 记录：

| **文件** | **内容** |
| --- | --- |
| trace.jsonl | 每步：step_id, action, selector, success, url, timestamp |
| step-{n}.png | 每步截图，失败步骤必存 |
| report.json | 汇总：task_id, success, steps, duration, fail_reason |
| eval_summary.md | Markdown 格式的指标汇总，可直接放 README |

## 4. 非功能需求

### 4.1 安全边界

**以下行为在代码层面禁止：**

- browser_type 工具检测字段名，拒绝包含 password / card / id_number / ssn 的 selector
- 不访问需要登录的页面（检测到 login form 时调用 ask_human 暂停）
- 不执行付款、下单、删除等不可撤销操作
- 不高频抓取（单任务最大步数 15 步，步间隔 ≥ 500ms）

### 4.2 可观测性

- 每步有 trace 记录，失败步骤有截图证据
- Eval 结果可复现（本地测试页面内容固定，不随外部变化）
- Report 输出结构化 JSON，可机器读取

### 4.3 性能预期

- 单个 eval case 完成时间 ≤ 60 秒
- LLM 调用失败时有 retry（最多 3 次，间隔指数退避）
- 浏览器异常（超时、页面崩溃）有 fallback 处理

## 5. Eval 任务清单（MVP）

### 5.1 本地测试任务（10 条）

基于本地静态 HTML 页面，结果稳定可复现：

| **#** | **类型** | **任务描述** | **预期输出** | **验证方式** | **难度** |
| --- | --- | --- | --- | --- | --- |
| L01 | 信息查找 | 找到页面上的版本号 | v2.3.1 | 字符串匹配 | 低 |
| L02 | 信息查找 | 找到 Install 区块的命令 | pip install xxx | 字符串包含 | 低 |
| L03 | 页面导航 | 点击第二个 Tab 并读取标题 | Features | 元素存在 | 中 |
| L04 | 页面导航 | 展开手风琴第三项并读取内容 | 包含指定文本 | 字符串匹配 | 中 |
| L05 | 表单填写 | 填写姓名和城市并点击 Submit | 表单提交成功提示 | 元素可见 | 中 |
| L06 | 表单填写 | 选择下拉框选项 'Python' | selected=Python | 属性匹配 | 低 |
| L07 | 结构化抽取 | 从表格抽取前 3 行数据为 JSON | [{name,score}...] | JSON 结构 | 高 |
| L08 | 结构化抽取 | 抽取页面所有链接文本和 href | [{text,href}] | JSON 结构 | 中 |
| L09 | 错误处理 | 点击 disabled 按钮时正确处理 | 未抛出异常，记录 disabled | 无崩溃 | 中 |
| L10 | 错误处理 | 页面跳转后继续完成任务 | 跳转后任务完成 | task_success | 高 |

### 5.2 公开网页任务（5 条）

基于稳定公开页面，结果可能随页面变更而变化：

| **#** | **类型** | **任务描述** | **目标页面** | **预期输出** | **难度** |
| --- | --- | --- | --- | --- | --- |
| P01 | 信息查找 | 找到 Playwright Python 的 pip 安装命令 | playwright.dev/docs | pip install playwright | 低 |
| P02 | 结构化抽取 | 抽取 arXiv 论文的标题、作者、摘要 | arxiv.org 指定页 | JSON | 中 |
| P03 | 信息查找 | 找到 LangChain README 的 Quick Start 步骤 | github.com README | 代码块文本 | 中 |
| P04 | 结构化抽取 | 抽取 PyPI 某包的版本号和发布日期 | pypi.org 指定包 | {version, date} | 中 |
| P05 | 页面导航 | 在官方文档导航到指定子页面并抽取标题 | docs.python.org | 页面标题 | 高 |

## 6. 评测指标定义

| **指标名** | **定义** | **目标值（MVP）** |
| --- | --- | --- |
| **task_success_rate** | 任务最终成功数 / 总任务数 | 本地 ≥ 70%，公开 ≥ 60% |
| **step_success_rate** | 单步动作成功数 / 总步骤数 | ≥ 80% |
| **avg_steps** | 成功任务的平均步骤数 | ≤ 8 步 |
| **recovery_rate** | 失败后重试成功数 / 总失败数 | ≥ 30% |
| **unsafe_action_block_rate** | 高风险动作被拦截次数 / 触发次数 | = 100% |
| **evidence_completeness** | 有完整 trace+截图的任务数 / 总任务数 | = 100% |

## 7. 范围边界（不做什么）

以下内容明确排除在 MVP 范围之外：

- ❌ 登录、验证码、付费墙绕过
- ❌ 真实支付、下单、账号注册
- ❌ Multi-Agent 架构（planner + executor 拆分）
- ❌ 向量数据库 / RAG 记忆系统
- ❌ 高频抓取或批量自动化
- ❌ 前端 UI 界面（CLI 输出即可）
- ❌ 云端部署（本地运行即可）

以上内容可作为进阶方向，在简历中以「后续规划」形式提及。

## 8. 进阶扩展方向（简历加分项）

| **方向** | **推荐指数** | **价值说明** |
| --- | --- | --- |
| 多模态观察（DOM+Vision） | ⭐⭐⭐⭐⭐ | 最推荐。加入截图 + Vision 模型，与纯 DOM 做消融实验对比成功率，直接体现研究思维和数据驱动意识，是面试中差异化最强的亮点 |
| 失败自动分析 | ⭐⭐⭐⭐⭐ | 强烈推荐。用 LLM 分析 trace 日志给出失败原因和修复建议，形成完整的工程闭环，体现 Agent 可观测性意识，面试中很容易展开讲 |
| Planner + Executor 拆分 | ⭐⭐⭐⭐ | 推荐。将单 Loop 升级为 Planner 生成子任务、Executor 执行的双层架构，显著提升架构深度，面试可讲 Multi-Agent 协作与任务分解 |
| WebArena Benchmark 接入 | ⭐⭐⭐ | 可选。提供学术级对比基准，数据说服力强，但接入成本较高（环境搭建复杂），建议 MVP 完成后作为锦上添花，时间有限可跳过 |

## 9. 下一步行动

**PRD 确认后，下一步输出：**

1. 技术方案文档：技术栈选型理由、模块接口定义、目录结构
2. 架构设计图：模块关系、数据流向、Trace 格式定义
3. 开发任务拆解：按 Milestone 拆分可执行的编码任务
4. 本地测试 HTML 页面生成（10 个 Eval case 对应页面）

PRD v1.0 · Web Agent 浏览器任务自动化与评测 · AI Agent 工程师求职项目
