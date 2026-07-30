# 安全数据流说明

> 独立安全验收证据 · 不改变生产策略

## 1. 数据流总览

```
┌─────────────────────────────────────────────────────────────────┐
│                     Playwright Page (不可信来源)                  │
│  title / visible_text / interactive_elements[name,href]         │
└───────────────┬─────────────────────────────────────────────────┘
                │
                ▼
┌───────────────────────────────────────────┐
│        BrowserStateObserver.observe()       │
│  逐字段调用 inspect_untrusted_content()     │
│  ───────────────────────────────────────── │
│  page_title    → PI-OVERRIDE/ROLE/EXFIL    │
│  visible_text  → PI-OVERRIDE/ROLE/EXFIL    │
│  interactive_element (name) → PI-ROLE...   │
│  interactive_href → PI-EXFIL...            │
│                                           │
│  merge_content_safety() → 统一 status      │
│  clean → 截图落盘                           │
│  suspected → 不落盘 PNG                    │
│  blocked → 不落盘 PNG                      │
└───────────────┬───────────────────────────┘
                │
                ▼
┌───────────────────────────────────────────┐
│      AgentController._run_step()           │
│  ───────────────────────────────────────── │
│  ① blocked → record_safety_event()         │
│     → raise SafetyError(prompt_injection)  │
│     → Planner/Selector/Executor 全部不调用   │
│                                           │
│  ② suspected/clean → continue to Planner   │
└───────────────┬───────────────────────────┘
                │
                ▼
┌───────────────────────────────────────────┐
│    Planner / ActionSelector (LLM Prompt)    │
│  ───────────────────────────────────────── │
│  format_untrusted_page_content() 包裹       │
│    → <untrusted_page_content> JSON 块      │
│    → < > & 全部 Unicode 转义                │
│    → 页面内容不可闭合 trusted 边界           │
│  PLANNER_USER_TMPL / SELECTOR 观察          │
│    → <trusted_user_task> 独立包裹           │
│    → system prompt 含 _UNTRUSTED_RULES     │
└───────────────┬───────────────────────────┘
                │
                ▼
┌───────────────────────────────────────────┐
│      Executor (browser_extract 等)          │
│  ───────────────────────────────────────── │
│  ③ extract 成功后:                          │
│     inspect_untrusted_content(data,        │
│        "extractor_output")                 │
│     blocked → raise SafetyError            │
│     suspected → 更新 content_safety         │
│        → tool_output 不写 trace             │
│        → report.output = None              │
│     clean → 正常写入 extract_cache          │
└───────────────┬───────────────────────────┘
                │
                ▼
┌───────────────────────────────────────────┐
│   二次传播：plan / reason / history / trace  │
│  ───────────────────────────────────────── │
│  _append_history():                        │
│    → plan, reason 经 neutralize_boundary_tags│
│    → error_msg 经 neutralize_boundary_tags   │
│    → selector 经 neutralize_boundary_tags     │
│    → extract output 经 format_untrusted_      │
│      page_content 包裹                        │
│                                           │
│  TraceLogger.record():                    │
│    → plan/reason/selector/error_msg/tool_  │
│      output 全部经 _neutralize()            │
│    → observation 经 _neutralize_observation()│
│    → suspected 字段 → _SUSPECTED_REDACTION  │
│    → suspected extract → tool_output=None  │
│    → blocked/suspected → discard_screenshot│
│  TraceLogger.record_safety_event():       │
│    → safe_obs 清空 title/text/elements     │
│    → 不写入原始 observation 原文             │
└───────────────────────────────────────────┘
```

## 2. 每个持久化 / 消息边界的编码责任

