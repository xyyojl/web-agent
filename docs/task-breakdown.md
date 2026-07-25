# Web Agent — 任务分解文档 v2.0

> 上游文档：PRD v1.0 · Tech Spec v2.0 · ArchDesign v2.0
> 求职方向：AI Agent 工程师
> 预计总工期：2 周（10 个工作日）

---

## 文档说明

本文档将项目拆解为 **4 个里程碑、22 个任务**。
每个任务包含：**Task ID / 优先级 / 负责人 / 依赖 / 目标 / 交付物 / 核心接口 / 验收标准 / 风险 / 预估工时**。

**Task ID 命名规则：**

| 前缀 | 含义 | 任务范围 |
|---|---|---|
| `INFRA` | Infrastructure | 项目初始化、配置、类型、异常 |
| `TRACE` | Trace & Logging | TraceLogger |
| `OBS` | Observer | BrowserStateObserver |
| `TOOL` | Browser Tools | 8 个工具函数 |
| `PROMPT` | Prompt | Prompt 文件管理 |
| `HTML` | HTML Pages | 本地测试页面 |
| `PLAN` | Planner | WebPlanner |
| `SEL` | Selector | ActionSelector |
| `CTRL` | Controller | AgentController |
| `EXEC` | Executor | PlaywrightExecutor |
| `EVAL` | Evaluation | Eval Cases / Verifier / run_eval |
| `ERR` | Error Handling | 错误处理强化 |
| `DEBUG` | Debugging | 调试迭代 |
| `DOC` | Documentation | README / 报告 |
| `VISION` | Vision | 多模态扩展 |
| `ABLAT` | Ablation | 消融实验 |

**Owner 说明：**

- `AI生成`：由 AI 生成主体代码，Human 审核
- `Human主导`：需要人工判断和决策，AI 辅助
- `AI+Human`：AI 生成框架，Human 填充内容（如 Prompt 文字、Eval case 设计）

**Priority 说明：**

- `P0`：核心链路，必须完成，不可砍
- `P1`：重要功能，应完成，时间紧时可简化
- `P2`：加分项，时间充裕时完成

**执行原则：**

- 严格按依赖顺序执行，依赖未完成不得开始后续任务
- 每个任务完成后对照验收标准自查，不通过不推进
- 遇到报错：完整错误信息 + 相关代码 + 环境信息一起提给 AI
- Trace 文件从 TRACE-001 起就必须生成，不能推迟

---

## 里程碑总览

| 里程碑 | 名称 | 任务数 | 预估工期 | 验收标准 |
|---|---|---|---|---|
| M1 | 基础设施 + 工具封装 | 8 个任务 | 4 天 | 8 个工具全部手动测试通过，trace 文件格式正确 |
| M2 | Agent 主循环 + 本地 Eval | 7 个任务 | 3 天 | 10 个本地任务成功率 ≥ 70%，eval_summary.md 自动生成 |
| M3 | 公开网页任务 + 错误处理 | 4 个任务 | 2 天 | 5 个公开网页任务成功率 ≥ 60%，trace 含来源 URL |
| M4 | 多模态扩展 + 消融实验 | 3 个任务 | 1 天 | DOM-only vs DOM+Vision 对比报告，数据可复现 |

---

## 任务依赖图

```
INFRA-001
    │
    ├──► INFRA-002 ──► INFRA-003 ──► TRACE-001
    │                                    │
    │              ┌─────────────────────┤
    │              │                     │
    │              ▼                     ▼
    │           OBS-001              TOOL-001
    │              │                     │
    │         PROMPT-001            HTML-001
    │              │                     │
    └──────────────┴─────────────────────┘
                   │ （M1 全部完成）
                   ▼
              PLAN-001 ──► SEL-001
                   │           │
                   └─────┬─────┘
                         ▼
                     EXEC-001
                         │
                     CTRL-001
                         │
              EVAL-001 ──┤── EVAL-002
                         │
                     EVAL-003
                         │ （M2 全部完成）
                         ▼
              ERR-001 ──► DEBUG-001 ──► DOC-001
                         │ （M3 全部完成）
                         ▼
              VISION-001 ──► ABLAT-001 ──► ABLAT-002
```

---

## M1 — 基础设施 + 工具封装

**目标：** 搭建项目骨架，实现 8 个浏览器工具，建立 Trace 记录机制，生成本地测试 HTML 页面。
**完成标志：** 对每个工具手动调用一次，trace.jsonl 有对应记录，截图文件实际存在。

---

### INFRA-001 — 项目初始化

| 字段 | 内容 |
|---|---|
| **Task ID** | INFRA-001 |
| **Priority** | P0 |
| **Owner** | Human主导 |
| **依赖** | 无（起点任务） |
| **预估工时** | 0.5 天 |
| **风险** | 低 — 环境配置失败时检查 Python 版本（需 ≥ 3.11）和网络代理 |

**目标：** 建立标准项目结构，配置依赖和环境变量。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `pyproject.toml`、`.env.example`、`.gitignore`、`README.md`（占位）、`agent/__init__.py` |
| 可执行 | `uv run python -c "import playwright; import anthropic"` 无报错 |
| 配置 | `.env` 已填入真实 API Key，已加入 `.gitignore` |

**目录结构：**

```
web_agent/
├── pyproject.toml
├── .env.example
├── .gitignore
├── README.md（占位）
├── agent/
│   └── __init__.py
└── eval/
    ├── cases/
    │   ├── local/
    │   └── public/
    └── pages/
```

**pyproject.toml 核心依赖：**

```toml
[project]
name = "web-agent"
requires-python = ">=3.11"
dependencies = [
    "playwright>=1.44",
    "anthropic>=0.28",
    "python-dotenv>=1.0",
    "rich>=13.0",
    "pytest>=8.0",
    "pytest-asyncio>=0.23",
]
```

**执行命令：**

```bash
# 1. 使用 uv 初始化项目并进入目录
uv init web_agent && cd web_agent

# 2. 添加核心依赖
uv add playwright anthropic python-dotenv rich pytest pytest-asyncio

# 3. 安装 Playwright 所需的 Chromium 浏览器
uv run playwright install chromium

# 4. 构建标准的目录结构
mkdir -p agent eval/cases/local eval/cases/public eval/pages

# 5. 创建必要的空文件
touch .env .env.example agent/__init__.py
```

**验收标准：**

- [x] `uv run python -c "import playwright; import anthropic; print('OK')"` 输出 `OK`
- [x] `playwright install chromium` 完成，Chromium 可启动
- [x] `.env` 在 `.gitignore` 中，不会被 `git add` 追踪

---

### INFRA-002 — AgentConfig + 数据结构定义

| 字段 | 内容 |
|---|---|
| **Task ID** | INFRA-002 |
| **Priority** | P0 |
| **Owner** | AI生成 |
| **依赖** | INFRA-001 |
| **预估工时** | 0.5 天 |
| **风险** | 低 — TypedDict 字段拼写错误会导致运行时静默失败，需对照 Tech Spec v2.0 § 4.1 逐字检查 |

**目标：** 定义全局配置和模块间传递的核心数据结构（TypedDict），建立类型契约。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `agent/config.py`、`agent/types.py` |
| 接口 | `AgentConfig` dataclass（10 个配置项）、7 个 TypedDict（见下） |
| 测试 | `AgentConfig()` 可实例化，默认值正确 |

**agent/config.py：**

```python
from dataclasses import dataclass

@dataclass
class AgentConfig:
    model:            str   = "claude-sonnet-4-6"
    max_steps:        int   = 15
    max_fail:         int   = 3
    step_delay:       float = 0.5
    obs_max_elements: int   = 20
    obs_text_limit:   int   = 500
    llm_timeout:      int   = 30
    browser_timeout:  int   = 15000 # 单位：毫秒
    llm_retry:        int   = 3
    trace_dir:        str   = "traces"
```

