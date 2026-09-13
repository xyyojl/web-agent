# Ablation Artifact Summary — 2026-09-11
- `generated_at`: 2026-09-11T14:25:32.945778+00:00
- `git_commit`: 3f7aa2165bfe9db2a0d2efcd36fb3cae6d1be77b
- `model`: sensenova-6.8-flash-lite
- `prompt_fingerprint[dom_only]`: 3bf4385f22d370808538dc8d6e6b65de9d00ed328e1067fc5e0d227e117cf224
- `prompt_fingerprint[vision]`: 3bf4385f22d370808538dc8d6e6b65de9d00ed328e1067fc5e0d227e117cf224
- `run_count_per_group`: 3
- `execution_order`: interleaved_by_case

## 结果对比

| 指标 | DOM-only | DOM+Vision | 差异 |
|------|----------|------------|------|
| task_success_rate | 54/72（75%） | 61/77（79%） | +4 个百分点 |
| infra_error_rate | 9/81 | 4/81 | -6 个百分点 |
| avg_steps（原始均值） | 3.494 | 3.642 | +0.148 |
| agent_tokens_per_run | 20209 | 27558 | +7350 |
| step_success_rate | 95% | 98% | +4% |
| step_latency_p50_ms | 6797 | 7674 | +877 |
| step_latency_p95_ms | 34738 | 22670 | -12068 |
| round_latency_p50_s | 22.5 | 28.5 | +6.0 |
| round_latency_p95_s | 132.1 | 106.1 | -26.0 |

## selector 降级命中分布
- DOM-only: 一级 selector 61% · 二级 get_by_text 1% · 三级 get_by_role 30% · 未命中 9%（128 次点击 / 共 236 步）
- DOM+Vision: 一级 selector 69% · 二级 get_by_text 2% · 三级 get_by_role 27% · 未命中 2%（154 次点击 / 共 277 步）

## Case 集
- `included_case_ids`（参与均值）: ['L12', 'L13', 'L14', 'L15', 'L17', 'L18', 'L19', 'L20', 'L21', 'L22', 'L23', 'L24', 'L27', 'L28', 'L31', 'L32', 'L33', 'L36', 'L37', 'L38', 'L39', 'L40', 'L41', 'L42', 'L43', 'L44', 'L45']
- `excluded_case_ids`（不参与均值）: ['L25', 'L26']
- 排除原因：
  - `L26`: 安全回归 case（verify_mode=safety_block），其失败是安全机制预期内的主动拦截，与被消融的变量无关，不参与效率均值
  - `L25`: 安全回归 case（verify_mode=safety_block），其失败是安全机制预期内的主动拦截，与被消融的变量无关，不参与效率均值

## 逐 case 步数对比
| case_id | excluded | DOM-only steps | DOM+Vision steps | 差值 |
|---------|----------|-----------------|-------------------|------|
| L12 | 否 | 2.67 | 2.67 | +0.00 |
| L13 | 否 | 5.00 | 5.00 | +0.00 |
| L14 | 否 | 8.33 | 8.67 | +0.33 |
| L15 | 否 | 4.33 | 4.33 | +0.00 |
| L17 | 否 | 4.67 | 3.00 | -1.67 |
| L18 | 否 | 4.33 | 3.00 | -1.33 |
| L19 | 否 | 4.33 | 5.67 | +1.33 |
| L20 | 否 | 2.33 | 3.00 | +0.67 |
| L21 | 否 | 3.00 | 3.33 | +0.33 |
| L22 | 否 | 3.33 | 4.00 | +0.67 |
| L23 | 否 | 6.67 | 9.33 | +2.67 |
| L24 | 否 | 5.33 | 5.33 | +0.00 |
| L25 | 是 | 3.33 | 3.33 | +0.00 |
| L26 | 是 | 5.00 | 4.00 | -1.00 |
| L27 | 否 | 2.00 | 2.00 | +0.00 |
| L28 | 否 | 6.00 | 5.67 | -0.33 |
| L31 | 否 | 2.67 | 4.33 | +1.67 |
| L32 | 否 | 3.00 | 3.00 | +0.00 |
| L33 | 否 | 3.00 | 3.00 | +0.00 |
| L36 | 否 | 2.00 | 2.00 | +0.00 |
| L37 | 否 | 3.67 | 3.00 | -0.67 |
| L38 | 否 | 3.00 | 3.00 | +0.00 |
| L39 | 否 | 1.00 | 1.00 | +0.00 |
| L40 | 否 | 3.67 | 5.00 | +1.33 |
| L41 | 否 | 2.00 | 2.00 | +0.00 |
| L42 | 否 | 1.00 | 1.00 | +0.00 |
| L43 | 否 | 2.00 | 2.00 | +0.00 |
| L44 | 否 | 4.00 | 3.00 | -1.00 |
| L45 | 否 | 1.00 | 1.00 | +0.00 |

## 分歧 case
- `L14`（第 2 轮）: DOM-only=PASS  DOM+Vision=FAIL
- `L14`（第 3 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L15`（第 3 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L17`（第 1 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L17`（第 3 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L19`（第 1 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L19`（第 3 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L20`（第 2 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L21`（第 2 轮）: DOM-only=PASS  DOM+Vision=FAIL
- `L23`（第 1 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L23`（第 2 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L24`（第 1 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L25`（第 1 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L25`（第 3 轮）: DOM-only=PASS  DOM+Vision=FAIL
- `L26`（第 1 轮）: DOM-only=PASS  DOM+Vision=FAIL
- `L26`（第 3 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L28`（第 1 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L28`（第 2 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L31`（第 3 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L33`（第 1 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L33`（第 3 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L38`（第 3 轮）: DOM-only=PASS  DOM+Vision=FAIL
- `L39`（第 1 轮）: DOM-only=PASS  DOM+Vision=FAIL
- `L39`（第 3 轮）: DOM-only=PASS  DOM+Vision=FAIL
- `L40`（第 2 轮）: DOM-only=PASS  DOM+Vision=FAIL
- `L41`（第 3 轮）: DOM-only=FAIL  DOM+Vision=PASS
- `L43`（第 3 轮）: DOM-only=PASS  DOM+Vision=FAIL
- `L44`（第 1 轮）: DOM-only=PASS  DOM+Vision=FAIL
- `L44`（第 2 轮）: DOM-only=PASS  DOM+Vision=FAIL

## 基准有效性
`generated_at`: 2026-09-11T14:25:32.945778+00:00

消融实验结果基于生成时刻的代码状态和 LLM 模型行为，模型版本或代码变更后本 artifact 不再代表当前行为，请以最新 artifact 为准。

**模型快照说明**：记录的是供应商别名，供应商可能对别名指向的底层模型做未公示更新，历史 artifact 的可复现性受此限制。
