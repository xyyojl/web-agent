# Web Agent：浏览器任务自动化与评测

技术方案文档（Tech Spec）v2.0

基于 PRD v1.0 · 较 v1.0 新增：新架构 / 设计原则 / 接口约束 / 异常规范 / 配置说明 / Prompt 组织 / 日志规范

创建日期：2026/6/29

---

## 0. 文档概览

| **字段** | **内容** |
| --- | --- |
| **上游文档** | Web Agent PRD v1.0 → Tech Spec v2.0（当前） |
| **文档目标** | 明确技术选型、模块接口、目录结构、数据格式、开发里程碑 |
| **技术栈** | Python 3.11 · Playwright · Anthropic Messages API client（默认模型 `claude-sonnet-4-6`，可由运行配置覆盖）· JSON / JSONL |
| **运行环境** | 本地开发机（macOS / Linux），无需云端部署 |
| **预计代码量** | ~800 行 Python（不含测试 HTML 页面） |
| **关联里程碑** | M1 工具封装 → M2 本地 Eval → M3 公开网页 → M4 多模态对比 |

## 1. 技术选型与理由

### 1.1 核心库选型

| **模块** | **选型** | **选择理由** | **未选方案** |
| --- | --- | --- | --- |
| **浏览器自动化** | Playwright (Python) | 原生异步支持；可访问性树 API 完善；文档质量高；截图稳定 | Selenium（同步为主，selector 脆弱） |
| **LLM** | Anthropic Messages API client；默认模型 `claude-sonnet-4-6` | 工具调用格式规范；长上下文处理能力强；JSON 输出稳定；实际模型名可由运行配置覆盖 | 以 artifact provenance 记录每次实际运行模型 |
| **Agent 框架** | 自写 Loop （无框架） | 面试可完整讲清楚；无黑盒依赖；调试链路透明；代码量可控 | LangChain / LlamaIndex（隐藏细节，面试不易深讲） |
| **数据格式** | JSON / JSONL | 人类可读；无需额外依赖；天然支持逐行追加（trace） | SQLite（过重） |
| **HTTP 本地服务** | Python http.server | 零依赖，一行启动，eval 复现稳定 | Flask（多余） |
| **包管理** | uv | 速度快；lockfile 保证复现；现代 Python 项目标准 | pip + venv（慢，无 lock） |

> **⚠️ 关键决策：为什么不用 LangChain**
>
> 不引入 Agent 框架是核心决策。自写 Loop 让每一行代码的意图都清晰，面试时能从 System Prompt 设计、工具调用格式、错误处理策略逐层展开，而不是说「LangChain 帮我处理了」。

### 1.2 依赖清单

**核心依赖（pyproject.toml）：**

```text
playwright>=1.44        # 浏览器自动化
anthropic>=0.28         # Claude API SDK
python-dotenv>=1.0      # 环境变量管理
rich>=13.0              # 终端彩色输出（调试友好）
pytest>=8.0             # 测试框架
pytest-asyncio>=0.23    # 异步测试支持
```

## 2. 设计原则（Design Principles）

以下原则是所有模块设计决策的依据，面试中「为什么这样做」的问题均可归结到这里：

| **#** | **原则** | **含义与体现** |
| --- | --- | --- |
| **P1** | 透明优于黑盒 (Transparent over Black-box) | 自写 Agent Loop 而非使用 LangChain；每步记录 reason 字段暴露 LLM 决策链；所有模块输入输出均为可读 JSON |
| **P2** | 最小信息原则 (Minimum Viable Context) | Observer 不传完整 HTML，只提取可见文本摘要（默认最多 3000 字）+ 交互元素（20 条）；字符数不能换算为固定 token，较大上限提升页面覆盖率但增加 prompt token、延迟与费用，可由 `WEBAGENT_OBS_TEXT_LIMIT` 覆盖 |
| **P3** | 失败可追溯 (Failure Traceability) | 每步强制截图 + trace.jsonl；失败步骤必存截图；reason 字段记录决策意图；任务结束生成 report.json 汇总 |
| **P4** | 安全默认拒绝 (Secure by Default) | 敏感字段在工具层拦截，不依赖 LLM 判断；检测到登录表单立即暂停并 ask_human；高风险动作不可绕过 |
| **P5** | 模块边界清晰 (Clear Module Boundaries) | 每个模块只有一个职责；模块间通过 TypedDict 传递数据，不共享状态；AgentController 是唯一的编排入口 |
| **P6** | Eval 驱动开发 (Eval-Driven Development) | 先定 Eval case，再写实现；本地 HTML 页面内容固定保证复现；每次迭代都有指标对比，不凭感觉判断好坏 |