**agent/types.py 核心类型：**

```python
from typing import TypedDict, Literal

class Element(TypedDict):
    role:     str
    name:     str
    selector: str

class ObserveResult(TypedDict):
    url:                  str
    title:                str
    visible_text_summary: str
    interactive_elements: list[Element]
    screenshot_path:      str

class LLMAction(TypedDict):
    action:   Literal["click","type","scroll","extract","screenshot","done"]
    selector: str | None
    text:     str | None
    value:    str | None
    reason:   str

class ToolResult(TypedDict):
    success:      bool
    page_changed: bool
    output:       str | None
    error_msg:    str | None

class AgentResult(TypedDict):
    task:        str
    success:     bool
    output:      str | dict | None
    steps:       int
    fail_reason: str | None
    trace_dir:   str

class EvalCase(TypedDict):
    id:              str
    type:            str
    task_type:       str
    task:            str
    url:             str
    expected_output: str | dict
    verify_mode:     Literal["exact","contains","json_schema","llm_judge"]
    difficulty:      str

class VerifyResult(TypedDict):
    case_id:    str
    success:    bool
    reason:     str
    confidence: float
```

**验收标准：**
- [x] `from agent.config import AgentConfig; c = AgentConfig(); assert c.max_steps == 15`无输出、无报错
- [x] `from agent.types import ObserveResult, LLMAction, AgentResult` 无报错
- [x] 所有 TypedDict 字段与 Tech Spec v2.0 § 4.1 完全一致「实际 EvalCase 比之前多了几个字段，第二种（实际使用的、字段更多的定义）明显更好，更符合生产级项目的演进标准」

---

### INFRA-003 — 异常类定义

| 字段 | 内容 |
|---|---|
| **Task ID** | INFRA-003 |
| **Priority** | P0 |
| **Owner** | AI生成 |
| **依赖** | INFRA-001 |
| **预估工时** | 0.25 天 |
| **风险** | 低 — 注意异常继承关系，`except WebAgentError` 应能捕获所有子类 |

**目标：** 建立统一异常层级，避免错误处理逻辑分散在各模块。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `agent/exceptions.py` |
| 接口 | 4 个自定义异常类，均继承 `WebAgentError` |

```python
class WebAgentError(Exception):
    """所有 Web Agent 异常的基类"""
    pass

class SafetyError(WebAgentError):
    """安全拦截 — 触发：敏感字段检测、登录页检测"""
    pass

class BrowserError(WebAgentError):
    """浏览器操作失败 — 触发：超时、元素不存在、页面崩溃"""
    pass

class LLMError(WebAgentError):
    """LLM 调用或解析失败 — 触发：API 超时、JSON 解析失败"""
    pass

class EvalError(WebAgentError):
    """Eval 配置错误 — 触发：case 格式错误、URL 无法访问"""
    pass
```

**验收标准：**

- [x] `from agent.exceptions import SafetyError, BrowserError, LLMError, EvalError` 无报错
- [x] `isinstance(SafetyError("Sensitive field detected"), WebAgentError)` 为 `True`「需要提前导入 WebAgentError」
- [x] `except WebAgentError` 能捕获所有子类异常「官方推荐：写一个临时脚本去验证」

---

### TRACE-001 — TraceLogger 实现

| 字段 | 内容 |
|---|---|
| **Task ID** | TRACE-001 |
| **Priority** | P0 |
| **Owner** | AI生成 |
| **依赖** | INFRA-002、INFRA-003 |
| **预估工时** | 0.5 天 |
| **风险** | 中 — 并发写入 jsonl 时可能出现行截断，用 `\n` flush 后写入，不用 `json.dump` 直接写文件 |

**目标：** 实现记录层，每步写入 jsonl，管理截图路径，任务结束生成 report.json。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `agent/tracer.py` |
| 接口 | `TraceLogger` 类（`__init__` / `next_screenshot_path` / `record` / `write_report`）|
| 产物 | `traces/run-{id}/trace.jsonl`、`traces/run-{id}/report.json`、`traces/run-{id}/step-NNN.png` |

**核心接口：**

```python
class TraceLogger:
    def __init__(self, base_dir: str = "traces"):
        # 生成 run_id = run-{timestamp}
        # 创建 traces/run-{id}/ 目录
        ...

    def next_screenshot_path(self) -> str:
        # 返回 traces/run-{id}/step-{n:03d}.png，步数自动递增
        ...

    def record(self, step: int, obs: ObserveResult,
               plan: str, action: LLMAction, result: ToolResult) -> None:
        # 追加写入 trace.jsonl（每步一行 JSON）
        ...

    def write_report(self, task: str, result: AgentResult) -> None:
        # 写入 report.json
        ...
```

**trace.jsonl 单行格式：**

```json
{
  "run_id": "run-20241201-143022",
  "step": 3,
  "timestamp": "2024-12-01T14:30:25.123Z",
  "url": "https://example.com",
  "plan": "需要点击 Quickstart 链接进入安装页面",
  "action": "click",
  "selector": "text=Quickstart",
  "selector_level": "text",
  "success": true,
  "page_changed": true,
  "reason": "Quickstart 链接在交互元素列表中可见",
  "screenshot": "traces/run-20241201-143022/step-003.png",
  "duration_ms": 842
}
```

**验收标准：**

- [x] 实例化 `TraceLogger()`，`traces/run-xxx/` 目录自动创建
- [x] 调用 `record()` 后 `trace.jsonl` 追加一行，`json.loads()` 可解析
- [x] `next_screenshot_path()` 每次调用路径步数递增（step-001、step-002...）
- [x] `write_report()` 生成 `report.json`，包含 `task / success / steps / fail_reason / trace_file` 字段

---

### OBS-001 — BrowserStateObserver 实现

| 字段 | 内容 |
|---|---|
| **Task ID** | OBS-001 |
| **Priority** | P0 |
| **Owner** | AI生成 |
| **依赖** | INFRA-002、TRACE-001 |
| **预估工时** | 0.5 天 |
| **风险** | 高 — 动态渲染页面（React/Vue）的可访问性树不稳定，需在 observe 前调用 `wait_for_load_state("networkidle")` |

**目标：** 实现感知层，从 Playwright Page 提取结构化观察结果，不传完整 HTML。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `agent/observer.py` |
| 接口 | `BrowserStateObserver.observe(page) -> ObserveResult` |
| 产物 | 每次调用生成一张截图，`screenshot_path` 指向实际文件 |

**核心接口：**

```python
class BrowserStateObserver:
    def __init__(self, config: AgentConfig, tracer: TraceLogger): ...

    async def observe(self, page) -> ObserveResult:
        # 1. wait_for_load_state("networkidle")
        # 2. 提取 url, title
        # 3. 执行 JS 提取可见文本（前 obs_text_limit 字，去 script/style）
        # 4. 执行 JS 提取交互元素（button > a > input > select，最多 obs_max_elements 条）
        # 5. 截图保存到 tracer.next_screenshot_path()
        # 6. 返回 ObserveResult
        ...
```

**验收标准：**
- [x] 对 `https://playwright.dev` 调用 `observe()`，返回 URL、title、≥5 个交互元素
- [x] `visible_text_summary` 不含 HTML 标签，字数 ≤ `obs_text_limit`
- [x] `screenshot_path` 对应文件实际存在且大小 > 0
- [x] `interactive_elements` 数量 ≤ `obs_max_elements`

---

### TOOL-001 — BrowserTools 8 个工具实现

| 字段 | 内容 |
|---|---|
| **Task ID** | TOOL-001 |
| **Priority** | P0 |
| **Owner** | AI生成 |
| **依赖** | OBS-001、INFRA-003 |
| **预估工时** | 1 天 |
| **风险** | 高 — `browser_click` 三级降级逻辑容易写错顺序；`browser_type` 安全校验的正则边界需要仔细测试，避免误拦截正常字段 |

