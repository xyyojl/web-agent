# 评审输入文档基线

本目录保存 Web Agent 的受版本控制评审输入，而非运行时产物。

- 制定基线 commit：`fef594dd57a4522f2c4102d835df40504744abed`
- 基线用途：二轮复核以前述冻结点为代码、设计与实现基线。
- 更新原因：已完成安全修复、评测 artifact 更新、`design-spec.md` 中 report
  case-ID 校验的发布前 CI 边界调整、全分支 CI 触发与 artifact 归档治理，以及
  运行配置与 artifact provenance 的文档口径对齐；随后完成敏感字段 trace
  证据脱敏（selector 属性字面量替换为受控占位符、evidence 仅保留白名单规则标识），trace schema 从 v2 升级到 v3（新增 `screenshot_omission_reason`）及对应评测证据完整性判定更新（区分 complete / safety_omitted / incomplete），控制器严格原样输出任务的展示包装剥离，安全修复后刷新 v3 评测与消融 artifact，并同步澄清 trace 审计与截图证据文档；随后对 history 与 trace 中的自由文本字段（plan / reason / error_msg / tool_output / observation 派生文本）实施边界标签中和，防止页面内容伪造控制标签；新增独立的 DS-N1 安全验收测试覆盖与安全数据流审计文档；清理过期的 20260723–20260725 artifact，评测与消融 artifact 刷新至 20260730。
- 首轮文档首次纳入版本控制时的历史基线：
  `85ff3095f8dff448ac50c0bb58c0951f0d0b514b`。
- 受控输入：`prd.md`、`tech-spec.md`、`arch-design.md`、`design-spec.md`、`task-breakdown.md`，以及 `review/review-report-round-1.md` 与 `review/` 下的审计记录。

## 版本控制边界

- 仅提交 Markdown 规格、设计、评审与审计记录。
- 不提交 `.env`、真实 token、私钥、cookie、真实运行 trace、截图、report、
  results、summary 或 artifact 文件。
- `ANTHROPIC_API_KEY=<configure-outside-repository>` 一类不含真实值的配置占位符可以保留。
- 评测与消融的可复核归档仅能位于受控的 `eval/artifacts/` 流程；不得复制到本目录。

新增评审输入时，必须同步更新本文件的受控输入清单；若规格修订基于新的代码
基线，必须记录新的可达 commit 与修订原因。
