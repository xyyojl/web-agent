# 评审输入文档基线

本目录保存 Web Agent 的受版本控制评审输入，而非运行时产物。

- 制定基线 commit：`0d8a3c8fe23517f6409e8423b54b6d848dd5c7b0`
- 基线用途：二轮复核以前述冻结点为代码、设计与实现基线。
- 更新原因：已完成安全修复、评测 artifact 更新，并修订 `design-spec.md` 中
  report case-ID 校验的发布前 CI 边界。
- 首轮文档首次纳入版本控制时的历史基线：
  `85ff3095f8dff448ac50c0bb58c0951f0d0b514b`。
- 受控输入：`prd.md`、`tech-spec.md`、`arch-design.md`、`design-spec.md`、
  `task-breakdown.md`，以及 `review/review-report-round-1.md` 与 `review/` 下的
  审计记录。

## 版本控制边界

- 仅提交 Markdown 规格、设计、评审与审计记录。
- 不提交 `.env`、真实 token、私钥、cookie、真实运行 trace、截图、report、
  results、summary 或 artifact 文件。
- `ANTHROPIC_API_KEY=<configure-outside-repository>` 一类不含真实值的配置占位符
  可以保留。
- 评测与消融的可复核归档仅能位于受控的 `eval/artifacts/` 流程；不得复制到
  本目录。

新增评审输入时，必须同步更新本文件的受控输入清单；若规格修订基于新的代码
基线，必须记录新的可达 commit 与修订原因。