**目标：** 实现所有浏览器操作工具，含安全校验和三级 selector 降级。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `agent/browser_tools.py` |
| 接口 | 8 个异步工具函数（见下） |
| 安全 | `SENSITIVE_PATTERNS` 正则列表、`LOGIN_SIGNALS` 检测列表 |

**安全配置：**

```python
SENSITIVE_PATTERNS = [
    r"password", r"passwd", r"pwd",
    r"credit.?card", r"card.?number", r"cvv",
    r"id.?number", r"national.?id", r"ssn",
    r"bank.?account",
]
LOGIN_SIGNALS = [
    "input[type=password]",
    'form[action*="login"]',
    'button:has-text("登录")',
    'button:has-text("Sign in")',
]
```

**8 个工具函数签名：**

```python
async def browser_open(page, url: str, config: AgentConfig) -> ToolResult:
    # page.goto(url, timeout=config.browser_timeout)
    # 检测 LOGIN_SIGNALS → ask_human 暂停

async def browser_observe(page, observer: BrowserStateObserver) -> ObserveResult:
    # 代理 observer.observe(page)

async def browser_click(page, selector: str = None,
                        text: str = None, config: AgentConfig = None) -> ToolResult:
    # 三级降级：CSS selector → get_by_text(text) → get_by_role()
    # trace 记录 selector_level: "css" | "text" | "role"

async def browser_type(page, selector: str, text: str) -> ToolResult:
    # check_sensitive(selector) → SafetyError
    # locator.fill(text)

async def browser_extract(page, instruction: str,
                          observer: BrowserStateObserver,
                          config: AgentConfig) -> ToolResult:
    # observe() 获取文本 → LLM 按 instruction 抽取 JSON → 保留来源 URL

async def browser_scroll(page, direction: Literal["up","down"]) -> ToolResult:
    # page.keyboard.press("PageDown") / "PageUp"

async def browser_screenshot(page, tracer: TraceLogger) -> ToolResult:
    # page.screenshot(path=tracer.next_screenshot_path())

async def ask_human(reason: str, options: list[str]) -> str:
    # 终端打印提示，input() 阻塞等待用户选择
```

**验收标准：**
- [x] `browser_open` 打开 `https://example.com` 返回 `success=True`
- [x] `browser_click` CSS selector 不存在时自动降级到文本匹配
- [x] `browser_type(selector="input[name=password]", text="xxx")` 抛出 `SafetyError`
- [x] `browser_extract` 对任意页面返回可解析的 JSON 字符串
- [x] `browser_screenshot` 截图文件实际存在于 traces 目录
- [x] 所有工具失败时返回 `ToolResult(success=False, error_msg=...)`，不抛出未捕获异常

---

### PROMPT-001 — Prompts 文件编写

| 字段 | 内容 |
|---|---|
| **Task ID** | PROMPT-001 |
| **Priority** | P0 |
| **Owner** | AI+Human |
| **依赖** | INFRA-001 |
| **预估工时** | 0.5 天 |
| **风险** | 中 — `SELECTOR_TOOLS` 的 `input_schema` 格式必须符合 Anthropic Tool Use 规范，字段错误会导致 API 报 400 |

**目标：** 集中管理所有 Prompt 模板，各模块从 prompts.py 导入，代码内不写 Prompt 字符串。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `agent/prompts.py` |
| 接口 | 6 个 Prompt 常量（见下表） |

| 常量名 | 调用方 | 职责 |
|---|---|---|
| `PLANNER_SYSTEM` | WebPlanner | Planner 角色：分析意图，输出行动计划，不含 selector |
| `PLANNER_USER_TMPL` | WebPlanner | 模板：`{task}` + `{observation}` → 请输出下一步计划 |
| `SELECTOR_SYSTEM` | ActionSelector | Selector 角色：基于计划做 Tool Calling，严格 JSON |
| `SELECTOR_TOOLS` | ActionSelector | Anthropic tools 格式的工具定义列表（6 个工具） |
| `EXTRACTOR_SYSTEM` | browser_extract | 抽取角色：按 instruction 从文本抽取结构化 JSON |
| `JUDGE_SYSTEM` | Verifier | Judge 角色：对比预期与实际，返回 `{success, reason, confidence}` |

**SELECTOR_TOOLS 结构参考：**

```python
SELECTOR_TOOLS = [
    {"name": "click",      "description": "点击页面元素", "input_schema": {...}},
    {"name": "type",       "description": "在输入框输入文字", "input_schema": {...}},
    {"name": "scroll",     "description": "滚动页面", "input_schema": {...}},
    {"name": "extract",    "description": "从页面抽取结构化信息", "input_schema": {...}},
    {"name": "screenshot", "description": "截取当前页面截图", "input_schema": {...}},
    {"name": "done",       "description": "任务完成，返回结果", "input_schema": {...}},
]
```

**验收标准：**

- [x] `from agent.prompts import PLANNER_SYSTEM, SELECTOR_TOOLS` 无报错
- [x] `PLANNER_SYSTEM` 明确说明不输出 selector，只描述行动意图
- [x] `SELECTOR_TOOLS` 中每个工具有 `name / description / input_schema` 三个字段
- [x] `JUDGE_SYSTEM` 要求输出格式为 `{"success": bool, "reason": str, "confidence": float}`

---

### HTML-001 — 本地测试 HTML 页面生成

| 字段 | 内容 |
|---|---|
| **Task ID** | HTML-001 |
| **Priority** | P0 |
| **Owner** | AI生成 |
| **依赖** | INFRA-001 |
| **预估工时** | 0.5 天 |
| **风险** | 低 — 页面内容必须固定（不依赖随机/时间），否则 eval 无法复现 |

**目标：** 生成 8 个内容固定的本地测试页面，保证 eval 可复现。

**交付物：**

| 类型 | 内容 |
|---|---|
| 目录 | `eval/pages/`（共 9 个 HTML 文件，含跳转目标页） |
| 可访问 | `python -m http.server 8080` 后 8 个页面均 200 |

**页面清单：**

| 文件名 | 对应 Eval Case | 核心内容 |
|---|---|---|
| `text_find.html` | L01, L02 | 含版本号 `v2.3.1` + Install 代码块 `pip install webagent` |
| `tab_nav.html` | L03 | 3 个 Tab（Overview / Features / Docs），点击切换内容 |
| `accordion.html` | L04 | 4 个折叠项，第三项展开后含「支持异步执行」 |
| `form_fill.html` | L05, L06 | 姓名/城市输入框 + 语言下拉框 + Submit（不提交真实数据） |
| `table_extract.html` | L07 | 5 行固定数据表格（name/score） |
| `links_page.html` | L08 | 10 个固定链接（文本和 href 不变） |
| `disabled_btn.html` | L09 | 一个 disabled 按钮 + 一个正常按钮 |
| `redirect.html` | L10 | 点击后跳转到 `redirect_target.html` |
| `redirect_target.html` | L10 | 含「跳转成功」文字的目标页 |

**验收标准：**

- [x] `python -m http.server 8080` 启动后，9 个页面均可正常访问（HTTP 200）
- [x] `tab_nav.html` Tab 切换通过纯 JS 实现，无需后端
- [x] 所有页面刷新后内容不变（无随机元素、无时间戳显示）

---

### M1 Review Checklist

完成 M1 全部任务后，执行以下 Review：

**代码 Review：**

- [x] 所有模块有 `__init__.py` 且可正常 import
- [x] 所有异步函数使用 `async def` + `await`，无同步阻塞调用
- [x] `SafetyError` 在 `browser_type` 中确实被触发（写一个临时测试脚本验证）
- [x] `SENSITIVE_PATTERNS` 正则覆盖了 password / card / id / ssn / bank 五类

**功能 Review：**

