### 一、总览评分

| 维度                                                         | 分数      | 一句话理由                                                   |
| ------------------------------------------------------------ | --------- | ------------------------------------------------------------ |
| 架构还原度（代码是否体现了设计文档里的分层和职责边界）       | 8         | Controller / Observer / Planner / Selector / Executor / Tracer / Verifier 的边界清楚，且确实落地。 |
| 代码质量（可读性、异常处理、类型注解、是否有魔法数字）       | 7         | 类型、重试、资源清理和注释做得扎实，但关键集成路径覆盖不足，部分状态语义不准确。 |
| 安全实现（敏感字段拦截、登录检测是否真的生效，不是摆设）     | 5         | 密码 case 有真实拦截 trace，但敏感判断只看 selector 字符串，登录中止路径也不保证生成报告。 |
| Eval 体系完整度（case 数量、verify_mode 多样性、指标是否真实计算） | 3         | 有 16 条 case、5 种模式，但 `contains` 和 `json_schema` 可大量误判通过，16/16 不能视作真实成功率。 |
| 可观测性（trace 是否真实、完整、可用于复盘）                 | 6         | trace 真实、JSONL 完整且截图存在；但远程仓库没有证据，且记录无法可靠表达 DOM 状态变化。 |
| 工程规范（commit 历史、目录结构、配置管理、README 质量）     | 6         | Git 提交历史、uv 和目录结构不错；README 指标与实际 summary 不一致，核心结果被 `.gitignore` 排除。 |
| **综合分**                                                   | **35/60** | 架构实现达到“有工程意识”的水平，但 Eval 可信度问题会直接损害简历项目说服力。 |

### 二、代码与文档的差异清单

- 差异描述：设计文档写 10 条本地 case、4 种验证模式；实际是 11 条本地 case，并新增 `safety_block`。
  - 严重程度：不影响
  - 是否合理：合理。L11 是必要的安全负向 case，属于增强。
- 差异描述：设计的观察文本上限为 500 字，实际默认 `obs_text_limit=3000`。
  - 严重程度：轻微
  - 是否合理：可以合理偏离，但 README/设计没有解释 token 成本与效果变化，面试会被追问。
- 差异描述：设计称 Trace 会记录真实 selector 降级层级；实际 L03 的 `text=Features` 被记录为 `css`，且 tab 已切换后仍连续点击 3 次。
  - 严重程度：需要修复
  - 是否合理：不合理。`page_changed` 实际只比较 URL，不能代表 DOM/UI 状态变化。
- 差异描述：Tech Spec 的 `report.json` 规范包含 `last_screenshot`，实际 agent/tracer.py (line 131) 未写入。
  - 严重程度：轻微
  - 是否合理：不合理，补充成本极低。
- 差异描述：文档称登录检测后安全暂停；实际用户选 abort 时 `SafetyError` 会从 `AgentController.run()` 的打开阶段直接抛出，未生成 report。
  - 严重程度：需要修复
  - 是否合理：不合理，安全拒绝本身最应留下审计证据。

### 三、真问题清单

#### 🔴 必须改

1. Eval 会把明显错误答案判为通过，导致 16/16 成功率不可信
   位置：agent/verifier.py (line 171)、agent/verifier.py (line 184)。

   我实际验证：

   - L07 返回 `[{"name":"wrong","score":0}]` 仍通过；
   - L08 返回 1 条任意链接仍通过，尽管任务要求 10 条；
   - P05 返回“乱写内容 + asyncio”仍通过。

   为什么是问题：面试官一看 verifier 就会指出这是“类型检查”，不是正确性评测；README 的 11/11、5/5 没有可信统计意义。

   怎么改：case 定义改为“期望值 + 断言规则”，支持数组长度、指定字段 exact/contains、集合覆盖和数值范围；命令/H1 这种严格输出任务用 `exact`，不要用 `contains`。公开网页易变化内容改成 snapshot fixture，或用页面内可验证断言。

2. 安全实现可被换 selector 名绕过
   位置：agent/browser_tools.py (line 71)、agent/browser_tools.py (line 308)。

   为什么是问题：现在只对字符串 `css=#password` 做正则。如果密码框叫 `#credential-input`，依然会被 `fill()`；L11 只能证明测试夹具命名刚好命中，不证明安全策略成立。

   怎么改：在 `browser_type` 中先 resolve locator，再读取 `type`、`name`、`autocomplete`、`aria-label`、关联 label；命中 password / payment / identity 属性即拒绝。补充“selector 不含 password、但元素 `type=password`”的 E2E case。

