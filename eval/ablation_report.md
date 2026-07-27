# 消融实验报告 — DOM-only vs DOM+Vision

> **可复核性声明**：本报告的数值均由 [eval/artifacts/ablation-20260727/ablation_results.json](artifacts/ablation-20260727/ablation_results.json) 中 `groups.<group>.cases[].runs[]` 原始记录重新计算；每条 run 都包含 `step_success_count` 与 `step_total`，group 指标不依赖原始 trace。

## Artifact 信息

- **artifact 目录**：[eval/artifacts/ablation-20260727/](artifacts/ablation-20260727)
- **生成时间**：`2026-07-27T08:48:57.863139+00:00`
- **模型**：`sensenova-6.7-flash-lite`
- **git commit**：`49a71c644aa92b3fc2714398506b62d44d84a381`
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

两组在全部 3 轮的纳入 runs 中没有成功结果分歧。

## 结论

本轮 artifact 中两组均完成全部 30 条纳入 runs。Vision 组平均步数比 DOM-only 低 0.100 步；两组步骤成功率均为 100%。但步数差异幅度小（0.100 步），尚不足以证明 Vision 具有稳定的执行效率优势。因此，本次结果不支持 Vision 在该任务集上带来稳定的成功率或执行效率优势。

## 复现说明

```bash
# 需先启动本地静态服务
uv run python -m http.server 8080 --directory eval/pages

uv run python eval/run_ablation.py --suite local \
  --artifact-dir eval/artifacts/ablation-<YYYYMMDD> \
  --run-count 3
```

新运行应检查 artifact 顶层的 `git_commit`、`git_dirty`、`sampling_params`、`prompt_fingerprint` 与 `model_pinning_caveat`，并仅从每个 case 的 `runs[]` 重算所有 group 指标。