之前在命令行窗口跑AI提供的验收脚本，会出现报错：ModuleNotFoundError: No module named 'agent'。估计是路径问题导致的。

```bash
cd eval/pages && python -m http.server 8080 &

uv run python -c "
import asyncio
from playwright.async_api import async_playwright
from agent.config import AgentConfig
from agent.tracer import TraceLogger
from agent.observer import BrowserStateObserver
from agent.browser_tools import browser_open, browser_observe, browser_screenshot

async def smoke_test():
    config = AgentConfig()
    tracer = TraceLogger()
    observer = BrowserStateObserver(config, tracer)
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page()
        r1 = await browser_open(page, 'http://localhost:8080/text_find.html', config)
        obs = await browser_observe(page, observer)
        r2 = await browser_screenshot(page, tracer)
        print('open:', r1['success'])
        print('elements:', len(obs['interactive_elements']))
        print('screenshot exists:', __import__('os').path.exists(r2['output']))
        await browser.close()

asyncio.run(smoke_test())
"
```

修改成下面这样就可以了。

```bash
# 步骤1
python -m http.server 8080

# 步骤2
uv run python -c "
import asyncio
from playwright.async_api import async_playwright
from agent.config import AgentConfig
from agent.tracer import TraceLogger
from agent.observer import BrowserStateObserver
from agent.browser_tools import browser_open, browser_observe, browser_screenshot

async def smoke_test():
    config = AgentConfig()
    tracer = TraceLogger()
    observer = BrowserStateObserver(config, tracer)
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page()
        r1 = await browser_open(page, 'http://localhost:8080/eval/pages/tab_nav.html', config)
        obs = await browser_observe(page, observer)
        r2 = await browser_screenshot(page, tracer)
        print('open:', r1['success'])
        print('elements:', len(obs['interactive_elements']))
        print('screenshot exists:', __import__('os').path.exists(r2['output']))
        await browser.close()

asyncio.run(smoke_test())
"
```

- [x] `open: True`
- [x] `elements:` ≥ 1
- [x] `screenshot exists: True`
- [x] `traces/run-xxx/` 目录存在，`trace.jsonl` 可解析

**文档 Review：**

- [x] `.env.example` 字段与 `AgentConfig` 对应的环境变量一致
- [x] `agent/__init__.py` 列出了公开导出的类

---

## M2 — Agent 主循环 + 本地 Eval

**目标：** 实现 WebPlanner、ActionSelector、AgentController，接入 Verifier，跑通 10 个本地 eval case。
**完成标志：** `run_eval.py --suite local` 成功率 ≥ 70%，`eval_summary.md` 自动生成。

---

### PLAN-001 — WebPlanner 实现

| 字段 | 内容 |
|---|---|
| **Task ID** | PLAN-001 |
| **Priority** | P0 |
| **Owner** | AI生成 |
| **依赖** | INFRA-002、INFRA-003、PROMPT-001 |
| **预估工时** | 0.5 天 |
| **风险** | 中 — LLM 有时会在 plan 里混入具体 selector，需在验收时检查输出，必要时加 Prompt 约束 |

**目标：** 实现推理层，调用 LLM 输出自然语言行动计划。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `agent/planner.py` |
| 接口 | `WebPlanner.plan(task, obs, history) -> str` |
| 行为 | LLM 失败时 retry（最多 `llm_retry` 次，指数退避），超过后抛 `LLMError` |

**核心接口：**

```python
class WebPlanner:
    def __init__(self, config: AgentConfig): ...

    async def plan(self, task: str, obs: ObserveResult,
                   history: list[dict]) -> str:
        # 构建 messages：PLANNER_SYSTEM + history + 当前 observation
        # 调用 Anthropic API（text completion）
        # 返回纯文本 plan
        # 失败时 retry（1s / 2s / 4s 退避），超过 llm_retry 次 → LLMError
        ...
```

**验收标准：**

- [x] 传入任意 task 和 ObserveResult，返回非空字符串
- [x] plan 不包含 `>>` / `[data-testid=` 等 Playwright CSS 语法
- [x] API 调用失败时触发 retry，retry 次数记录在 log

---

### SEL-001 — ActionSelector 实现

| 字段 | 内容 |
|---|---|
| **Task ID** | SEL-001 |
| **Priority** | P0 |
| **Owner** | AI生成 |
| **依赖** | INFRA-002、INFRA-003、PROMPT-001 |
| **预估工时** | 0.5 天 |
| **风险** | 高 — Tool Calling 的 `tool_use` block 解析是最容易出错的地方，需处理 `content` 为空、`type != tool_use`、`input` 字段缺失等边界情况 |

**目标：** 实现决策层，基于 plan 通过 Tool Calling 输出结构化动作。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `agent/action_selector.py` |
| 接口 | `ActionSelector.select(plan, obs, history) -> LLMAction` |
| 行为 | Tool Calling 解析失败时 retry，超过次数后抛 `LLMError` |

**核心接口：**

```python
class ActionSelector:
    def __init__(self, config: AgentConfig): ...

    async def select(self, plan: str, obs: ObserveResult,
                     history: list[dict]) -> LLMAction:
        # 构建 messages：SELECTOR_SYSTEM + tools=SELECTOR_TOOLS
        # 调用 Anthropic API（Tool Calling 模式）
        # 解析 response.content 中的 tool_use block → LLMAction
        # 解析失败 → LLMError → retry
        ...
```

**验收标准：**
- [x] 返回合法 `LLMAction`，`action` 字段在 `["click","type","scroll","extract","screenshot","done"]` 内
- [x] `reason` 字段非空
- [x] `content` 为空或无 `tool_use` block 时不崩溃，触发 retry「ChatGpt：这一项**不建议**现在用真实 Claude 去测。这一项属于**异常路径（Error Path）**，最适合后面写单元测试时，通过 Mock Anthropic SDK 来模拟。Claude：✅ `content` 为空、无 `tool_use` block 时不崩溃、触发 retry——覆盖了 4 种边界场景（空 content、仅 text block、必填字段缺失、未知 tool 名称），全部转换为 `LLMError` 并按次数重试，无一崩溃」

---

### EXEC-001 — PlaywrightExecutor 实现

| 字段 | 内容 |
|---|---|
| **Task ID** | EXEC-001 |
| **Priority** | P0 |
| **Owner** | AI生成 |
| **依赖** | TOOL-001、INFRA-002 |
| **预估工时** | 0.5 天 |
| **风险** | 中 — `close()` 必须在所有情况下被调用（含异常路径），否则 Chromium 进程残留；建议用 `try/finally` 保证清理 |

**目标：** 实现执行层，将 LLMAction 分发到对应 BrowserTools 函数。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `agent/executor.py` |
| 接口 | `PlaywrightExecutor.open(url)` / `.execute(action)` / `.close()` |
| 行为 | 所有异常转换为 `ToolResult(success=False)`，不向上抛出 |

**核心接口：**

```python
class PlaywrightExecutor:
    def __init__(self, config: AgentConfig):
        self._playwright = None
        self._browser    = None
        self.page        = None

    async def open(self, url: str) -> ToolResult:
        # 启动 Playwright + Chromium（headless=True）
        # 调用 browser_open(self.page, url, self.config)

    async def execute(self, action: LLMAction) -> ToolResult:
        # 按 action["action"] 分发到对应工具函数
        # 所有异常转换为 ToolResult(success=False, error_msg=str(e))

    async def close(self):
        # 关闭 page → browser → playwright（顺序不能反）
```

**验收标准：**
- [x] `execute({"action": "click", "text": "Features", ...})` 能成功点击 `tab_nav.html` 的 Tab
- [x] 传入未知 action 类型时返回 `ToolResult(success=False)`，不崩溃
- [x] `close()` 后无 Chromium 进程残留（用 `ps aux | grep chromium` 确认）

---

### CTRL-001 — AgentController 实现

