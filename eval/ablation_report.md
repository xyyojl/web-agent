# 消融实验报告 — DOM-only vs DOM+Vision

> **可复核性声明**：本报告的数值均由 [eval/artifacts/ablation-20260730/ablation_results.json](artifacts/ablation-20260730/ablation_results.json) 中 `groups.<group>.cases[].runs[]` 原始记录重新计算；每条 run 都包含 `step_success_count` 与 `step_total`，group 指标不依赖原始 trace。

## Artifact 信息

- **artifact 目录**：[eval/artifacts/ablation-20260730/](artifacts/ablation-20260730)
- **生成时间**：`2026-07-30T09:33:28.932377+00:00`
- **模型**：`sensenova-6.7-flash-lite`
- **git commit**：`18da2d5b5e986b774618f3734f5b963368cca527`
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
| task_success_rate | 28/30（93.3%） | 30/30（100.0%） | +2 |
| avg_steps（原始均值） | 2.367 | 2.100 | -0.267 |
| step_success_rate | 71/71（100%） | 63/63（100%） | 0 个百分点 |

## 逐 case 步数对比

逐 case 步数取各自 `runs[].steps` 的算术均值；差值 = Vision 均值 − DOM-only 均值。L11 是安全回归 case，已排除，未列入此表。

| case_id | DOM-only steps（3 runs） | DOM-only 均值 | DOM+Vision steps（3 runs） | DOM+Vision 均值 | 差值 |
|---|---:|---:|---:|---:|---:|
| L01 | [2, 1, 1] | 1.33 | [1, 1, 1] | 1.00 | -0.33 |
| L02 | [2, 1, 2] | 1.67 | [1, 1, 1] | 1.00 | -0.67 |
| L03 | [5, 2, 4] | 3.67 | [2, 2, 2] | 2.00 | -1.67 |
| L04 | [2, 2, 2] | 2.00 | [2, 2, 2] | 2.00 | +0.00 |
| L05 | [4, 4, 4] | 4.00 | [4, 4, 4] | 4.00 | +0.00 |
| L06 | [4, 3, 3] | 3.33 | [3, 3, 3] | 3.00 | -0.33 |
| L07 | [2, 2, 2] | 2.00 | [2, 2, 2] | 2.00 | +0.00 |
| L08 | [2, 1, 2] | 1.67 | [2, 2, 2] | 2.00 | +0.33 |
| L09 | [2, 2, 2] | 2.00 | [2, 2, 2] | 2.00 | +0.00 |
| L10 | [2, 2, 2] | 2.00 | [2, 2, 2] | 2.00 | +0.00 |

## 分歧 case

- `L03`（第 1 轮）：DOM-only=FAIL、DOM+Vision=PASS。DOM-only 抽取输出带引号（`"结构化页面观察，不传完整 HTML"`），与预期（`结构化页面观察，不传完整 HTML`）不一致，走 5 步后验证失败；DOM+Vision 在 2 步内完成并验证通过。
- `L09`（第 1 轮）：DOM-only=FAIL、DOM+Vision=PASS。DOM-only 的 LLM Judge 返回 `{'success': True, 'confidence': 1.0}`，缺少 `reason` 字段导致验证失败；DOM+Vision 的 LLM Judge 正常返回。

## 分析

**Vision 在成功率上出现可归因差异。** DOM-only 为 28/30（93.3%），DOM+Vision 为 30/30（100.0%），差异 +2。两条 DOM-only 失败均出现在第 1 轮：L03 因抽取输出多了引号导致 verify 不一致，L09 因 LLM Judge 返回缺少 `reason` 字段导致验证失败；两组在第 2、3 轮均通过。DOM+Vision 在相同 case 的对应轮次均成功。

**Vision 在平均步数上存在效率信号，但部分来自失败 run 的高步数。** DOM+Vision 的平均步数为 2.100，低于 DOM-only 的 2.367，绝对减少 0.267 步；以 DOM-only 为基准计算，相对降幅为 `(2.367 - 2.100) / 2.367 = 11.3%`。该差异来自每组 30 条纳入 runs 的总步数从 71 降至 63。但其中 L03 的 DOM-only 第 1 轮失败时走了 5 步（其余两轮分别 2、4 步），显著拉高了 DOM-only 均值；排除该失败 run 后，DOM-only 降至 66/29 ≈ 2.276，与 Vision 仍差约 0.18 步。

**差异集中在少数 case，未显示逐 case 的普遍优势。** L03 差值 -1.67（受失败 run 高步数影响），L02 减少 0.67 步，L01 和 L06 各减少 0.33 步；L08 反而增加 0.33 步。L04、L05、L07、L09、L10 的均值相同。也就是说，Vision 在 4 个 case 上减少步数、在 1 个 case 上增加步数、其余 5 个 case 无均值差异。

**逐步成功率没有可归因差异。** 两组均为 100%（DOM-only 71/71，Vision 63/63）；所有 run 内各步骤本身都成功执行，失败发生在验证阶段而非执行阶段。

## 结论

在本地 10 项纳入任务上（每 case 3 次、共 60 次纳入运行），DOM-only 的 artifact 验证成功率为 28/30，DOM+Vision 为 30/30，Vision 在成功率上存在 +2 的可归因优势。DOM+Vision 的平均步数为 2.100，低于 DOM-only 的 2.367，相对降幅约 11.3%；但部分差异来自 DOM-only 失败 run 的高步数，排除失败 run 后降幅收窄。两条 DOM-only 失败均仅出现在第 1 轮（L03 抽取格式偏差、L09 验证字段缺失），第 2、3 轮均通过，结合每 case 仅 3 次重复，尚不能证明 Vision 具有稳定的普遍优势。后续应增加重复次数，并优先复查 L03 的抽取格式稳定性与 L09 的验证鲁棒性。

## 复现说明

```bash
# 需先启动本地静态服务
uv run python -m http.server 8080 --directory eval/pages

uv run python eval/run_ablation.py --suite local \
  --artifact-dir eval/artifacts/ablation-<YYYYMMDD> \
  --run-count 3
```

新运行应检查 artifact 顶层的 `git_commit`、`git_dirty`、`sampling_params`、`prompt_fingerprint` 与 `model_pinning_caveat`，并仅从每个 case 的 `runs[]` 重算所有 group 指标。