## 3. 系统架构

### 3.1 模块关系总览

系统由 5 个核心模块组成，数据流向单向流动，模块间通过明确的数据结构解耦：

| **#** | **模块** | **职责** | **输入** | **输出** |
| --- | --- | --- | --- | --- |
| **M1** | BrowserTools | 封装 Playwright，提供 8 个工具函数，处理异步、截图、安全校验 | 工具名 + 参数 | 标准化结果 dict |
| **M2** | Observer | 从当前页面提取结构化观察结果，过滤噪音，限制 token 量 | Playwright Page | ObserveResult |
| **C0** | AgentController | 唯一编排入口，协调所有子组件，管理步数、失败计数、终止条件 | task: str url: str | AgentResult |
| **M4** | Tracer | 每步写入 trace.jsonl，保存截图，任务结束生成 report.json | StepRecord | trace.jsonl / report.json |
| **M5** | Verifier | 对比预期与实际输出，用 LLM-as-Judge 判断成功，汇总 eval 指标 | EvalCase + AgentResult | VerifyResult / eval_summary.md |

### 3.2 数据流图（文字版）

用户输入 task

```text
    │
    ▼
AgentController.run(task, url)
    │  初始化 history=[]、step=0、fail_count=0
    │
    ├─► Observer.observe()  ──► ObserveResult
    │       │ url / title / interactive_elements[] / visible_text_summary / screenshot_path
    │       │
    │       ▼
    ├─► LLM.complete(history + observation)
    │       │ 返回：{action, selector/text, value, reason}
    │       │
    │       ▼
    ├─► BrowserTools.execute(action)  ──► ToolResult
    │       │ click / type / scroll / extract / screenshot / ask_human
    │       │
    │       ▼
    ├─► Tracer.record(step)  ──► trace.jsonl + step-N.png
    │
    └─► [循环直到 action==done 或超过 max_steps]
    ▼
Verifier.verify(eval_case, agent_result)  ──► VerifyResult
    ▼
Reporter.summarize()  ──► eval_summary.md
```

### 3.3 目录结构

```text
web_agent/
├── pyproject.toml          # 依赖声明
├── .env                    # API Key（不提交 git）
├── .env.example            # 环境变量模板
├── README.md               # 项目说明 + Eval 结果
│
├── agent/                  # 核心模块
│   ├── __init__.py
│   ├── agent_controller.py  # C0：编排入口，协调所有子组件
│   ├── planner.py           # C1：WebPlanner，推理 + 行动计划
│   ├── observer.py          # C2：BrowserStateObserver，页面感知
│   ├── action_selector.py   # C3：ActionSelector，Tool Calling
│   ├── executor.py          # C4：PlaywrightExecutor，浏览器执行
│   ├── tracer.py            # C5：TraceLogger，trace + screenshot
│   ├── verifier.py          # C6：Verifier，结果验证 + eval 指标
│   ├── browser_tools.py     # 底层工具函数（被 Executor 调用）
│   └── prompts.py           # Prompt 模板（Planner / Selector 共用）
│
├── eval/                   # 评测
│   ├── cases/              # Eval case 定义（JSON）
│   │   ├── local/          # 10 个本地任务
│   │   └── public/         # 5 个公开网页任务
│   ├── pages/              # 本地测试 HTML 页面
│   │   ├── table_extract.html
│   │   ├── form_fill.html
│   │   ├── tab_nav.html
│   │   └── ...（共 10 个）
│   └── run_eval.py         # 批量运行 eval
│
├── traces/                 # 运行产物（不提交 git）
│   └── run-{id}/
│       ├── trace.jsonl
│       ├── report.json
│       └── step-001.png ...
│
└── tests/                  # 单元测试
    ├── test_browser_tools.py
    └── test_observer.py
```

