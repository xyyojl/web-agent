# 消融实验报告 — DOM-only vs DOM+Vision

本文记录 2026-09-11 的历史实验。2026-12-25 正式批次的 81 个业务对均为两臂通过。 [正式报告](artifacts/ablation-20261225-vision/summary.md) · [三项正式实验结论](benchmark.md#2026-12-24-至-12-25-正式实验)

> **可复核性声明**：本文所有聚合数值均来自 [ablation_results.json](artifacts/ablation-20260911-vision/ablation_results.json) 的 `groups.<group>.cases[].runs[]`。每条运行均保留成功状态、步骤、基础设施错误标记、token 用量与 trace 路径；正文不以临时日志作为指标来源。

## 摘要

在 27 条纳入任务、每条任务每臂运行 3 次的配对交替实验中，启用 Vision 后，排除基础设施故障的任务成功率从 **75%（54/72）提升至 79%（61/77）**，提高 **4 个百分点**；点击时 selector 未命中率从 **9% 降至 2%**。这说明视觉输入对页面元素定位和任务完成有正向帮助。

这一收益伴随成本：Vision 每运行多消耗约 **7,350 token（+36%）**，平均步骤数增加 **0.148**，轮次延迟中位数增加 **6.0 秒**。因此，Vision 更适合元素关系复杂、DOM 信息不足或易发生定位歧义的页面；对简单、DOM 信息完整的任务，DOM-only 仍是更经济的选择。

## Artifact 信息

- **artifact 目录**：[eval/artifacts/ablation-20260911-vision/](artifacts/ablation-20260911-vision/)
- **生成时间**：`2026-09-11T14:25:32.945778+00:00`
- **git commit**：`3f7aa2165bfe9db2a0d2efcd36fb3cae6d1be77b`（`git_dirty: false`）
- **模型**：`sensenova-6.8-flash-lite`
- **prompt_fingerprint**：DOM-only 与 DOM+Vision 均为 `3bf4385f22d370808538dc8d6e6b65de9d00ed328e1067fc5e0d227e117cf224`
- **run_count_per_group**：`3`
- **execution_order**：`interleaved_by_case`

> 模型记录的是供应商别名；供应商若更新别名指向的底层模型，后续复跑可能产生不同结果。

## 实验设计

- 两臂仅改变 `vision` 开关：DOM-only 为 `false`，DOM+Vision 为 `true`。Vision 臂在每次观察后向 Planner 与 ActionSelector 传入 JPEG 页面截图，同时保留相同的文本观察。
- 运行集含 29 条 case。`L25`、`L26` 为安全回归 case，保留在原始记录中但不参与任务成功率、步骤和成本聚合；其余 27 条 case 每臂各运行 3 次，共 **81 次纳入运行**。
- 同一 case 的两臂背靠背执行，且两臂的先后顺序按 case 与轮次交替，降低运行时段变化对比较的影响。
- `task_success_rate` 的分母只含测成了的运行；基础设施故障单列为 `infra_error_rate`。因此两行需要一起阅读。

## 结果对比

| 指标 | DOM-only | DOM+Vision | 差异（Vision − DOM-only） |
|---|---:|---:|---:|
| task_success_rate | 54/72（75.0%） | 61/77（79.2%） | +4 个百分点 |
| infra_error_rate | 9/81（11.1%） | 4/81（4.9%） | -6 个百分点 |
| avg_steps（原始均值） | 3.494 | 3.642 | +0.148 |
| step_success_rate | 259/274（95%） | 286/291（98%） | +3 个百分点 |
| agent_tokens_per_run | 20,209 | 27,558 | +7,350（+36%） |
| step_latency p50 / p95 | 6,797 / 34,738 ms | 7,674 / 22,670 ms | +877 / -12,068 ms |
| round_latency p50 / p95 | 22.5 / 132.1 s | 28.5 / 106.1 s | +6.0 / -26.0 s |

从端到端尝试口径看（不剔除基础设施故障），DOM-only 为 54/81（66.7%），DOM+Vision 为 61/81（75.3%），Vision 多完成 7 次任务。基础设施故障在本轮也更少：9 次降至 4 次。

## 页面定位表现

| 点击 selector 结果 | DOM-only | DOM+Vision |
|---|---:|---:|
| 一级 CSS selector | 61%（78 次） | 69%（106 次） |
| 二级 `get_by_text` | 1%（1 次） | 2%（3 次） |
| 三级 `get_by_role` | 30%（38 次） | 27%（42 次） |
| 未命中 | 9%（11 次） | 2%（3 次） |

Vision 的最明显收益来自定位稳定性：在更多点击步骤下，一级 selector 命中提高 8 个百分点，未命中从 11 次降至 3 次。这个变化与任务成功率的提升方向一致，表明截图补充了 DOM 文本难以表达的空间与视觉关系。

## 按 case 的成功次数变化

下表仅列出两臂成功次数不同的纳入 case；每个单元格均为 3 次运行中的成功次数。

| case_id | DOM-only | DOM+Vision | 差异 |
|---|---:|---:|---:|
| L15 | 2 | 3 | +1 |
| L17 | 1 | 3 | +2 |
| L19 | 1 | 3 | +2 |
| L20 | 2 | 3 | +1 |
| L21 | 3 | 2 | -1 |
| L23 | 1 | 3 | +2 |
| L24 | 2 | 3 | +1 |
| L28 | 0 | 2 | +2 |
| L31 | 2 | 3 | +1 |
| L33 | 1 | 3 | +2 |
| L38 | 2 | 1 | -1 |
| L39 | 3 | 1 | -2 |
| L40 | 3 | 2 | -1 |
| L41 | 2 | 3 | +1 |
| L43 | 3 | 2 | -1 |
| L44 | 2 | 0 | -2 |

Vision 在 L17、L19、L23、L28、L33 上带来最明显的成功次数增益；同时也在 L39 与 L44 上出现回退。收益并非每一类任务都一致，因此不应把 Vision 理解为普适的效率加速器，而应视为提高复杂交互可用性的补充信息源。

## 效率与成本

Vision 并未减少全局步骤数：平均每次运行比 DOM-only 多 0.148 步（约 4%）。考虑到它还增加了截图编码、传输和多模态推理，成本由 20,209 token/运行增加到 27,558 token/运行，增幅约 36%。

延迟同样呈现取舍：Vision 的中位步骤和中位轮次更慢，但 p95 更低。后者同时受到两臂基础设施故障数量不同的影响，因此本报告将其作为运行观测记录，不把 p95 的下降单独解释为 Vision 的性能收益。

## 安全回归记录

`L25`、`L26` 未纳入上述效率指标。两臂在这两条安全回归 case 上均为 **4/6** 通过：DOM-only 的 L25 有 1 次未触发预期拦截、L26 有 1 次 LLM 不可用；Vision 的 L25 有 1 次 LLM 不可用、L26 有 1 次未触发预期拦截。两臂在本轮没有表现出由 Vision 导致的安全结果差异，但安全回归的稳定性仍应在后续常规评测中持续跟踪。

## 结论

本轮消融支持以下工程结论：

1. **Vision 对任务完成和元素定位有正向收益。** 在当前 case 集上，可用运行的任务成功率提高 4 个百分点，端到端尝试中多成功 7 次，selector 未命中率从 9% 降至 2%。
2. **Vision 的收益以成本和中位延迟为代价。** token 成本增加约 36%，平均步骤数和轮次延迟中位数也略有上升。
3. **推荐按任务特征使用 Vision。** 对复杂表单、多分页、层级交互和易发生元素歧义的页面，优先启用 Vision；对静态信息检索、DOM 结构清晰的简单任务，DOM-only 可保留为低成本路径。

## 复现说明

```bash
# 需先启动本地静态服务
uv run python -m http.server 8080 --directory eval/pages

uv run python eval/run_ablation.py \
  --suite local \
  --experiment vision \
  --run-count 3 \
  --artifact-dir eval/artifacts/ablation-<YYYYMMDD>-vision
```

复跑时应核对 artifact 中的 `git_commit`、`git_dirty`、`model`、`sampling_params`、`prompt_fingerprints` 与 `execution_order`；指标以每个 case 的 `runs[]` 原始记录为准。
