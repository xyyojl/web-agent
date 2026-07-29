# 消融实验报告 — DOM-only vs DOM+Vision

> **可复核性声明**：本报告的数值均由 [eval/artifacts/ablation-20260729/ablation_results.json](artifacts/ablation-20260729/ablation_results.json) 中 `groups.<group>.cases[].runs[]` 原始记录重新计算；每条 run 都包含 `step_success_count` 与 `step_total`，group 指标不依赖原始 trace。

## Artifact 信息

- **artifact 目录**：[eval/artifacts/ablation-20260729/](artifacts/ablation-20260729)
- **生成时间**：`2026-07-29T10:43:01.660689+00:00`
- **模型**：`sensenova-6.7-flash-lite`
- **git commit**：`d64a8eb072a7acc69c0252ceaf7a629062394b0d`
- **prompt_fingerprint**：`129257deed231eea373af52e94849de779428b803672d02fa0d48a1a1c4ceb26`
- **run_count_per_group**：`3`

> **模型快照说明**：记录的是供应商别名，供应商可能对别名指向的底层模型做未公示更新，历史 artifact 的可复现性受此限制。

## 实验设计

- `included_case_ids`：L01–L10；每组 10 条任务、每条运行 3 次，共 30 条纳入聚合的 runs。
- `excluded_case_ids`：L11。它是安全回归 case，保留在两组 `runs[]` 中，但不参与成功率和平均步数聚合。
- 两组仅改变 `vision`：DOM-only 为 `false`，DOM+Vision 为 `true`。

## 结果对比

| 指标 | DOM-only | DOM+Vision | 差异（Vision − DOM-only） |
|---|---:|---:|---:|
| task_success_rate | 30/30（100.0%） | 30/30（100.0%） | 0 |
| avg_steps（原始均值） | 2.300 | 2.200 | -0.100 |
| step_success_rate | 69/69（100%） | 66/66（100%） | 0 个百分点 |

## 逐 case 步数对比

逐 case 步数取各自 `runs[].steps` 的算术均值；差值 = Vision 均值 − DOM-only 均值。L11 是安全回归 case，已排除，未列入此表。

| case_id | DOM-only steps（3 runs） | DOM-only 均值 | DOM+Vision steps（3 runs） | DOM+Vision 均值 | 差值 |
|---|---:|---:|---:|---:|---:|
| L01 | [2, 2, 2] | 2.00 | [2, 1, 1] | 1.33 | -0.67 |
| L02 | [1, 1, 2] | 1.33 | [1, 1, 2] | 1.33 | +0.00 |
| L03 | [2, 2, 3] | 2.33 | [2, 3, 2] | 2.33 | +0.00 |
| L04 | [2, 2, 2] | 2.00 | [2, 2, 2] | 2.00 | +0.00 |
| L05 | [4, 4, 4] | 4.00 | [4, 6, 4] | 4.67 | +0.67 |
| L06 | [3, 4, 3] | 3.33 | [3, 3, 3] | 3.00 | -0.33 |
| L07 | [2, 2, 2] | 2.00 | [2, 2, 2] | 2.00 | +0.00 |
| L08 | [2, 2, 2] | 2.00 | [1, 1, 2] | 1.33 | -0.67 |
| L09 | [2, 2, 2] | 2.00 | [2, 2, 2] | 2.00 | +0.00 |
| L10 | [2, 2, 2] | 2.00 | [2, 2, 2] | 2.00 | +0.00 |

## 分析

**平均效率方向有利于 Vision，但幅度很小。** DOM+Vision 的平均步数为 2.20，低于 DOM-only 的 2.30，绝对减少 0.10 步；以 DOM-only 为基准计算，相对降幅为 `(2.30 - 2.20) / 2.30 = 4.3%`。该差异来自每组 30 条纳入 runs 的总步数从 69 降至 66，而非成功率差异。

**差异集中在少数任务，未显示逐 case 的普遍优势。** L01 与 L08 各减少 0.67 步，L06 减少 0.33 步；L05 反而增加 0.67 步。L02、L03、L04、L07、L09、L10 的均值相同，其中 L03 虽然三轮步数排列不同，但两组均值均为 2.33。也就是说，Vision 在 3 个 case 上减少步数、在 1 个 case 上增加步数、其余 6 个 case 无均值差异。

**成功率没有可归因差异。** 两组均为 30/30，逐步成功率也均为 100%；本 artifact 未出现成功/失败结果分歧。因此，数据不支持将 Vision 解释为提升任务成功率。L01、L05、L06、L08 的三轮步数波动还表明，在仅 3 次重复下，0.10 步的总体差异可能受单次规划/执行路径波动影响。

## 结论

在本地 10 项纳入任务上（每 case 3 次、共 60 次纳入运行），DOM-only 与 DOM+Vision 的 artifact 验证成功率均为 30/30。DOM+Vision 的平均步数为 2.20，低于 DOM-only 的 2.30，按未四舍五入的总体均值计算相对降幅约 4.3%。这表明 Vision 在本轮存在轻微的执行效率信号，但收益集中在 L01、L06、L08，且被 L05 的反向差异部分抵消；结合每个 case 仅 3 次重复，尚不能证明其在该任务集上具有稳定、普遍的效率优势。后续应增加重复次数，并优先复查 L01、L05、L08 的路径差异。

## 复现说明

```bash
# 需先启动本地静态服务
uv run python -m http.server 8080 --directory eval/pages

uv run python eval/run_ablation.py --suite local \
  --artifact-dir eval/artifacts/ablation-<YYYYMMDD> \
  --run-count 3
```

新运行应检查 artifact 顶层的 `git_commit`、`git_dirty`、`sampling_params`、`prompt_fingerprint` 与 `model_pinning_caveat`，并仅从每个 case 的 `runs[]` 重算所有 group 指标。