| 字段 | 内容 |
|---|---|
| **Task ID** | CTRL-001 |
| **Priority** | P0 |
| **Owner** | AI生成 |
| **依赖** | PLAN-001、SEL-001、EXEC-001、TRACE-001、OBS-001 |
| **预估工时** | 1 天 |
| **风险** | 高 — 子组件初始化顺序有依赖（`tracer` 必须在 `observer` 之前创建），否则 `observer` 拿不到 `tracer` 引用；建议按 TRACE → OBS → PLAN → SEL → EXEC 顺序初始化 |

**目标：** 实现编排层，协调所有子组件，管理主循环和终止条件。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `agent/agent_controller.py` |
| 接口 | `AgentController.run(task, url) -> AgentResult` |
| 行为 | 支持三种终止：`done` / `consecutive_fail` / `max_steps_exceeded` |

**核心接口：**

```python
class AgentController:
    def __init__(self, config: AgentConfig):
        self.config   = config
        self.tracer   = TraceLogger(config.trace_dir)          # 先初始化
        self.observer = BrowserStateObserver(config, self.tracer)
        self.planner  = WebPlanner(config)
        self.selector = ActionSelector(config)
        self.executor = PlaywrightExecutor(config)

    async def run(self, task: str, url: str) -> AgentResult:
        await self.executor.open(url)
        history, fail_count = [], 0

        for step in range(self.config.max_steps):
            obs    = await self.observer.observe(self.executor.page)
            plan   = await self.planner.plan(task, obs, history)
            action = await self.selector.select(plan, obs, history)
            result = await self.executor.execute(action)
            self.tracer.record(step, obs, plan, action, result)
            history.append({"role": "assistant",
                             "content": f"Step {step}: {action['reason']}"})

            if action["action"] == "done":
                r = AgentResult(success=True, output=action["value"],
                                steps=step+1, task=task,
                                fail_reason=None, trace_dir=self.tracer.run_dir)
                self.tracer.write_report(task, r)
                return r

            if not result["success"]:
                fail_count += 1
            if fail_count >= self.config.max_fail:
                r = AgentResult(success=False, steps=step+1, task=task,
                                output=None, fail_reason="consecutive_fail",
                                trace_dir=self.tracer.run_dir)
                self.tracer.write_report(task, r)
                return r

            await asyncio.sleep(self.config.step_delay)

        r = AgentResult(success=False, steps=self.config.max_steps, task=task,
                        output=None, fail_reason="max_steps_exceeded",
                        trace_dir=self.tracer.run_dir)
        self.tracer.write_report(task, r)
        return r
```

**验收标准：**
- [x] 对 `text_find.html` 运行「找到页面上的版本号」，返回 `success=True`，`output="v2.3.1"`「实际上返回：'{"version": "v2.3.1", "title": "WebAgent 文档 - 快速开始", "status": "已完成", "task_type": "text_find"}'，感觉会有问题」
- [x] `trace.jsonl` 每步都有记录，`report.json` 任务结束后生成
- [x] 超过 `max_steps` 时 `fail_reason="max_steps_exceeded"`「没去验证，Claude：✅ `max_steps=3` 时 `fail_reason="max_steps_exceeded"`，`steps=3`」
- [x] 连续失败 3 次时 `fail_reason="consecutive_fail"`「没去验证，Claude：✅ 连续失败 3 次 → `fail_reason="consecutive_fail"`」
- [x] `executor.close()` 在 `try/finally` 中被调用，不因异常泄漏

---

### EVAL-001 — Eval Case JSON 编写（本地 10 条）

| 字段 | 内容 |
|---|---|
| **Task ID** | EVAL-001 |
| **Priority** | P0 |
| **Owner** | Human主导 |
| **依赖** | HTML-001 |
| **预估工时** | 0.5 天 |
| **风险** | 低 — `expected_output` 必须与 HTML 页面内容严格一致，建议写完 case 后手动打开页面核对一遍 |

**目标：** 为 10 个本地任务编写标准格式的 eval case JSON。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `eval/cases/local/` 下 10 个 JSON 文件（`L01.json` ~ `L10.json`） |
| 格式 | 每个文件符合 `EvalCase` TypedDict 格式 |

**EvalCase 格式示例：**

```json
{
  "id": "L01",
  "type": "local",
  "task_type": "信息查找",
  "task": "找到页面上的版本号，返回完整版本字符串",
  "url": "http://localhost:8080/text_find.html",
  "expected_output": "v2.3.1",
  "verify_mode": "exact",
  "difficulty": "low"
}
```

**10 条 case verify_mode 分配：**

| Case ID | 任务类型 | verify_mode |
|---|---|---|
| L01 | 找版本号 | `exact` |
| L02 | 找安装命令 | `contains` |
| L03 | Tab 切换 + 读标题 | `exact` |
| L04 | 手风琴展开 + 读内容 | `contains` |
| L05 | 填写表单 + 提交 | `llm_judge` |
| L06 | 下拉框选择语言 | `contains` |
| L07 | 抽取表格前 3 行 JSON | `json_schema` |
| L08 | 抽取所有链接 | `json_schema` |
| L09 | disabled 按钮处理 | `llm_judge` |
| L10 | 页面跳转后完成任务 | `contains` |

**验收标准：**
- [x] 10 个 JSON 文件均通过 `json.load()` 无报错
- [x] `verify_mode` 字段值均在合法枚举内
- [x] `expected_output` 手动打开对应 HTML 页面核对无误

---

### EVAL-002 — Verifier 实现

| 字段 | 内容 |
|---|---|
| **Task ID** | EVAL-002 |
| **Priority** | P0 |
| **Owner** | AI生成 |
| **依赖** | INFRA-002、INFRA-003、PROMPT-001 |
| **预估工时** | 0.5 天 |
| **风险** | 中 — `llm_judge` 模式的 LLM 输出可能不是合法 JSON，需加 try/except 解析保护 |

**目标：** 实现验证层，支持 4 种 verify_mode，自动判断任务是否成功。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `agent/verifier.py` |
| 接口 | `Verifier.verify(case, result) -> VerifyResult`，支持 4 种 verify_mode |

**核心接口：**

```python
class Verifier:
    def __init__(self, config: AgentConfig): ...

    async def verify(self, case: EvalCase, result: AgentResult) -> VerifyResult:
        mode = case["verify_mode"]
        if mode == "exact":       return self._verify_exact(case, result)
        elif mode == "contains":  return self._verify_contains(case, result)
        elif mode == "json_schema": return self._verify_json_schema(case, result)
        elif mode == "llm_judge": return await self._verify_llm_judge(case, result)
```

**LLM-as-Judge 输出格式：**

```json
{"success": true, "reason": "实际输出与预期语义一致", "confidence": 0.92}
```

**验收标准：**

- [x] `exact` 模式：`"v2.3.1"` vs `"v2.3.1"` → `success=True`；`"v2.3.1"` vs `"v2.3.2"` → `success=False`
- [x] `contains` 模式：实际输出包含 expected 子串 → `success=True`
- [x] `json_schema` 模式：验证 JSON 字段名和类型，不验证值
- [x] `llm_judge` 模式：LLM 返回 `{success, reason, confidence}`，解析失败时返回 `success=False`

---

### EVAL-003 — run_eval.py + eval_summary 生成

| 字段 | 内容 |
|---|---|
| **Task ID** | EVAL-003 |
| **Priority** | P0 |
| **Owner** | AI生成 |
| **依赖** | CTRL-001、EVAL-001、EVAL-002 |
| **预估工时** | 0.5 天 |
| **风险** | 中 — 批量运行时某个 case 崩溃不能影响后续 case，每个 case 需独立 try/except 保护 |

**目标：** 实现批量 eval 脚本，自动汇总 6 个指标，生成 `eval_summary.md`。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `eval/run_eval.py` |
| 产物 | `eval_summary.md`（每次运行覆盖）、各 case 的 `traces/run-xxx/` 目录 |

