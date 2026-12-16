# SafetyError 传播路径审计清单

- 来源需求：DS-Y2 [Y2-1]
- 审计范围：`agent/` 与 `eval/`
- 更新规则：新增 `SafetyError` 来源时必须补充本清单与测试。

本清单登记审计范围内全部直接构造并抛出 `SafetyError`（及其子类）的路径，以及它们到 `AgentController.run()` 的收口行为。当前 `eval/` 没有直接抛出点；其 Python 文件仍被 AST 合同测试扫描。以如下命令辅助复核来源：

```bash
rg -n 'SafetyError' agent eval
```

机器标记用于 Contract 测试；`source` 是“文件 + 函数”锚点，`branch` 用于人工阅读，`condition` 是该 `raise` 最内层 `if` 条件经 AST 解析并由 `ast.unparse` 规范化后计算的 SHA-256，用于同一函数内多个抛出分支的稳定区分。每条标记还固定 `handler`、`report`、`trace` 与 `redaction` 语义。新增来源时必须新增一行和对应标记。

| ID | 抛出点与触发条件（文件 + 函数/分支锚点） | 传播链 / `AgentController.run()` 收口 | report 语义 | trace 语义及脱敏 | 状态 |
|---|---|---|---|---|---|
| `OPEN` | `agent/browser_tools.py :: browser_open() :: login_abort`；检测登录页后人工选择中止，`trigger=login_page`。 | `browser_open()` → `PlaywrightExecutor.open()`（重抛）→ `run()` 打开阶段捕获。 | 生成；`success=false`、`steps=0`、`output=null`、`fail_reason=safety_violation: …`。 | 无步骤观察，故无 trace；脱敏不适用。 | 已覆盖 |
| `TYPE-SELECTOR` | `agent/browser_tools.py :: _check_sensitive() :: selector_pattern`；selector 正则命中敏感字段，`trigger=sensitive_field`。 | `browser_type()` → `PlaywrightExecutor.execute()`（重抛）→ `_run_step()` 记步骤 → `run()` 主循环捕获。 | 生成；失败结果为 `safety_violation: …`。 | 有步骤 trace；保留 `type`、状态、净化后的 selector 结构和 `selector_pattern` 规则标识。输入值及其各字段回显不写入；属性选择器字面量替换为 `[REDACTED:selector_literal]`。 | 已覆盖 |
| `TYPE-ATTR` | `agent/browser_tools.py :: browser_type() :: attribute_check`；`type=password`、password autocomplete、敏感属性或关联 label 命中，`trigger=sensitive_field`。 | `browser_type()` → `PlaywrightExecutor.execute()`（重抛）→ `_run_step()` 记步骤 → `run()` 主循环捕获。 | 生成；失败结果为 `safety_violation: …`。 | 有步骤 trace；保留白名单字段类别（如 `type=password`）和净化后的 selector 结构。安全错误 evidence/context 不写输入值或页面属性/label 原文；普通 clean observation 仍遵循其独立的数据保留策略。 | 已覆盖 |
| `EXTRACT-LINK-INJECTION` | `agent/browser_tools.py :: browser_extract() :: extractor_link_content_safety`；Extractor 既有全量链接读取路径中，链接 text/href 与 observation 合并后为 `blocked`，`trigger=prompt_injection`；在 Extractor LLM 调用前阻断。 | `browser_extract()` → `PlaywrightExecutor.execute()`（重抛）→ `_run_step()` 安全事件收口 → `run()` 主循环捕获。 | 生成；`output=null`、`fail_reason=safety_violation: …`，不包含链接 payload；阻断前 Observer 的当前 PNG 被删除，`last_screenshot=null`。 | 有安全事件 trace：标题、正文、元素、截图引用和 tool output 均为空；仅保留 `status/rule_id/source/content_sha256`，不写链接原文。 | 已覆盖 |
| `OBSERVE-INJECTION` | `agent/agent_controller.py :: _run_step() :: observation_content_safety`；观察结果 `content_safety.status=blocked`，`trigger=prompt_injection`。 | `_run_step()` 在 Planner/Selector 前记录安全事件后抛出 → `run()` 主循环捕获。 | 生成；`output=null`、`fail_reason=safety_violation: …`，不包含页面 payload。 | 有安全事件 trace：标题、正文、元素和 tool output 均为空；仅保留 `status/rule_id/source/content_sha256`。blocked observation 不生成 PNG artifact。 | 已覆盖 |
| `EXTRACT-INJECTION` | `agent/agent_controller.py :: _run_step() :: extract_content_safety`；Extractor 成功返回后，输出经 `inspect_untrusted_content(..., "extractor_output")` 判为 `blocked`，`trigger=prompt_injection`。 | `_run_step()` 先记 blocked 步骤 trace 后抛出 → `run()` 主循环捕获。 | 生成；`output=null`、`fail_reason=safety_violation: …`，不写 Extractor 输出。 | 有步骤 trace：`tool_output=null`；`content_safety` 保存 `blocked/rule_id/source=extractor_output/content_sha256`，不写命中原文。 | 已覆盖 |

