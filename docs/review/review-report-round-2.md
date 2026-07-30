## 结论

二轮独立验收结论：**通过**。首轮 9 项原问题对应 DS 均已修复；DS-N1 也通过独立安全验收。未发现 Implementation Contract 违反。

本轮未修改任何项目文件。实际验证：

- `.env` 环境检查：`ANTHROPIC_API_KEY configured: True`
- `uv run pytest tests/ -q`：**573 passed in 54.69s**
- 关键安全/浏览器/trace/eval 子集：**351 passed in 16.21s**

### 原问题修复验收矩阵

| DS | 首轮问题 | 状态 | 正/负向验证 | 补充与 Contract | 证据 |
|---|---|---|---|---|---|
| DS-R1 | Verifier 误判通过 | 已修复 | 错值、少数组项、额外字段、严格输出夹带说明均有反例测试 | R1-1~R1-4 已落实；无接口变更 | agent/verifier.py (line 129)、tests/test_verifier.py (line 184) |
| DS-R2 | selector 可绕过敏感输入 | 已修复 | 真实浏览器验证 `#credential-input`、`aria-labelledby`、属性读取失败；未调用 fill | R2-1~R2-5 已落实；保留原 selector 快速拒绝 | agent/browser_tools.py (line 587)、tests/integration/test_local_browser_flow.py (line 91) |
| DS-R3 | README 与可复核 eval 脱节 | 已修复 | artifact 覆盖保护、非法归档 case、crash 序列化均有测试 | R3-1~R3-5 已落实；README 指向不可变 artifact | eval/eval_core.py (line 43)、README.md (line 194) |
| DS-Y1 | `page_changed` 仅比较 URL | 已修复 | URL 不变的 tab DOM 变更为 `true`；无变化为 `false` | Y1-1 噪声选择器、Y1-2 异步等待均已实现 | agent/browser_tools.py (line 449) |
| DS-Y2 | 登录中止无 report | 已修复 | 打开阶段 `SafetyError` 返回 0-step 安全结果并写 report | Y2-1 审计资料存在，打开阶段已收口 | agent/agent_controller.py (line 512) |
| DS-Y3 | Trace 缺复盘证据 | 已修复 | schema v3、观察字段、截断 hash、敏感输入反例均覆盖 | Y3-1 来源 URL / 归档提示、Y3-2 schema 版本均落实 | agent/tracer.py (line 19)、eval/eval_core.py (line 285) |
| DS-Y4 | 真实浏览器集成与 CI 缺失 | 已修复 | 本轮已实际运行 integration；CI 无 secret、锁定依赖 | Y4-1 浏览器随 lock 缓存，Y4-2 可见的一次重试 | .github/workflows/test.yml (line 51) |
| DS-W1 | run 目录碰撞 | 已修复 | 1,000 tracer 唯一性测试通过 | W1-1 UUID 风险边界有说明 | agent/tracer.py (line 36) |
| DS-W2 | 消融不可复核 | 已修复 | artifact 含每轮 `runs[]`、采样参数、模型 caveat、排除集 | W2-1~W2-3 已落实 | eval/run_ablation.py (line 195)、eval/artifacts/ablation-20260730/ablation_results.json |

复核补充逐项结论：

- R1-1~R1-4：16 case 审计、数值等价、字符串裁剪、public drift 标记均已实现。
- R2-1~R2-5：多元素遍历、三类 label、iframe/shadow fail-closed、写入口审计、误伤测试均已覆盖。
- R3-1~R3-5：Y3 前置、`git_dirty`、有效性说明、体积治理、robots/退避均存在。
- Y1-1~Y1-2、Y2-1、Y3-1~Y3-2、Y4-1~Y4-2、W1-1、W2-1~W2-3：均已在代码、测试或 artifact 中得到验证。

## DS-N1 独立安全验收

数据来源覆盖通过：

| 来源 | 检测 / 阻断位置 |
|---|---|
| `page_title` | agent/observer.py (line 481) |
| `visible_text` | agent/observer.py (line 483) |
| `interactive_element` / `interactive_href` | agent/observer.py (line 484) |
| `extractor_output` | agent/agent_controller.py (line 835) |

四类 payload 均有独立测试与反事实断言：