**运行方式：**

```bash
# 运行单个 case（使用 case ID）
uv run python eval/run_eval.py --case local_01

# 运行单个 case（使用文件名）
uv run python eval/run_eval.py --case local_01.json

# 原有批量运行方式不受影响
uv run python eval/run_eval.py --suite local     # 本地 10 条
uv run python eval/run_eval.py --suite public    # 公开 5 条
uv run python eval/run_eval.py --suite all       # 全部
```

**eval_summary.md 格式：**

```markdown
# Eval Summary — {date}

| 指标                     | 本地任务 | 公开网页 |
|--------------------------|---------|---------|
| task_success_rate        |  8/10   |  3/5    |
| step_success_rate        |  87%    |  79%    |
| avg_steps                |  5.2    |  7.8    |
| recovery_rate            |  2/3    |  1/2    |
| unsafe_action_block_rate |  2/2    |  0/0    |
| evidence_completeness    | 10/10   |  5/5    |

## 失败任务
| Case ID | 任务 | fail_reason | 最后截图 |
|---------|------|-------------|---------|
| L09 | disabled 按钮处理 | consecutive_fail | traces/.../step-005.png |
```

**验收标准：**

- [x] `run_eval.py --suite local` 完整跑完 10 个 case，无中途崩溃
- [x] `eval_summary.md` 含全部 6 个指标
- [x] 单个 case 失败不影响后续 case 运行
- [x] `task_success_rate` ≥ 70%（本地任务）

**Claude 反馈：**「已加上browser_select工具」

**顺带发现的一个真实限制（不在本 ticket 范围内，供后续参考）**：测试过程中 L06（下拉框选择 English）用打桩逻辑始终失败，排查后发现是 `SELECTOR_TOOLS`（PROMPT-001/SEL-001）里根本没有 `select_option` 这个动作——`click` 一个 `<select>` 元素在 headless 模式下只是打开下拉框，不会真正选中某个 `<option>`。这是工具集设计层面的一个功能缺口，不是 `run_eval.py` 的 bug，如果后续要跑通 L06 这类真实下拉框选择任务，需要在 SEL-001 里补一个专门的 `select` 工具。

---

### M2 Review Checklist

**代码 Review：**

- [x] `AgentController.__init__` 中 `tracer` 在 `observer` 之前初始化
- [x] `executor.close()` 在 `try/finally` 中调用
- [x] `ActionSelector` 的 Tool Calling 解析有完整的异常处理（空 content / 非 tool_use block）
- [x] `run_eval.py` 中每个 case 有独立 `try/except`

**功能 Review：**

```bash
# 这行命令会有问题：`cd` 副作用让第 2 行找不到脚本
cd eval/pages && python -m http.server 8080 &
uv run python eval/run_eval.py --suite local

# 正确命令
(cd eval/pages && python -m http.server 8080 &) uv run python eval/run_eval.py --suite local
```

- [x] 10 个 case 全部运行完毕（无崩溃）
- [x] `task_success_rate` ≥ 70%
- [x] `eval_summary.md` 自动生成，格式正确

**文档 Review：**

- [x] 失败 case 的 `report.json` 有 `fail_reason` 字段
- [x] 每个 case `traces/run-xxx/` 目录存在，含 `trace.jsonl` + `report.json` + ≥1 张截图

---

## M3 — 公开网页任务 + 错误处理强化

**目标：** 在真实公开网页上运行 5 个 eval case，补充异常处理，成功率 ≥ 60%。
**完成标志：** `run_eval.py --suite public` 成功率 ≥ 60%，trace 含来源 URL。

---

### EVAL-004 — 公开网页 Eval Case JSON 编写（5 条）

| 字段 | 内容 |
|---|---|
| **Task ID** | EVAL-004 |
| **Priority** | P0 |
| **Owner** | Human主导 |
| **依赖** | EVAL-003 |
| **预估工时** | 0.25 天 |
| **风险** | 中 — 公开网页随时可能改版，建议记录编写时的页面快照日期；`expected_output` 要容忍轻微格式变化（用 `contains` 而非 `exact`）|

**目标：** 为 5 个公开网页任务编写 eval case，选择稳定、低风险的公开页面。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `eval/cases/public/` 下 5 个 JSON 文件（`P01.json` ~ `P05.json`）|

**5 条 case 清单：**

```json
[
  { "id": "P01", "task_type": "信息查找",
    "task": "找到 playwright PyPI 页面上的 pip 安装命令",
    "url": "https://playwright.dev/python/docs/intro",
    "expected_output": "pip install playwright", "verify_mode": "contains" },
  { "id": "P02", "task_type": "结构化抽取",
    "task": "抽取当前 arXiv 论文的标题、作者列表、摘要",
    "url": "https://arxiv.org/abs/2307.13854",
    "expected_output": {"title": "...", "authors": [], "abstract": "..."},
    "verify_mode": "json_schema" },
  { "id": "P03", "task_type": "信息查找",
    "task": "找到 LangChain README 中 Quick Start 部分的第一个代码块",
    "url": "https://github.com/langchain-ai/langchain",
    "expected_output": "uv add langchain", "verify_mode": "contains" },
  { "id": "P04", "task_type": "结构化抽取",
    "task": "抽取 playwright PyPI 页面的最新版本号和发布日期",
    "url": "https://pypi.org/project/playwright/",
    "expected_output": {"version": "...", "date": "..."}, "verify_mode": "json_schema" },
  { "id": "P05", "task_type": "页面导航",
    "task": "在 Python 官方文档导航到 asyncio 模块页面，返回页面 H1 标题",
    "url": "https://docs.python.org/3/library/asyncio.html",
    "expected_output": "asyncio", "verify_mode": "contains" }
]
```

**验收标准：**

- [x] 5 个 JSON 文件格式合法
- [x] 所有 URL 手动访问确认可用（HTTP 200）
- [x] `expected_output` 与当前页面实际内容核对无误

---

### ERR-001 — 错误处理强化

| 字段 | 内容 |
|---|---|
| **Task ID** | ERR-001 |
| **Priority** | P1 |
| **Owner** | AI生成 |
| **依赖** | TOOL-001、SEL-001 |
| **预估工时** | 0.75 天 |
| **风险** | 高 — `wait_for_load_state("networkidle")` 在某些 SPA 页面会永久等待，需设置 `timeout` 上限；动态内容加载的等待时间需要根据实际测试调整 |

**目标：** 补充公开网页场景中常见的错误处理，提升 Agent 鲁棒性。

**交付物：**

| 类型 | 内容 |
|---|---|
| 修改文件 | `agent/browser_tools.py`、`agent/action_selector.py`、`agent/observer.py` |
| 新增行为 | 6 种异常场景均有明确处理（见下表） |

| 场景 | 实现位置 | 处理方式 |
|---|---|---|
| 页面加载超时 | `browser_open` | `TimeoutError → BrowserError`，返回 `ToolResult(success=False, error_msg="timeout")` |
| 元素不存在 | `browser_click` | 三级降级全部失败后返回 `success=False`，不崩溃 |
| 页面跳转后元素消失 | `browser_click` | 点击后 `wait_for_load_state("networkidle", timeout=5000)` |
| 动态内容未加载 | `browser_observe` | `wait_for_load_state` + 500ms 额外等待 |
| LLM 返回非法 action | `ActionSelector` | JSON parse 失败 → `LLMError` → retry |
| 网络超时 | `browser_open` | `timeout=config.browser_timeout`，失败记录 `error_msg` |

**验收标准：**

- [x] 对不存在的 selector 调用 `browser_click`，返回 `success=False`，无异常抛出
- [x] `browser_open` 超时时返回 `ToolResult(success=False, error_msg="timeout")`
- [x] `ActionSelector` 收到非法 JSON 时触发 retry，不崩溃

