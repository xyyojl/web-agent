# 写入路径唯一性审计记录

- 来源需求：DS-R2 [R2-4]
- 审计范围：`agent/` 与 `eval/`，包括 Browser Tools、Selector、Planner、Extractor
- 更新规则：新增 Agent 文本写入路径时，必须先接入与 `browser_type()` 相同的敏感字段检查和敏感值登记，再更新本记录与 Contract 测试。

审计命令：

```bash
rg -n 'fill\(|press_sequentially\(|\.type\(|evaluate\(' agent eval -g '*.py'
```

审计日期以当前工作树为准。以下逐项记录该命令的全部 13 个命中；“实际写入”
指是否会改变浏览器页面状态，不将 Python 配置对象赋值视为页面写入。

| 命中 | 文件 + 函数/上下文 | 调用或文本 | 实际写入 | 审计结论 |
|---|---|---|---|---|
| M01 | `agent/config.py :: AgentConfig.from_env()` 文档注释 | `field.type(raw_value)` | 否 | 仅说明配置转换分支。 |
| M02 | `agent/config.py :: AgentConfig.from_env()` | `field.type(raw_value)` | 否 | Python 配置类型转换，不访问浏览器。 |
| M03 | `agent/browser_tools.py :: _check_sensitive_attributes()` 文档注释 | `fill()` | 否 | 仅声明属性检查不得写入。 |
| M04 | `agent/browser_tools.py :: _check_sensitive_attributes()` 注释 | `fill()` | 否 | 仅说明无匹配元素时的后续行为。 |
| M05 | `agent/browser_tools.py :: _compute_fingerprint()` 注释 | `page.evaluate()` | 否 | 仅描述后续 M06 的同步执行特性。 |
| M06 | `agent/browser_tools.py :: _compute_fingerprint()` | `page.evaluate(_GET_INNER_TEXT_JS, ...)` | 是，非文本且可逆 | 为排除 noise selector，脚本临时修改 `style.display` 并同步恢复；不向表单或内容节点写入用户文本。 |
| M07 | `agent/browser_tools.py :: browser_type()` 注释 | `fill()` | 否 | 说明敏感属性命中后不写入。 |
| M08 | `agent/browser_tools.py :: browser_type()` | `page.locator(selector).fill(text)` | 是，Agent 文本写入 | 唯一入口；先执行 selector 与真实属性敏感字段检查。调用方在执行前登记敏感值，Tracer 也对 type action 做登记。 |
| M09 | `agent/browser_tools.py :: _format_links_info()` | `page.evaluate(_EXTRACT_LINKS_JS)` | 否 | 读取链接 text/href。 |
| M10 | `agent/browser_tools.py :: browser_scroll()` | `page.evaluate("() => window.scrollY")`（前） | 否 | 读取滚动偏移。 |
| M11 | `agent/browser_tools.py :: browser_scroll()` | `page.evaluate("() => window.scrollY")`（后） | 否 | 读取滚动偏移。 |
| M12 | `agent/observer.py :: BrowserStateObserver.observe()` | `page.evaluate(_EXTRACT_TEXT_JS)` | 否 | 读取可见文本。 |
| M13 | `agent/observer.py :: BrowserStateObserver.observe()` | `page.evaluate(_EXTRACT_ELEMENTS_JS, ...)` | 否 | 读取交互元素元数据。 |

`press_sequentially(` 没有命中。`.type(` 的唯一命中是 M01/M02 的 Python
`field.type(...)`，不是 Playwright 文本输入。Selector、Planner、Extractor 代码
没有额外命中；Extractor 仅经 M09 读取页面链接。

## 结论与后续约束

当前 `browser_type()` 是唯一的 Agent 文本写入入口。新增任何文本写入方式
（包括 `fill()`、`press_sequentially()`、Playwright `type()`，或通过
`evaluate()` 对 input/contenteditable/value 的赋值）必须：

1. 在写入前执行与 `browser_type()` 同等的敏感字段检查；
2. 在执行前登记输入值，使 trace、report 与 Eval/Artifact 脱敏边界可复用；
3. 新增本记录的一行和 Contract 测试中的 AST 预期项。

<!-- write-path-audit: source=agent/browser_tools.py::browser_type operation=fill page_write=yes text_write=yes safeguards=sensitive_check,sensitive_registration -->
<!-- write-path-audit: source=agent/browser_tools.py::_compute_fingerprint operation=evaluate page_write=temporary_nontext text_write=no -->
<!-- write-path-audit: source=agent/browser_tools.py::_format_links_info operation=evaluate page_write=no text_write=no -->
<!-- write-path-audit: source=agent/browser_tools.py::browser_scroll operation=evaluate page_write=no text_write=no -->
<!-- write-path-audit: source=agent/observer.py::BrowserStateObserver.observe operation=evaluate page_write=no text_write=no -->
<!-- write-path-audit: source=agent/config.py::AgentConfig.from_env operation=type page_write=no text_write=no -->
