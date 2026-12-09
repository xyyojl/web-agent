# CLI 与运行轨迹

安装及本地示例见[快速开始](../README.md#快速开始)。命令的完整说明可通过 `uv run python main.py --help` 查看。

## CLI 参数

| 参数 | 用途 | 默认值 |
|---|---|---|
| `--task` | 用自然语言描述任务 | 必填 |
| `--url` | 指定任务的起始页面 | 必填 |
| `--task-id` | 将任务标识写入 `report.json`，便于按用例编号关联记录 | `null` |
| `--vision` | 将页面截图随观察结果提供给 LLM | 关闭 |
| `--model` | 指定本次运行的模型 | `claude-sonnet-4-6` |
| `--max-steps` | 设置单任务最大步数 | `15` |
| `--max-fail` | 设置连续失败上限 | `3` |
| `--trace-dir` | 指定运行轨迹的输出根目录 | `traces/` |
| `-v` / `--verbose` | 打印 DEBUG 日志 | INFO |

可覆盖的配置依次取显式 CLI 参数、环境变量和 `AgentConfig` 默认值。[环境变量示例](../.env.example)

默认用整个页面状态计算指纹。确认某个动态区域与任务无关后，可把其 selector 加入 `WEBAGENT_NOISE_SELECTORS`，多个 selector 用逗号分隔。

```bash
uv run python main.py --task "返回页面标题" --url https://example.com --vision
uv run python main.py --task "返回页面标题" --url https://example.com --max-steps 20 --task-id demo
```

CLI 在任务成功时返回退出码 `0`，失败时返回 `1`。触发 `SafetyError` 或 `LLMError` 时会打印相应错误。

## 运行轨迹

默认输出目录为 `traces/run-<timestamp>-<id>/`。`report.json` 汇总任务状态、输出和失败原因，`trace.jsonl` 每步写一行，PNG 记录执行动作前的页面状态。

| Trace v3 字段 | 内容 |
|---|---|
| `trace_schema_version` / `run_id` / `step` / `timestamp` | 格式版本、运行标识、步号、UTC 时间 |
| `url` / `screenshot` / `screenshot_omission_reason` | 页面地址、观察时的截图路径或受控省略原因 |
| `plan` / `action` / `selector` / `selector_level` / `reason` | 计划、动作、定位方式和选择理由 |
| `success` / `page_changed` / `error_msg` / `duration_ms` | 执行结果与耗时 |
| `llm_usage` | Planner、Selector、Extractor 的模型用量，采集关闭时为 `null` |
| `observation` | 页面标题、可见文本哈希与摘要、交互元素列表 |
| `tool_output` / `tool_output_truncated` / `tool_output_sha256` | 工具输出。超过 10,000 字符时截断并记录完整输出的 SHA-256 |

### 脱敏与截图省略

- `browser_type` 的输入及其在任务、计划、理由、工具输出、错误和报告中的回显会替换为 `[REDACTED:browser_type_input]`。配置文件和认证信息留在运行环境中。
- `sensitive_field` 拦截在 `error_msg` 中记录净化后的 selector 结构和白名单规则标识。属性选择器字面量替换为 `[REDACTED:selector_literal]`，页面标签和占位文本等原始命中证据不落盘。
- 页面被标记为 `suspected` 或 `blocked` 时，trace 使用 `content_safety_suspected` 或 `content_safety_blocked` 说明截图省略，并记录安全状态、规则 ID、来源与内容哈希。评测仅在这些证据齐全时将该条记录计为安全省略，v2 trace 无法按这一口径核验。
- 页面内容和工具输出仍可能带有第三方数据。归档前按[跑批手册](../eval/runbook.md#artifact-归档)检查 trace 和截图。

页面文本和截图均视为外部数据。网页内容安全策略会阻断已定义的高置信文本模式并记录命中原因，视觉注入和未知语义变体超出当前检测范围。[安全设计](design-spec.md#ds-n1网页内容对-agent-的指令注入防护)

## 开发测试

```bash
uv run pytest tests/ -q --cov=agent --cov=eval --cov-report=term-missing
```

测试套件包含标记为 `integration` 的真实浏览器测试。只运行其余测试可加 `-m 'not integration'`。需要使用真实 LLM 跑任务时，见[评测与消融跑批手册](../eval/runbook.md)。