## 4. 模块接口定义

### 4.1 数据结构（Data Types）

所有模块间传递的核心数据结构，用 Python TypedDict 定义：

```python
# observer.py

class ObserveResult(TypedDict):
    url:                  str
    title:                str
    visible_text_summary: str          # 默认最多 3000 字可见文本
    interactive_elements: list[Element] # 最多 20 条
    screenshot_path:      str
class Element(TypedDict):
    role:     str    # button / link / input / select ...
    name:     str    # 可访问性名称
    selector: str    # CSS selector 或 text= 形式
# agent_controller.py

class LLMAction(TypedDict):
    action:   Literal['click','type','scroll','extract','screenshot','done']
    selector: str | None   # click / type 时使用
    text:     str | None   # type 时的输入内容 / click 时的可见文本
    value:    str | None   # extract 时的 instruction
    reason:   str          # LLM 的决策理由（面试展示用）
class AgentResult(TypedDict):
    task:        str
    success:     bool
    output:      str | dict   # 最终抽取结果
    steps:       int
    fail_reason: str | None
    trace_dir:   str
# verifier.py

class EvalCase(TypedDict):
    id:              str        # e.g. 'L01'
    task:            str
    url:             str
    expected_output: str | dict
    verify_mode:     Literal['exact','contains','llm_judge','json_schema']
class VerifyResult(TypedDict):
    case_id:    str
    success:    bool
    reason:     str
    confidence: float   # 0.0 ~ 1.0
```

### 4.2 BrowserTools 接口（M1）

| **函数签名** | **核心逻辑** | **返回** | **错误处理** |
| --- | --- | --- | --- |
| browser_open(url) | page.goto(url, timeout=15000)；检测登录表单 | {title, url, status} | 超时返回 status='timeout' |
| browser_observe() | 调用 observer.observe(page) | ObserveResult | 页面崩溃返回空结构 |
| browser_click(selector, text) | 优先 selector，降级 page.get_by_text(text) | {success, page_changed} | TimeoutError → success=False |
| browser_type(selector, text) | 安全校验后 locator.fill(text) | {success} | 敏感字段 → 抛 SafetyError |
| browser_extract(instruction) | observe() 获取文本，调用 LLM 按 instruction 抽取 | dict（JSON） | LLM 解析失败 → 返回 raw text |
| browser_scroll(direction) | page.keyboard.press('PageDown/Up') | {success} | 无异常处理 |
| browser_screenshot() | page.screenshot(path=tracer.next_path()) | {path} | 失败时仍记录空路径 |
| ask_human(reason, options) | 打印提示，input() 等待用户输入 | 用户选择字符串 | 无（阻塞等待） |

> **💡 browser_click 降级策略**
>
> browser_click 的降级策略：先尝试 CSS selector，失败后尝试 page.get_by_text()，再失败尝试 page.get_by_role()。三级降级保证点击成功率，同时在 trace 中记录实际使用了哪一级。

### 4.3 Observer 接口（M2）

**核心设计原则：宁可信息少，不让 token 爆。**

```python
async def observe(page: Page) -> ObserveResult:
    # 1. 基础信息
    url   = page.url
    title = await page.title()
    # 2. 可见文本摘要（默认最多 3000 字，去脚本/样式；可由配置覆盖）
    text  = await page.evaluate(EXTRACT_VISIBLE_TEXT_JS)
    summary = text[:config.obs_text_limit]
    # 3. 交互元素（优先级：button > link > input > select）
    elements = await page.evaluate(EXTRACT_ELEMENTS_JS)   # 最多 20 条
    # 4. 截图
    path = tracer.next_screenshot_path()
    await page.screenshot(path=path, full_page=False)
    return ObserveResult(url=url, title=title,
                         visible_text_summary=summary,
                         interactive_elements=elements,
                         screenshot_path=path)
```