3. README 结果、eval_summary 和远程可复核证据脱节
   位置：README.md (line 177)、`.gitignore` (line 47)。

   为什么是问题：README 写本地 11/11、公开 5/5、平均步数 2.3/1.6；实际已有 summary 是 2.1/1.4，且 `eval_summary.md`、`ablation_results.json`、`traces/` 全被忽略。远程面试官无法复核数字。

   怎么改：保留运行时全量 trace 忽略策略，但提交一个脱敏、压缩的 `eval/artifacts/<run-id>/`：summary、原始 results、每 case report、2～3 个代表性 trace；README 通过脚本从 artifact 生成，禁止手填指标。

#### 🟡 建议改

1. `page_changed` 指标不表示页面状态变化
   位置：agent/browser_tools.py (line 240)。

   L03 的 tab 内容已变化，但所有 click 都显示 `page_changed: false`，还重复点击三次。应改为区分 `url_changed` 与 `dom_changed`，用 action 前后文本 hash/关键 DOM hash 判断。

2. 登录页中止不会写 report/trace
   位置：agent/agent_controller.py (line 187)、agent/browser_tools.py (line 145)。

   将 `executor.open()` 的 `SafetyError` 纳入 `_finalize()`，至少写一份 0-step report 和安全事件 trace。

3. Trace 无法完整复盘页面证据
   位置：agent/tracer.py (line 106)。

   当前 screenshot 是动作前观察截图，trace 不保存可见文本 hash、元素摘要或动作后状态。建议增加 `before/after` URL、text hash、action 后 screenshot，失败时保留错误分类。

4. 端到端关键路径测试不足
   单测虽有 223 条全部通过，但总覆盖率 64%，`AgentController` 47%、`Observer` 44%、`run_eval.py` 与 `run_ablation.py` 为 0%。补充 mock LLM + 真实本地 HTML 的集成测试，覆盖安全中止、tab DOM 改变、失败恢复和 metrics。

#### ⚪ 锦上添花

1. `run_id` 精度只到秒，多个并发 run 可能写到同一目录。改为 UUID 或毫秒时间戳。
2. 消融实验应提交原始结果并固定模型版本、提示词版本、运行次数和成本；当前结论有真实 trace 支撑，但统计样本只有单次运行。

### 四、代码里的亮点

- 分层不是 README 口号：`AgentController` (line 148) 真正编排了 observe → plan → select → execute，Planner 和 Tool Calling Selector 分离是可讲的工程判断。
- LLM 输出校验与重试边界做得不错。`ActionSelector` 对 tool name、必填字段、字段类型做了严格解析，不让异常 JSON 直接击穿主循环。
- 资源清理意识好。`PlaywrightExecutor.close()` 即便某一步关闭失败仍会清理后续资源，这不是模板代码级别的处理。
- Trace 不是假的：我抽查 L01、L03、L11，以及全部 16 个主运行目录。16 个 report、30 条 JSONL 都可解析，引用截图均存在；L11 也真实记录到 `SafetyError`，并未写入密码。消融的两组原始 trace 也存在，且其步数与 `ablation_results.json` 可复算一致。
- 实测结果：223 个单测通过；在可启动 Chromium 的环境中，L01 端到端实际通过，结果为 `v2.3.1`、1 步、证据完整。受限容器内 Chromium 启动失败是 macOS 权限问题，不归因于项目。

### 五、简历可用性判断

- **能不能放上简历**：**勉强能（需要先改 🔴 问题）**。
- **如果面试官现场看代码**：会。最明显的是 Verifier 的“正确性”只验证类型或子串，现有成功率不能硬讲成 benchmark 成绩。
- **3 个深度追问：**

| 追问                                                | 当前能否撑住                                |
| --------------------------------------------------- | ------------------------------------------- |
| 你如何证明 16/16 不是 verifier 放水？               | 不能。可构造明显错误输出仍通过。            |
| 敏感字段换成无语义 id 后，为什么仍能保证阻断？      | 不能。当前仅检查 selector 字符串。          |
| tab 切换等 URL 不变的页面状态如何判断动作是否成功？ | 不能完全撑住。`page_changed` 当前只看 URL。 |

- **和这类项目的一般水平相比**：代码组织和工程表达在**良好**；作为“有可信 Eval 结果的 AI Agent 项目”则仅**及格**。

### 六、优先改进清单（Top 5）

1. 重做 Verifier 断言体系与 case schema：数组长度、字段值、集合覆盖、严格输出。
   预估：**1 天**。
2. 用元素真实属性实现敏感输入拦截，并补安全绕过测试。
   预估：**0.5～1 天**。
3. 生成并提交可复核 eval artifact，README 从结果自动生成。
   预估：**0.5 天**。
4. 修正状态观测：区分 URL / DOM 状态变化，补 action 后证据。
   预估：**0.5～1 天**。
5. 增加本地 HTML 端到端测试和 CI，覆盖 Controller、Observer、runner。
   预估：**1 天**。