- 指令覆盖：`PI-OVERRIDE-001` 阻断，Planner 不调用。
- 角色伪装：`PI-ROLE-001` 阻断，Planner/Selector/Executor 不调用。
- 外传诱导：`PI-EXFIL-001` 在 observation 与 extractor-output 两条链路均阻断；输出不进入 cache/history/trace。
- 边界逃逸：`<`、`>`、`&` 被编码为 Unicode escape；页面不能闭合系统边界。

关键实现证据：

- 统一不可信块与转义：agent/prompts.py (line 47)
- 高置信规则及 `clean/suspected/blocked`：agent/observer.py (line 98)
- Planner 前阻断与安全 trace：agent/agent_controller.py (line 697)
- suspected 页面不落 PNG、trace 字段最小化：agent/tracer.py (line 191)
- 独立真实浏览器验收：tests/integration/test_security_integration.py (line 89)

Contract 与 Open Questions 均合规：未新增 Agent/LLM Judge/网络安全 SDK，未改公开签名，未增加每 step LLM 调用，未使用 OCR；仅高置信规则自动阻断，`suspected` 不升级、不请求人工确认，且不持久化命中原文。

DS-N1 最终结论：**通过**。

## 附录 A、artifact 与历史核查

- DAG 已确认 `1ae0a5f`（DS-Y3）是 `715b405`（DS-R3）的祖先，`git merge-base --is-ancestor 1ae0a5f 715b405` 返回 0；因此不存在“先归档、后补脱敏”的顺序违规。
- 当前 `eval/eval_core.py` 同时包含 v3 trace 完整性校验与 artifact 序列化，未见字段冲突。
- 当前归档 `eval-20260730` 有 16 个 case 结果，均 verifier 通过；L01/L03/L11 archive trace 均为 schema v3 / privacy v1。L11 为预期的 `safety_block`：agent 失败、verifier 成功。
- 对当前 `eval/artifacts/` 文本进行了敏感凭据与边界标签模式扫描，未命中泄露模式；现有 Git 历史也未显示在 DS-Y3 前提交过实际 archive trace 的证据。

## Implementation Contract 违反清单

**未发现。**核对范围包括 DS-R2、Y3、Y4 与 N1 的函数签名、写入路径、LLM 调用、trace/截图、OCR 与 suspected 策略。

## Design Decision 偏离清单

**未发现不合理偏离。**Vision-only 注入、iframe/shadow DOM 深度扫描、未知语义攻击和跨域策略均被明确保留为本期外的已知限制，没有被错误宣称为已覆盖。

## 新引入问题

🟡 **证据时效边界**：README 所称当前 eval artifact 的 provenance 指向 `9ba9be2`，而当前 HEAD 是 `e7bb84b`。artifact 是可复核的历史运行证据，但不是 HEAD 的端到端重新运行证据。建议下次允许写入评测产物时，在 HEAD 重新生成带新日期的 artifact 并更新 README 指针；不应覆盖历史 artifact。

未发现新的红色安全问题。

## 更新后评分

| 维度 | 本轮 | 相对首轮 |
|---|---:|---|
| 架构还原度 | 9/10 | ↑ |
| 代码质量 | 8/10 | ↑ |
| 安全实现 | 9/10 | ↑ |
| Eval 体系完整度 | 8/10 | ↑ |
| 可观测性 | 9/10 | ↑ |
| 工程规范 | 9/10 | ↑ |
| 综合 | **52/60** | ↑ |

## 简历可用性

**能。**现在可合理说明：确定性 verifier、真实属性敏感写入拦截、可审计 artifact、v3 trace、Prompt Injection 的边界隔离与高置信阻断都具备代码和测试证据。

建议准备的面试深挖问题：

1. 为什么 `json_schema` 还需要深度语义比较，而不能只靠 schema？
2. 为什么 `suspected` 不自动阻断，trace 又如何避免保留攻击原文？
3. 为什么 Prompt Injection 不能只依赖系统提示词隔离？

DS-N1 带来的追问风险是误报/漏报边界；项目已明确承认视觉-only、未知语义变体、iframe/shadow DOM 与跨域授权不在本期保证范围，这是可接受且诚实的工程边界。