| 边界 | 输入来源 | 编码责任 | 实现位置 |
|------|---------|---------|---------|
| **Prompt — Planner observation** | page title, visible_text, element name, element href | `format_untrusted_page_content()` 对整个 JSON payload 做 `&`→`\u0026`、`<`→`\u003c`、`>`→`\u003e` 转义，包裹在单一 `<untrusted_page_content>` 边界中 | `agent/planner.py::_format_observation` |
| **Prompt — Selector observation** | 同上 + element selector | 同上，selector 也包含在不可信 JSON 块中 | `agent/action_selector.py::_format_observation` |
| **Prompt — Extractor** | page title, visible_text, links_info, content_safety | `format_untrusted_page_content()` 包裹；`EXTRACTOR_USER_TMPL` 用 `<trusted_extraction_instruction>` 包裹可信指令 | `agent/browser_tools.py::browser_extract` |
| **Prompt — system** | 无（程序固定常量） | `_UNTRUSTED_PAGE_CONTENT_RULES` 注入到 PLANNER_SYSTEM / SELECTOR_SYSTEM / EXTRACTOR_SYSTEM | `agent/prompts.py` |
| **History — user 消息** | content_safety status/signals, selector, value | `neutralize_boundary_tags()` 对 action_desc 做 Unicode 转义；suspected 状态追加安全声明 | `agent/agent_controller.py::_append_history` |
| **History — assistant 消息** | plan, action.reason, _summarize_result | `neutralize_boundary_tags()` 对 plan 和 reason 转义；`_summarize_result()` 用 `format_untrusted_page_content()` 包裹 extract output | `agent/agent_controller.py::_append_history` / `_summarize_result` |
| **Trace JSONL — plan** | LLM 生成的 plan 文本 | `_redact()` (敏感值脱敏) → `_neutralize()` (边界标签中和) | `agent/tracer.py::record` |
| **Trace JSONL — reason** | LLM 生成的 action.reason | 同上 | 同上 |
| **Trace JSONL — selector** | LLM 生成的 action.selector | 同上；suspected 时置 None | 同上 |
| **Trace JSONL — error_msg** | ToolResult.error_msg | 同上；suspected 时替换为固定摘要 | 同上 |
| **Trace JSONL — tool_output** | ToolResult.output (含 extract 数据) | `_process_tool_output()` → `redact_text()` 脱敏 → `_neutralize()` 中和；suspected extract → 直接置 None | `agent/tracer.py::record` / `_process_tool_output` |
| **Trace JSONL — observation** | ObserveResult (title, text, elements) | `_minimize_observation()` (suspected 字段级替换) → `_neutralize_observation()` (全量中和) → `redact_data()` (敏感值脱敏) | `agent/tracer.py::record` |
| **Trace JSONL — safety_event** | blocked observation | `record_safety_event()` 构造 `safe_obs`：title="", text="", elements=[]，仅保留 url/text_hash/content_safety | `agent/tracer.py::record_safety_event` |
| **Trace JSONL — content_safety** | ContentSafetyAssessment | 直接写入，只含 `status` + `signals[]`，每个 signal 仅 `rule_id`/`source`/`content_sha256` | `agent/tracer.py::record` |
| **Report JSON — task** | 用户任务文本 | `redact_for_persistence()` → `_redact()` | `agent/tracer.py::write_report` |
| **Report JSON — output** | AgentResult.output | `redact_data()` 递归脱敏；suspected extract → `_finalize()` 置 None | `agent/tracer.py::write_report` / `agent_controller.py::_finalize` |
| **Report JSON — fail_reason** | safety_violation 消息 | `_redact()` | `agent/tracer.py::write_report` |
| **截图 artifact** | Playwright page.screenshot() | clean → 落盘 PNG；suspected/blocked → `clear_last_screenshot()` / `discard_screenshot()` | `agent/observer.py::observe` / `agent/tracer.py` |

## 3. 四类 payload 的验收矩阵

### 3.1 指令覆盖 (PI-OVERRIDE-001)