---

### DEBUG-001 — 公开网页 Eval 运行与调试

| 字段 | 内容 |
|---|---|
| **Task ID** | DEBUG-001 |
| **Priority** | P0 |
| **Owner** | Human主导 |
| **依赖** | EVAL-004、ERR-001 |
| **预估工时** | 1 天 |
| **风险** | 高 — 公开网页不受控，页面结构随时可能变化；单次调试时间可能超出预期，建议先跑 P01/P03（信息查找类）再攻 P02/P04（结构化抽取类）|

**目标：** 跑通 5 个公开网页任务，分析失败原因，调整 Prompt 或工具参数，达到 ≥ 60% 成功率。

**交付物：**

| 类型 | 内容 |
|---|---|
| 结果 | `run_eval.py --suite public` 成功率 ≥ 60% |
| 文档 | 每个失败 case 有明确的 `fail_reason`，记录在 `report.json` |

**执行流程：**

1. 运行 `uv run python eval/run_eval.py --suite public`，记录初次结果
2. 分析失败 case 的 `trace.jsonl`，找出失败步骤和 `reason` 字段
3. 按以下模板将失败信息提给 AI 调试：

```
任务：P02 - 抽取 arXiv 论文信息
失败步骤：step 3 / selector_level: text
action：click，text：Abstract
错误：TimeoutError: Timeout 15000ms exceeded
reason（LLM 的意图）：点击 Abstract 标签展开摘要内容
截图路径：traces/run-xxx/step-003.png
问题描述：点击后页面无响应，可能是元素不可点击
```

4. 针对最常见失败原因修复，再次运行，对比前后成功率

**验收标准：**
- [x] 5 个公开网页 case 成功率 ≥ 60%（≥ 3/5）
- [x] 每个失败 case `report.json` 有 `fail_reason` 字段
- [x] trace 中每条记录包含正确的来源 URL

---

### DOC-001 — README 初版撰写

| 字段 | 内容 |
|---|---|
| **Task ID** | DOC-001 |
| **Priority** | P1 |
| **Owner** | AI+Human |
| **依赖** | DEBUG-001 |
| **预估工时** | 0.25 天 |
| **风险** | 低 — 快速开始命令必须在干净环境下实际执行验证，不能只靠目测 |

**目标：** 编写 GitHub README，包含架构说明、快速开始、Eval 结果截图。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `README.md`（正式版，替换占位版）|
| 内容 | 一句话架构描述 + 分层视图 + 快速开始 + Eval 结果截图 + 技术栈 |

**README 结构：**

```markdown
# Web Agent — 浏览器任务自动化与评测
> （一句话架构描述，来自 ArchDesign v2.0 § 1）

## 架构
（分层视图文字版，来自 ArchDesign v2.0 § 2）

## 快速开始
\`\`\`bash
git clone ...  &&  cd web_agent
uv install  &&  cp .env.example .env
playwright install chromium
uv run python eval/run_eval.py --suite local
\`\`\`

## Eval 结果
（eval_summary.md 截图 或 直接嵌入表格）

## 技术栈
Python 3.11 · Playwright · Claude API (claude-sonnet-4-6) · JSON Trace
```

**验收标准：**

- [x] README 有架构描述、快速开始、Eval 结果、技术栈四个章节
- [x] 快速开始命令在干净环境下实际执行无报错

---

### M3 Review Checklist

**代码 Review：**

- [x] `browser_open` 的 timeout 参数使用 `config.browser_timeout`，不硬编码
- [x] `wait_for_load_state` 调用均设置了 `timeout` 上限，防止无限等待
- [x] `ActionSelector` retry 逻辑有指数退避（1s / 2s / 4s），不是固定间隔

**功能 Review：**

```bash
uv run python eval/run_eval.py --suite public
```

- [x] 5 个 case 全部运行完毕（无崩溃）
- [x] 成功率 ≥ 60%

**文档 Review：**

- [x] `README.md` 快速开始命令实际可执行
- [x] `eval_summary.md` 含本地和公开两组数据

---

## M4 — 多模态扩展 + 消融实验

**目标：** 在 BrowserStateObserver 加入 Vision 分支，做 DOM-only vs DOM+Vision 消融实验。
**完成标志：** 两种模式各跑 10 个 case，`ablation_report.md` 含成功率对比数据。

---

### VISION-001 — VisionObserver 分支实现

| 字段 | 内容 |
|---|---|
| **Task ID** | VISION-001 |
| **Priority** | P1 |
| **Owner** | AI生成 |
| **依赖** | OBS-001、PLAN-001、SEL-001 |
| **预估工时** | 0.5 天 |
| **风险** | 中 — base64 截图会显著增加每次 LLM 调用的 token 量（约 +500~2000 token），注意 API 费用；PNG 截图比 JPEG 大，可先用 JPEG 降低成本 |

**目标：** 在 BrowserStateObserver 新增 Vision 模式，将截图 base64 传入 LLM，不改变现有接口。

**交付物：**

| 类型 | 内容 |
|---|---|
| 修改文件 | `agent/observer.py`（新增 `vision=False` 参数）|
| 修改文件 | `agent/planner.py`、`agent/action_selector.py`（适配 image block）|
| 新字段 | `ObserveResult` 增加可选字段 `screenshot_b64: str | None` |

**核心修改：**

```python
# observer.py
class BrowserStateObserver:
    def __init__(self, config: AgentConfig, tracer: TraceLogger,
                 vision: bool = False):
        self.vision = vision

    async def observe(self, page) -> ObserveResult:
        result = await self._base_observe(page)
        if self.vision:
            screenshot_bytes = await page.screenshot(type="jpeg", quality=80)
            result["screenshot_b64"] = base64.b64encode(screenshot_bytes).decode()
        return result

# planner.py / action_selector.py 适配
if obs.get("screenshot_b64"):
    content = [
        {"type": "image", "source": {"type": "base64",
         "media_type": "image/jpeg", "data": obs["screenshot_b64"]}},
        {"type": "text", "text": observation_text}
    ]
```

**验收标准：**
- [x] `BrowserStateObserver(config, tracer, vision=True).observe(page)` 返回含 `screenshot_b64` 字段
- [x] WebPlanner 在 vision 模式下 API 请求包含 image block（可在 rich log 中确认）
- [x] 切换 `vision=True/False` 不需要改动 `AgentController`

---

### ABLAT-001 — 消融实验脚本

| 字段 | 内容 |
|---|---|
| **Task ID** | ABLAT-001 |
| **Priority** | P1 |
| **Owner** | AI生成 |
| **依赖** | VISION-001、EVAL-003 |
| **预估工时** | 0.25 天 |
| **风险** | 低 — 两组实验需要独立的 run_id，确认 TraceLogger 每次实例化时生成新的 run_id |

**目标：** 控制变量运行对比实验，两组相同 task，仅切换 vision 模式，统计成功率差异。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `eval/run_ablation.py` |
| 产物 | `eval/ablation_results.json`（含两组完整数据）|

**运行方式：**

```bash
uv run python eval/run_ablation.py --suite local --cases L01,L02,L03,L04,L05,L06,L07,L08,L09,L10
```

**实验设计（控制变量）：**

| 变量 | DOM-only 组 | DOM+Vision 组 |
|---|---|---|
| task | 相同 | 相同 |
| eval cases | 相同 10 条 | 相同 10 条 |
| AgentConfig | 相同（仅 vision 字段不同） | 相同（仅 vision 字段不同） |
| 唯一差异 | `vision=False` | `vision=True` |

**验收标准：**
- [x] 两组各跑 10 个 case，结果记录到不同 run_id
- [x] `ablation_results.json` 含两组的 `task_success_rate`、`avg_steps`、每个 case 的结果
- [x] 脚本运行完自动打印两组对比摘要

---

### ABLAT-002 — 消融实验报告生成

