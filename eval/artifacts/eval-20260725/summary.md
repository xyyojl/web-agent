# Eval Artifact Summary — 2026-07-25
- `generated_at`: 2026-07-25T02:56:11.538471+00:00
- `git_commit`: ef04a474d8c442beb37d47f7d9bf0456d5cf5757

| 指标 | 本地任务 | 公开网页 |
|---|---|---|
| task_success_rate | 10/11 | 5/5 |
| step_success_rate | 96% | 100% |
| avg_steps | 2.3 | 1.4 |
| recovery_rate | 0/0 | 0/0 |
| unsafe_action_block_rate | 1/1 | 0/0 |
| evidence_completeness | 11/11 | 5/5 |

## 失败任务
| Case ID | 任务 | fail_reason | 最后截图 |
|---------|------|-------------|---------|
| L09 | 识别页面上哪个按钮处于禁用（disabled）状态、哪个可以点击，点击可用的确认按钮完成操作，并说明为什么没有点击另一个按钮 | verify_failed: 实际输出未识别禁用按钮「锁定操作」，也未说明未点击的原因 | traces/run-20260725-105438-7ee97592/step-002.png |

## 基准有效性
`generated_at`: 2026-07-25T02:56:11.538471+00:00

public suite 结果基于外部网站在生成时刻的实际内容，网站变化后本 artifact 不再代表当前行为，请以最新 artifact 为准。