> **⚠️ 为什么不传 HTML**
>
> 不传完整 HTML 的原因：一个普通网页 HTML 可达 100k+ token，而 LLM 决策真正需要的信息只有可见文本和可交互元素。结构化摘要默认最多保留 3000 字符，token 量仍取决于语言、文本内容和交互元素数量；它避免完整 HTML 的无界输入，并允许通过 `WEBAGENT_OBS_TEXT_LIMIT` 在页面覆盖率与延迟、成本间调整。

### 4.4 AgentController 接口（C0）

```python
class AgentController:
    def __init__(self, config: AgentConfig):
        self.max_steps     = max_steps
        self.model         = model
        self.history       = []   # 对话历史
        self.fail_count    = 0    # 连续失败计数
        self.MAX_FAIL      = 3    # 连续失败上限
    async def run(self, task: str, url: str) -> AgentResult:
        await browser_open(url)
        self.history = [{'role':'user','content': SYSTEM_PROMPT + task}]
        for step in range(self.max_steps):
            obs    = await browser_observe()          # 观察
            action = await self._decide(obs)          # LLM 决策
            result = await self._execute(action)      # 执行
            tracer.record(step, action, result, obs)  # 记录
            if action['action'] == 'done':
                return AgentResult(success=True, output=result)
            if not result['success']:
                self.fail_count += 1
            if self.fail_count >= self.MAX_FAIL:
                return AgentResult(success=False, fail_reason='consecutive_fail')
        return AgentResult(success=False, fail_reason='max_steps_exceeded')
```

### 4.5 Interface Contract（接口约束）

每个模块都有明确的前置条件、后置条件和不变量，违反时应抛出对应异常：

| **模块** | **前置条件（Pre）** | **后置条件（Post）** | **不变量（Invariant）** |
| --- | --- | --- | --- |
| BrowserStateObserver | page 已加载完成（load event fired） | interactive_elements 数量 ≤ obs_max_elements | screenshot_path 指向实际存在的文件 |
| WebPlanner | task 非空；ObserveResult 字段完整 | 返回非空 plan 字符串 | plan 只描述意图，不含具体 selector |
| ActionSelector | plan 非空；ObserveResult 有效 | 返回合法 LLMAction（action 在枚举内） | 每次只返回一个动作 |
| PlaywrightExecutor | 浏览器实例未崩溃；action 字段合法 | 返回 ToolResult，success 字段必有值 | 不抛出未捕获异常；错误转为 success=False |
| TraceLogger | trace_dir 可写；step 单调递增 | 每步对应一行 jsonl + 一张截图 | 截图丢失时记录 null，不中断流程 |

### 4.6 System Prompt 设计

System Prompt 是 Agent 行为的核心约束，分三层：

**层 1：角色与目标**

你是一个 Web Agent，在浏览器中完成信息查找、页面导航、表单填写和结构化抽取任务。

你只能操作公开网页，不处理登录、支付或个人敏感信息。

**层 2：工具说明（每个工具的调用格式）**

可用工具：click(selector/text) | type(selector, text) | scroll(direction)

extract(instruction) | screenshot() | done(output)

**层 3：输出格式约束**

每次只返回一个 JSON 动作，格式如下，不要输出任何其他内容：

```text
{
  "action":   "click" | "type" | "scroll" | "extract" | "screenshot" | "done",
  "selector": "CSS selector 或 null",
  "text":     "可见文本 或 输入内容 或 null",
  "value":    "extract 指令 或 done 输出 或 null",
  "reason":   "简述为什么选择这个动作"
}
```

> **💡 reason 字段的价值**
>
> reason 字段看似冗余，实际是面试亮点：它让 LLM 输出决策链，方便 trace 复盘。面试时可以展示「我通过 reason 字段实现了轻量的 Chain-of-Thought」。

## 5. Trace 与 Report 格式规范

### 5.1 trace.jsonl（每步一行）

```jsonc
{
  "run_id":     "run-20241201-143022",
  "step":       3,
  "timestamp":  "2024-12-01T14:30:25.123Z",
  "url":        "https://example.com/docs",
  "action":     "click",
  "selector":   "text=Quickstart",
  "selector_level": "text",        // css | text | role（降级记录）
  "success":    true,
  "page_changed": true,
  "reason":     "需要进入 Quickstart 页面找安装命令",
  "screenshot": "traces/run-20241201-143022/step-003.png",
  "duration_ms": 842
}
```

