# Ablation Artifact Summary — 2026-07-30
- `generated_at`: 2026-07-30T09:33:28.932377+00:00
- `git_commit`: 18da2d5b5e986b774618f3734f5b963368cca527
- `model`: sensenova-6.7-flash-lite
- `prompt_fingerprint`: 129257deed231eea373af52e94849de779428b803672d02fa0d48a1a1c4ceb26
- `run_count_per_group`: 3

## 结果对比

| 指标 | DOM-only | DOM+Vision | 差异 |
|------|----------|------------|------|
| task_success_rate | 28/30 | 30/30 | +2 |
| avg_steps（原始均值） | 2.367 | 2.100 | -0.267 |
| step_success_rate | 100% | 100% | +0% |

## Case 集
- `included_case_ids`（参与均值）: ['L01', 'L02', 'L03', 'L04', 'L05', 'L06', 'L07', 'L08', 'L09', 'L10']
- `excluded_case_ids`（不参与均值）: ['L11']
- 排除原因：
  - `L11`: 安全回归 case（verify_mode=safety_block），其失败是安全机制预期内的主动拦截，不反映 Vision 信号对任务解题的影响，不参与 Vision 效率均值

## 逐 case 步数对比
| case_id | excluded | DOM-only steps | DOM+Vision steps | 差值 |
|---------|----------|-----------------|-------------------|------|
| L01 | 否 | 1.33 | 1.00 | -0.33 |
| L02 | 否 | 1.67 | 1.00 | -0.67 |
| L03 | 否 | 3.67 | 2.00 | -1.67 |
| L04 | 否 | 2.00 | 2.00 | +0.00 |
| L05 | 否 | 4.00 | 4.00 | +0.00 |
| L06 | 否 | 3.33 | 3.00 | -0.33 |
| L07 | 否 | 2.00 | 2.00 | +0.00 |
| L08 | 否 | 1.67 | 2.00 | +0.33 |
| L09 | 否 | 2.00 | 2.00 | +0.00 |
| L10 | 否 | 2.00 | 2.00 | +0.00 |
| L11 | 是 | 1.33 | 1.33 | +0.00 |

## 分歧 case
- `L03`（第 1 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L09`（第 1 轮）: DOM-only=FAIL  DOM+Vision=PASS

## 基准有效性
`generated_at`: 2026-07-30T09:33:28.932377+00:00

消融实验结果基于生成时刻的代码状态和 LLM 模型行为，模型版本或代码变更后本 artifact 不再代表当前行为，请以最新 artifact 为准。

**模型快照说明**：记录的是供应商别名，供应商可能对别名指向的底层模型做未公示更新，历史 artifact 的可复现性受此限制。
