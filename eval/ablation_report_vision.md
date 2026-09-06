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

**本实验不具备区分度：纳入的 10 条 case 全部位于最低难度层。** L01–L10 在 `eval/cases/local/` 的 `level` 标签中全部属于分级里的最低难度层，而该层在后续评测中已呈饱和。本实验自身的数据也印证了这一点：两组分别为 28/30 与 30/30，都贴着天花板。在没有改进空间的难度层上做消融，测不出模态差异。

**那 +2 的两次差异与视觉模态无关。** 按上面 `## 分歧 case` 的逐条核对，L03 是抽取输出多了一对引号导致字符串比对失败，L09 是 LLM Judge 返回缺少 `reason` 字段导致验证失败。两者都发生在验证阶段——本实验两组的逐步成功率均为 100%，执行阶段没有任何失败——失败原因分别属于输出格式与验证器健壮性，与"能否看见页面"无关。因此这 +2 不是视觉模态优势的弱证据，而是关于视觉模态的零证据：两次验证侧的偶发故障恰好都落在了 DOM-only 组。

## 结论

**本实验不具备区分度，无法对"视觉模态是否带来收益"作答。** 纳入的 10 条 case（L01–L10）全部位于分级中的最低难度层，两组成绩分别为 28/30 与 30/30，均处于天花板附近；唯一的 +2 差异经逐条核对，是输出格式偏差与验证器字段缺失两次验证侧故障，与视觉模态无关。平均步数 2.100 对 2.367（相对降幅 11.3%）同样受失败 run 的高步数影响，排除后收窄至约 0.18 步，且逐 case 表现为 4 条减少、1 条增加、5 条持平，未显示普遍优势。

**此前"尚不能证明 Vision 具有稳定优势"的表述过弱。** 它暗示存在一个尚待证实的优势；准确的说法是：本实验的设计使它对这个问题不能作答。数据本身没有变化，变化的是对数据的解读，因此 artifact 不作任何修改。

**重做设计（待执行）**：应改在第二、第三难度层上运行——那里仍有改进空间；并在运行前预先注册假设，即视觉模态应特异性改善"遮挡层下的元素被误判为可点击"（`known_agent_defects.md` D5）与"动作成功但页面零变化时反复重试"（同上 D7）这两类缺陷，而对纯文本推理类缺陷无效。先写下预测再运行，使结论可被证伪。

## 复现说明

```bash
# 需先启动本地静态服务
uv run python -m http.server 8080 --directory eval/pages

uv run python eval/run_ablation.py --suite local \
  --artifact-dir eval/artifacts/ablation-<YYYYMMDD> \
  --run-count 3
```

新运行应检查 artifact 顶层的 `git_commit`、`git_dirty`、`sampling_params`、`prompt_fingerprint` 与 `model_pinning_caveat`，并仅从每个 case 的 `runs[]` 重算所有 group 指标。