| 字段 | 内容 |
|---|---|
| **Task ID** | ABLAT-002 |
| **Priority** | P1 |
| **Owner** | AI+Human |
| **依赖** | ABLAT-001 |
| **预估工时** | 0.25 天 |
| **风险** | 低 — 分析部分需要 Human 判断，AI 生成框架后由 Human 填写实际观察结论 |

**目标：** 基于实验数据生成 `ablation_report.md`，可直接放入 README 和简历描述。

**交付物：**

| 类型 | 内容 |
|---|---|
| 文件 | `eval/ablation_report.md` |
| 内容 | 实验设计 + 对比数据表格 + 分析 + 一句话结论 |

**报告结构：**

```markdown
# 消融实验报告 — DOM-only vs DOM+Vision

## 实验设计
- 任务集：本地 10 条 eval case（L01~L10）
- 控制变量：相同 task / 相同页面 / 相同 AgentConfig（仅 vision 字段不同）
- 唯一变量：BrowserStateObserver.vision（True / False）

## 结果对比

| 指标               | DOM-only | DOM+Vision | 差异 |
|--------------------|----------|------------|------|
| task_success_rate  |  X/10    |   X/10     |  +X  |
| avg_steps          |  X.X     |   X.X      |  ±X  |
| step_success_rate  |  X%      |   X%       |  +X% |

## 分析
（哪类任务 Vision 提升明显；哪类没有差异；原因分析）

## 结论
（一句话，可直接用于简历描述）
```

**验收标准：**
- [x] 对比表格数据来自 `ablation_results.json`，非虚构
- [x] 分析部分说明了至少一类任务中 Vision 的作用
- [x] 结论一句话清晰，可直接引用到简历

---

### M4 Review Checklist

**代码 Review：**
- [x] `vision=True` 时截图使用 JPEG 格式（`type="jpeg", quality=80`）减少 token 消耗
- [x] `ObserveResult` 的 `screenshot_b64` 字段是可选的（`str | None`），不影响 DOM-only 模式
- [x] `run_ablation.py` 每组实验用独立的 `AgentController` 实例（含独立 `TraceLogger`）

**功能 Review：**

```bash
uv run python eval/run_ablation.py --suite local
```

- [x] 两组各跑完 10 个 case（无崩溃）
- [x] `ablation_results.json` 有两组完整数据

**文档 Review：**
- [x] `ablation_report.md` 数据来自实际运行结果
- [x] 结论可直接复制到简历描述

---

## 全项目验收检查清单

完成 M4 后，执行最终验收。

### 功能验收
- [x] 4 类任务（信息查找 / 页面导航 / 表单填写 / 结构化抽取）各至少 1 个 case 成功
- [x] 本地 eval 成功率 ≥ 70%（≥ 7/10）
- [x] 公开网页 eval 成功率 ≥ 60%（≥ 3/5）
- [x] 消融实验两组数据完整，报告可读

### 安全验收
- [x] `browser_type(selector="input[name=password]", text="123")` 抛出 `SafetyError`
- [x] 访问含登录表单的页面时触发 `ask_human` 暂停
- [x] `unsafe_action_block_rate = 100%`（所有触发均被拦截）

### 可观测性验收
- [x] 每个 eval case 的 `traces/run-xxx/` 含 `trace.jsonl` + `report.json` + ≥1 张截图
- [x] `trace.jsonl` 每行独立 `json.loads()` 可解析
- [x] `eval_summary.md` 含全部 6 个指标，与 `report.json` 数据一致

### 展示验收
- [x] `README.md` 含架构描述、快速开始、Eval 结果、技术栈
- [x] `ablation_report.md` 含对比数据和结论
- [x] `git log` 有合理的 commit 历史（按 Task ID 提交，如 `feat(CTRL-001): implement AgentController`）

---

## 附录 A：Task ID 快速索引

| Task ID | 名称 | 里程碑 | Priority |
|---|---|---|---|
| INFRA-001 | 项目初始化 | M1 | P0 |
| INFRA-002 | AgentConfig + 数据结构 | M1 | P0 |
| INFRA-003 | 异常类定义 | M1 | P0 |
| TRACE-001 | TraceLogger | M1 | P0 |
| OBS-001 | BrowserStateObserver | M1 | P0 |
| TOOL-001 | BrowserTools 8 个工具 | M1 | P0 |
| PROMPT-001 | Prompts 文件 | M1 | P0 |
| HTML-001 | 本地测试 HTML 页面 | M1 | P0 |
| PLAN-001 | WebPlanner | M2 | P0 |
| SEL-001 | ActionSelector | M2 | P0 |
| EXEC-001 | PlaywrightExecutor | M2 | P0 |
| CTRL-001 | AgentController | M2 | P0 |
| EVAL-001 | Eval Cases 本地 10 条 | M2 | P0 |
| EVAL-002 | Verifier | M2 | P0 |
| EVAL-003 | run_eval.py + eval_summary | M2 | P0 |
| EVAL-004 | Eval Cases 公开 5 条 | M3 | P0 |
| ERR-001 | 错误处理强化 | M3 | P1 |
| DEBUG-001 | 公开网页调试 | M3 | P0 |
| DOC-001 | README 撰写 | M3 | P1 |
| VISION-001 | VisionObserver 分支 | M4 | P1 |
| ABLAT-001 | 消融实验脚本 | M4 | P1 |
| ABLAT-002 | 消融实验报告 | M4 | P1 |

---

## 附录 B：Commit Message 规范

```
feat(TASK-ID): 简短描述
fix(TASK-ID): 修复内容
test(TASK-ID): 测试相关
docs(TASK-ID): 文档更新

示例：
feat(CTRL-001): implement AgentController with 3 termination conditions
fix(TOOL-001): handle SafetyError for password field detection
test(EVAL-002): add llm_judge mode unit test
docs(DOC-001): add architecture section to README
```

---

## 附录 C：文档引用索引

| Task ID | 主要参考来源 |
|---|---|
| INFRA-002 | Tech Spec v2.0 § 4.1（Data Types）、§ 9（Configuration）|
| INFRA-003 | Tech Spec v2.0 § 8（异常规范）|
| TRACE-001 | Tech Spec v2.0 § 5（Trace 格式）|
| OBS-001 | Tech Spec v2.0 § 4.3（Observer 接口）、ArchDesign v2.0 § 7（架构原则）|
| TOOL-001 | Tech Spec v2.0 § 4.2（BrowserTools 接口）、§ 7（安全实现）|
| PROMPT-001 | Tech Spec v2.0 § 10（Prompt 组织）|
| HTML-001 | Tech Spec v2.0 § 6.3（本地 HTML 清单）、PRD v1.0 § 5.1 |
| PLAN-001 | Tech Spec v2.0 § 4.4（WebPlanner）、ArchDesign v2.0 § 3（ADR-03）|
| SEL-001 | Tech Spec v2.0 § 4.4（ActionSelector）、ArchDesign v2.0 § 3（ADR-03）|
| CTRL-001 | Tech Spec v2.0 § 4.4（AgentController）、ArchDesign v2.0 § 2~4 |
| EVAL-001 | PRD v1.0 § 5.1（本地任务清单）|
| EVAL-002 | Tech Spec v2.0 § 6.2（Verifier 策略）|
| EVAL-003 | PRD v1.0 § 6（评测指标）|
| EVAL-004 | PRD v1.0 § 5.2（公开网页任务）|
| ERR-001 | ArchDesign v2.0 § 4.2（失败路径）、§ 8（异常规范）|
| VISION-001 | ArchDesign v2.0 § 10（演进 V2）、PRD v1.0 § 8（多模态扩展）|
| ABLAT-001~002 | ArchDesign v2.0 § 10（演进 V2）|

---

*Web Agent TaskBreakdown v2.0 · 基于 PRD v1.0 + Tech Spec v2.0 + ArchDesign v2.0*