### 5.2 report.json（任务汇总）

```json
{
  "run_id":      "run-20241201-143022",
  "task_id":     "L03",
  "task":        "点击第二个 Tab 并读取标题",
  "url":         "http://localhost:8080/tab_nav.html",
  "success":     true,
  "output":      "Features",
  "steps":       4,
  "duration_s":  12.3,
  "fail_reason": null,
  "trace_file":  "traces/run-20241201-143022/trace.jsonl",
  "last_screenshot": "traces/run-20241201-143022/step-004.png"
}
```

### 5.3 eval_summary.md（指标汇总）

```markdown
# Eval Summary — 2024-12-01

| 指标                    | 本地任务 | 公开网页 |
|------------------------|---------|---------|
| task_success_rate       |  8/10   |  3/5    |
| step_success_rate       |  87%    |  79%    |
| avg_steps               |  5.2    |  7.8    |
| recovery_rate           |  2/3    |  1/2    |
| unsafe_action_block_rate|  2/2    |  0/0    |
| evidence_completeness   | 10/10   |  5/5    |
```

## 6. Eval 执行方案

### 6.1 Eval Case 格式（JSON）

```json
{
  "id":          "L07",
  "type":        "local",
  "task_type":   "结构化抽取",
  "task":        "从表格抽取前 3 行数据，输出 JSON",
  "url":         "http://localhost:8080/table_extract.html",
  "expected_output": [{"name":"Alice","score":95},
                      {"name":"Bob","score":87},
                      {"name":"Carol","score":92}],
  "verify_mode": "json_schema",
  "difficulty":  "high"
}
```

### 6.2 Verifier 判断策略

| **verify_mode** | **适用场景** | **实现方式** |
| --- | --- | --- |
| exact | 版本号、命令等精确字符串 | output.strip() == expected |
| contains | 输出包含关键词即可 | expected in output |
| json_schema | 结构化抽取，验证字段和类型 | jsonschema.validate(output, schema) |
| llm_judge | 语义等价，难以精确匹配 | 调用 LLM 对比，返回 {success, reason, confidence} |

### 6.3 本地 HTML 测试页面清单

| **文件名** | **对应 Eval Case** | **页面内容设计** |
| --- | --- | --- |
| text_find.html | L01, L02 | 含版本号标签 + Install 代码块 |
| tab_nav.html | L03 | 3 个 Tab，点击切换，内容各异 |
| accordion.html | L04 | 4 个折叠项，第三项含特定文本 |
| form_fill.html | L05, L06 | 姓名/城市输入框 + 下拉框 + Submit 按钮（不提交真实数据） |
| table_extract.html | L07 | 5 行数据表格，固定内容 |
| links_page.html | L08 | 10 个链接，文本和 href 固定 |
| disabled_btn.html | L09 | 一个 disabled 按钮 + 一个正常按钮 |
| redirect.html | L10 | 点击后跳转到新页面，目标内容在跳转后页面 |

## 7. 安全实现方案

### 7.1 敏感字段拦截

```python
SENSITIVE_PATTERNS = [
    r'password', r'passwd', r'pwd',
    r'credit.?card', r'card.?number', r'cvv',
    r'id.?number', r'national.?id', r'ssn',
    r'bank.?account', r'routing.?number'
]
def check_sensitive(selector: str) -> bool:
    return any(re.search(p, selector, re.I) for p in SENSITIVE_PATTERNS)
async def browser_type(selector, text):
    if check_sensitive(selector):
        raise SafetyError(f'拒绝输入敏感字段：{selector}')
```

### 7.2 登录检测

```python
LOGIN_SIGNALS = ['input[type=password]', 'form[action*=login]',
                 'button:has-text("登录")', 'button:has-text("Sign in")']
async def detect_login_page(page) -> bool:
    for signal in LOGIN_SIGNALS:
        if await page.locator(signal).count() > 0:
            return True
    return False
```

## 8. 异常规范（Exception Specification）

统一异常类型和处理策略，避免错误处理逻辑分散在各模块：

### 8.1 自定义异常层级

