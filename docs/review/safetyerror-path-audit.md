# SafetyError 传播路径审计清单

- 来源需求：DS-Y2 [Y2-1]
- 审计范围：`agent/` 与 `eval/`
- 更新规则：新增 `SafetyError` 来源时必须补充本清单与测试。

本清单登记审计范围内全部直接构造并抛出 `SafetyError`（及其子类）的路径，以及它们到 `AgentController.run()` 的收口行为。以如下命令复核来源：

```bash
rg -n 'SafetyError' agent eval
```

机器标记用于 Contract 测试；`source` 是“文件 + 函数”锚点，`branch` 用于人工阅读，`condition` 是该 `raise` 最内层 `if` 条件 AST 指纹的 SHA-256，用于同一函数内多个抛出分支的稳定区分。新增来源时直接新增一行和对应标记。

| ID | 抛出点与触发条件（文件 + 函数/分支锚点） | 传播链 / `AgentController.run()` 是否捕获 | 状态 |
|---|---|---|---|
| `OPEN` | `agent/browser_tools.py :: browser_open() :: login_abort`；检测登录页后人工选择中止，`trigger=login_page`。 | `browser_open()` → `PlaywrightExecutor.open()` → `run()` 打开阶段收口。已捕获。 | 已覆盖 |
| `TYPE-SELECTOR` | `agent/browser_tools.py :: _check_sensitive() :: selector_pattern`；selector 正则命中敏感字段，`trigger=sensitive_field`。 | `browser_type()` → `PlaywrightExecutor.execute()` → `_run_step()` → `run()` 主循环收口。已捕获。 | 已覆盖 |
| `TYPE-ATTR` | `agent/browser_tools.py :: browser_type() :: attribute_check`；元素真实属性命中敏感字段，`trigger=sensitive_field`。 | `browser_type()` → `PlaywrightExecutor.execute()` → `_run_step()` → `run()` 主循环收口。已捕获。 | 已覆盖 |
| `EXTRACT-LINK-INJECTION` | `agent/browser_tools.py :: browser_extract() :: extractor_link_content_safety`；全量链接 text/href 合并后的安全状态被阻断，`trigger=prompt_injection`。 | `browser_extract()` → `PlaywrightExecutor.execute()` → `_run_step()` → `run()` 主循环收口。已捕获。 | 已覆盖 |
| `OBSERVE-INJECTION` | `agent/agent_controller.py :: _run_step() :: observation_content_safety`；观察结果 `content_safety` 被阻断，`trigger=prompt_injection`。 | `_run_step()` → `run()` 主循环收口。已捕获。 | 已覆盖 |
| `EXTRACT-INJECTION` | `agent/agent_controller.py :: _run_step() :: extract_content_safety`；extract 输出安全检查被阻断，`trigger=prompt_injection`。 | `_run_step()` → `run()` 主循环收口。已捕获。 | 已覆盖 |

<!-- safetyerror-audit: id=OPEN source=agent/browser_tools.py::browser_open branch=login_abort condition=bb3b25a203fe9de85f9f2447dbc35ec9280c80eefb264e49d0b933f9fccf4f13 handler=run_open report=generated trace=none status=covered -->
<!-- safetyerror-audit: id=TYPE-SELECTOR source=agent/browser_tools.py::_check_sensitive branch=selector_pattern condition=fa09ac1b46197565324b07dbca018001275cb4f4f6e8414bc813ea2ba4d8f943 handler=run_step report=generated trace=step_recorded status=covered -->
<!-- safetyerror-audit: id=TYPE-ATTR source=agent/browser_tools.py::browser_type branch=attribute_check condition=67a72dd0c88b01164448123617e76364c2c385544baae03378df9f772d17e6de handler=run_step report=generated trace=step_recorded status=covered -->
<!-- safetyerror-audit: id=EXTRACT-LINK-INJECTION source=agent/browser_tools.py::browser_extract branch=extractor_link_content_safety condition=6cc474cbea8bc5a416dd60e3c46a09bb011919d629bceeb6b3cb8a93f29f4759 handler=run_step report=generated trace=step_recorded status=covered -->
<!-- safetyerror-audit: id=OBSERVE-INJECTION source=agent/agent_controller.py::_run_step branch=observation_content_safety condition=b5c7749989174ecd441ca99a0b63953e7dd0ab3880783e962605468dc870bc80 handler=run_step report=generated trace=step_recorded status=covered -->
<!-- safetyerror-audit: id=EXTRACT-INJECTION source=agent/agent_controller.py::_run_step branch=extract_content_safety condition=43b286699c9445eea12b583f93a35cc505b3dfcf41b0abccd2d982b631b9e34a handler=run_step report=generated trace=step_recorded status=covered -->

## 穿透点核对

- `agent/executor.py :: PlaywrightExecutor.open()` 对 `SafetyError` 明确重抛，
  由 `OPEN` 的打开阶段收口处理。
- `agent/executor.py :: PlaywrightExecutor.execute()` 对 `SafetyError` 明确重抛，
  由步骤主循环收口处理。
- `agent/browser_tools.py :: browser_observe()` 会重抛 observer 传来的
  `SafetyError`。当前审计范围内没有 observer 直接构造点；未来新增时必须新增
  来源行并验证其收口路径。

## 未覆盖项与后续计划

<!-- safetyerror-audit: scope=DS-N1 status=pending coverage=out_of_scope -->

- DS-N1：`status=pending`，不属于本轮覆盖范围；后续若新增 `SafetyError` 来源或
  跨控制器执行入口，必须重新执行本审计。
- 打开阶段 `trace=none` 是尚未进入步骤观察的生命周期边界，不代表遗漏。若产品
  需要打开前 trace，需单独设计 run-level trace schema 变更。