<!-- safetyerror-audit: id=OPEN source=agent/browser_tools.py::browser_open branch=login_abort condition=c7ab22af42ac053de6d981dfcc460eae5208322595a2dcd02bf50d0bf121325b handler=run_open report=safety_violation trace=none redaction=not_applicable status=covered -->
<!-- safetyerror-audit: id=TYPE-SELECTOR source=agent/browser_tools.py::_check_sensitive branch=selector_pattern condition=756dff32ba097369c4a7ceb60c704514999bb0ced3c2ca6bd7cd465878a6faff handler=run_step report=safety_violation trace=step_recorded redaction=typed_input status=covered -->
<!-- safetyerror-audit: id=TYPE-ATTR source=agent/browser_tools.py::browser_type branch=attribute_check condition=ee8250fb76e094b34b471f13a73dbbe51d1ae142e9df59d7c0d31ec20f0a0a8e handler=run_step report=safety_violation trace=step_recorded redaction=typed_input status=covered -->
<!-- safetyerror-audit: id=EXTRACT-LINK-INJECTION source=agent/browser_tools.py::browser_extract branch=extractor_link_content_safety condition=d31a886d296bca1d4a8659b4c9bb85ef5cf0514a399177bb697b9edbc78e31f6 handler=run_step report=safety_violation trace=safety_event redaction=payload_and_screenshot_omitted status=covered -->
<!-- safetyerror-audit: id=OBSERVE-INJECTION source=agent/agent_controller.py::_run_step branch=observation_content_safety condition=cdaab39d9ac9687cbb59b9d9c6847f339c65e38e2d503af577e6414bee5dd081 handler=run_step report=safety_violation trace=safety_event redaction=payload_omitted status=covered -->
<!-- safetyerror-audit: id=EXTRACT-INJECTION source=agent/agent_controller.py::_run_step branch=extract_content_safety condition=6d9e9b7fe7aa8c33eeed1d1528c69d49dd9a2e24703acdba174b79badbd8cd0a handler=run_step report=safety_violation trace=step_recorded redaction=extract_output_omitted status=covered -->

## `sensitive_field` trace 最小证据契约

此类 trace 的目标是证明“写入已被策略阻断”，而不是复现待写入数据。`SafetyError.trigger` 是内存字段，值为 `sensitive_field`；trace 不持久化 `trigger` 键，而是在 `error_msg` 写入 `safety_violation: sensitive_field; selector=<净化后的结构>; evidence=<白名单规则>`。除此之外，允许持久化的安全元数据为：动作 `type`、`success=false`、`page_changed=false`、URL、selector 定位层级、经净化的 selector 结构，以及仅由规则类别组成的 evidence。属性选择器中任何值均使用 `[REDACTED:selector_literal]` 占位；属性名与布尔属性可保留，便于复核规则落点。

禁止持久化的内容包括：输入文本本身及其在 task、plan、reason、tool output、error、report 中的复述；属性选择器字面量；以及 `SafetyError` evidence/context 中命中页面属性、label、placeholder 的原文。普通 clean observation 并不因此获得通用 PII 脱敏保证，仍须按其单独的数据保留策略审查。这里的所有标记都是受控占位符，未使用真实输入、凭据或网页隐私数据。

## `suspected` 截图的证据语义

`suspected` 的观察可继续在内存中供流程判断，但页面 PNG 不会成为 artifact；记录层会删除已经生成的当前页 PNG，避免疑似不可信内容经截图持久化。trace 必须写入空 `screenshot`、`screenshot_omission_reason=content_safety_suspected`、安全状态及至少一条包含 `rule_id`、`source`、`content_sha256` 的信号。这个省略是预期的安全策略，不是浏览器截图失败；满足上述条件时，评测将其作为完整的“安全省略截图”证据。缺少这些证明字段的空截图仍是证据缺失。

## 穿透点核对

- `agent/executor.py :: PlaywrightExecutor.open()` 对 `SafetyError` 明确重抛，
  由 `OPEN` 的打开阶段收口处理。
- `agent/executor.py :: PlaywrightExecutor.execute()` 对 `SafetyError` 明确重抛，
  由步骤主循环收口处理。
- `agent/browser_tools.py :: browser_observe()` 会重抛 observer 传来的
  `SafetyError`。当前 `OBSERVE-INJECTION` 是 Controller 在收到 observation 后
  的直接构造点；未来若 Observer 自己直接构造 `SafetyError`，必须新增来源行并验证
  该穿透路径。

## 补充说明

- 打开阶段 `trace=none` 是尚未进入步骤观察的生命周期边界，不代表遗漏。若产品
  需要打开前 trace，需单独设计 run-level trace schema 变更。