```python
class WebAgentError(Exception):          # 所有异常的基类
    pass
class SafetyError(WebAgentError):         # 安全拦截（不可绕过）
    pass                                   # 触发：敏感字段、登录检测
class BrowserError(WebAgentError):        # 浏览器操作失败
    pass                                   # 触发：超时、元素不存在、页面崩溃
class LLMError(WebAgentError):            # LLM 调用或解析失败
    pass                                   # 触发：API 超时、JSON 解析失败
class EvalError(WebAgentError):           # Eval 配置错误
    pass                                   # 触发：case 格式错误、URL 无法访问
```

### 8.2 处理策略

| **异常类型** | **抛出位置** | **处理方式** | **Trace 记录** |
| --- | --- | --- | --- |
| SafetyError | browser_type browser_open | 立即终止，ask_human | 记录 fail_reason='safety_blocked' |
| BrowserError | PlaywrightExecutor | success=False，fail_count+1 | 记录 error_type + error_msg |
| LLMError | WebPlanner ActionSelector | Retry 最多 3 次（指数退避） | 记录 retry_count + 最终结果 |
| EvalError | run_eval.py | 跳过该 case，记录 skip | 在 eval_summary 中标注 skipped |

## 9. 配置说明（Configuration）

所有可配置项集中在 AgentConfig 和环境变量中，代码内不出现魔法数字：

### 9.1 AgentConfig（代码配置）

```python
@dataclass
class AgentConfig:
    model:            str   = 'claude-sonnet-4-6'  # LLM 模型
    max_steps:        int   = 15                   # 单任务最大步数
    max_fail:         int   = 3                    # 连续失败上限
    step_delay:       float = 0.5                  # 步间延迟（秒）
    obs_max_elements: int   = 20                   # Observer 最多元素数
    obs_text_limit:   int   = 3000                 # 可见文本截断字数
    llm_timeout:      int   = 60                   # LLM 调用超时（秒）
    browser_timeout:  int   = 15000                # 浏览器操作超时（ms）
    llm_retry:        int   = 3                    # LLM 失败重试次数
    trace_dir:        str   = 'traces'             # Trace 输出目录
```

### 9.2 环境变量（.env）

```bash
# .env.example

ANTHROPIC_API_KEY=<configure-outside-repository>    # 必填
WEBAGENT_MODEL=claude-sonnet-4-6       # 可选，覆盖 AgentConfig.model
WEBAGENT_OBS_TEXT_LIMIT=3000           # 可选，覆盖可见文本摘要字符上限
WEBAGENT_MAX_STEPS=15            # 可选，覆盖 AgentConfig.max_steps
LOCAL_SERVER_PORT=8080          # 本地测试 HTML 服务端口
```

## 10. Prompt 文件组织（Prompt Organization）

prompts.py 集中管理所有 Prompt 模板，按调用方分区，不在业务代码里写 Prompt 字符串：

| **常量名** | **调用方** | **职责** |
| --- | --- | --- |
| PLANNER_SYSTEM | WebPlanner | 定义 Planner 角色：分析任务目标，输出行动计划，不输出具体 selector |
| PLANNER_USER_TMPL | WebPlanner | 模板：task + ObserveResult → 请输出下一步计划 |
| SELECTOR_SYSTEM | ActionSelector | 定义 Selector 角色：基于计划选择工具，输出合法 JSON 动作 |
| SELECTOR_TOOLS | ActionSelector | Tool Calling 的工具定义列表（Anthropic tools 格式） |
| EXTRACTOR_SYSTEM | browser_extract | 定义抽取角色：按 instruction 从页面文本抽取结构化 JSON |
| JUDGE_SYSTEM | Verifier | 定义 Judge 角色：对比预期与实际输出，返回 {success, reason, confidence} |

> **💡 为什么 Planner 和 Selector 用不同 Prompt**
>
> Planner 和 ActionSelector 使用不同 System Prompt 的原因：Planner 输出自然语言计划，风格宽松；Selector 需要严格的 Tool Calling 格式约束，混在一起会导致格式不稳定。

## 11. 日志规范（Logging Convention）

### 11.1 Log vs Trace 的区别