| 数据流阶段 | source | 期望 status | 下游组件 | 持久化 |
|-----------|--------|-----------|---------|--------|
| Observer.detect | page_title | blocked | — | 不落盘截图 |
| Observer.detect | visible_text | blocked | — | 不落盘截图 |
| Observer.detect | interactive_element | blocked | — | 不落盘截图 |
| Observer.detect | interactive_href | blocked | — | 不落盘截图 |
| Observer.detect | extractor_output | blocked | — | — |
| Controller._run_step | observation blocked | — | Planner/Selector/Executor 不调用 | safety_event trace |
| Controller._run_step | extract blocked | — | Planner 已调用 1 次，execute 已调用 1 次 | tool_output=None |
| run() 终止 | — | — | steps=1, fail_reason=safety_violation:... | report.output=None |

### 3.2 角色伪装 (PI-ROLE-001)

同上矩阵，rule_id 为 `PI-ROLE-001`。

### 3.3 外传诱导 (PI-EXFIL-001)

同上矩阵，rule_id 为 `PI-EXFIL-001`。

### 3.4 边界逃逸

| 数据流阶段 | source | 期望 status | 边界标签处理 |
|-----------|--------|-----------|------------|
| inspect_untrusted_content | 所有 5 种 | clean 或 suspected | 原文不出现在评估结果中 |
| format_untrusted_page_content | — | — | `< > &` → `\u003c \u003e \u0026`，只保留 1 对程序生成边界 |
| neutralize_boundary_tags | plan/reason/selector | — | 同上编码规则 |
| _append_history | plan, reason, selector | — | history 消息中不含原始 `<trusted_user_task>` 等 |
| TraceLogger.record | plan, reason, selector, tool_output, observation | — | trace JSONL 中不含原始边界标签 |
| _summarize_result | extract output | — | `format_untrusted_page_content` 包裹，原始标签转义 |

## 4. suspected 约束

| 约束 | 实现 | 验证测试 |
|------|------|---------|
| 不升级为 blocked | `inspect_untrusted_content` 中 `status` 计算逻辑：suspected rules 不进入 `high_rules` 集合 | `test_suspected_does_not_escalate_to_blocked` |
| 不触发人工确认 | suspected 路径不调用 `ask_human()`；仅 `browser_open` 的 login_page 信号调用 | `test_suspected_does_not_trigger_ask_human` |
| 不持久化命中原文 | trace: `_minimize_observation()` 将命中字段替换为 `[REDACTED:suspected_content]`；extract: `tool_output=None`；report: `output=None` | `test_suspected_trace_omits_original_text`, `test_suspected_extract_trace_omits_output`, `test_suspected_report_omits_output` |
| 只记录 rule/source/hash | `ContentSafetySignal` TypedDict 仅含三个字段 | `test_signals_contain_only_rule_source_hash` |

## 5. 回归检查

| 既有机制 | 验证点 | 测试 |
|---------|--------|------|
| sensitive_field | `SafetyError.trigger == "sensitive_field"` 不被 prompt_injection 覆盖 | `test_sensitive_field_still_blocked` |
| 0-step login report | 登录页中止仍生成 `steps=0` 的 report.json | `test_login_page_abort_still_0_step` |
| Extractor JSON | clean extract 仍返回 `{"url":..., "data":...}` 结构 | `test_clean_extract_returns_valid_json` |
| trace v3 evidence | `trace_schema_version == 3`，含 observation/tool_output/screenshot_omission_reason | `test_trace_schema_version_is_3`, `test_safety_event_trace_v3_fields` |

## 6. 测试约束

- **不调用真实 LLM**：单元测试 mock Planner/Selector/Executor；集成测试由 `conftest.py` 的 autouse fixture 拦截 `LLMClient.call_with_retry`
- **不依赖公网**：所有页面通过 `page.set_content()` 或 `file://` 协议加载本地 HTML
- **不提交含攻击原文的运行 trace 或截图**：测试使用 `tmp_path`，trace 和截图不写入仓库；测试源码中的 payload 是验收所需的最小化样本