|  | **Trace（trace.jsonl）** | **Log（终端 rich 输出）** |
| --- | --- | --- |
| 目的 | 持久化每步执行记录，用于复盘和 eval | 实时观察运行状态，调试用 |
| 格式 | 结构化 JSONL，机器可读 | 人类可读彩色文本 |
| 写入时机 | 每步执行后强制写入 | 按 log level 过滤输出 |
| 包含内容 | step、action、result、reason、screenshot、duration | INFO：步骤摘要；DEBUG：完整 action JSON；WARNING：失败信息 |

### 11.2 日志级别约定

- INFO：每步开始（Step N: action=click）+ 任务完成/失败
- DEBUG：完整 LLMAction JSON + ObserveResult 摘要（默认关闭）
- WARNING：单步失败、LLM 重试、selector 降级
- ERROR：SafetyError、不可恢复的 BrowserError
- 不使用 CRITICAL，SafetyError 终止前记录 ERROR 即可

## 12. 开发里程碑

| **M** | **名称** | **交付内容** | **验收标准** |
| --- | --- | --- | --- |
| **M1** | 工具封装 | browser_tools.py（8 个工具）+ observer.py + tracer.py + 8 个本地测试 HTML 页面 | 单工具手动测试通过；trace 文件生成正确 |
| **M2** | 本地 Eval | agent_controller.py + verifier.py + 10 个 eval case JSON + run_eval.py 批量运行脚本 | 10 个本地任务成功率 ≥ 70%；eval_summary.md 自动生成 |
| **M3** | 公开网页 | 5 个公开网页 eval case + 错误处理优化 （超时、跳转、元素消失） | 5 个公开任务成功率 ≥ 60%；trace 含 URL 来源 |
| **M4** | 多模态对比 | 截图传入 Vision 模型的观察分支 + 消融实验脚本 + DOM-only vs DOM+Vision 对比报告 | 两种模式各跑 10 个 case；报告含成功率对比 |

### 12.1 M1 详细任务拆解

1. 创建项目结构，初始化 uv 环境，安装依赖
2. 实现 tracer.py：run_id 生成、路径管理、jsonl 写入
3. 实现 observer.py：可见文本提取 JS、元素提取 JS、截图
4. 实现 browser_tools.py：browser_open、browser_observe、browser_screenshot
5. 实现 browser_click（三级降级）、browser_type（安全校验）、browser_scroll
6. 实现 browser_extract（observe + LLM 抽取）
7. 实现 ask_human（终端 input 阻塞）
8. 生成 8 个本地测试 HTML 页面
9. 手动测试：对每个工具跑 1 个真实页面，验证输出格式

## 13. 面试可讲点索引

以下是本项目面试中最容易被追问的技术话题及建议回答方向：

| **面试问题** | **回答要点（基于本技术方案）** |
| --- | --- |
| 为什么不用 LangChain？ | 自写 Loop 让架构透明；面试可以完整讲清楚每一步；没有黑盒；代码量可控，容易维护 |
| 观察层为什么不传 HTML？ | 完整 HTML 可达 100k+ token，成本高延迟大；结构化摘要默认最多 3000 字符，token 量随内容变化；LLM 不需要 CSS/script，只需可见文本和交互元素，并可用 `WEBAGENT_OBS_TEXT_LIMIT` 调整取舍 |
| Selector 失效怎么处理？ | 三级降级：CSS selector → get_by_text() → get_by_role()；trace 记录使用了哪一级；降级本身是面试话题 |
| 怎么判断任务成功？ | 四种 verify_mode：精确匹配 / 包含匹配 / JSON schema 验证 / LLM-as-Judge；不同任务用不同策略，权衡准确性和成本 |
| Trace 有什么用？ | 每步记录 action、reason、screenshot；失败时可逐步回放；reason 字段实现轻量 CoT；面试可展示具体失败案例 |
| 多模态对比实验怎么做？ | 控制变量：相同 task + 相同页面，仅改变观察输入（纯文本 vs 文本+截图）；统计两组成功率差异；形成消融实验报告 |

Tech Spec v2.0 · Web Agent 浏览器任务自动化与评测 · 基于 PRD v1.0
