# 跑批手册：全量评测与消融

常驻文档，记一次跑批要做的检查、判据与后处理。**口径的权威定义在代码里**——`eval/eval_core.py` 的 `_selector_bucket()` / `step_metrics_block()` / `percentile()` / `aggregate_step_metrics()` / `aggregate_token_cost()`，以及 `agent/llm_usage.py` 的模块 docstring。本文只写代码注释与 README 里都没有的操作性内容。

## 一、跑批前

1. **确认模型口径。** `AgentConfig()` 拿到的是裸默认值，会直接 404；正确构造是 `AgentConfig.from_env()`（跑批脚本用的就是它）。写任何一次性脚本调 LLM 时都别踩这个：

   ```bash
   grep WEBAGENT_MODEL .env
   ```

   跑完再用 `provenance.json` 的 `model` 字段复核一次。模型不一致，新旧 artifact 就不可比。

2. **工作区干净。** `provenance` 会记 `git_dirty`，为 true 时 `summary.md` 顶部会挂一条「结果可能不对应该 commit」的提示。

3. **起 8080 静态服务**（`--suite local` / `all` 必需）：

   ```bash
   uv run python -m http.server 8080 --directory eval/pages
   ```

4. **确认 artifact 目录名没被占用**：

   ```bash
   ls eval/artifacts/
   ```

   目录已存在且非空时脚本会拒绝覆盖——但**这个检查发生在跑完之后**，撞上就是几个小时白跑。消融的目录名带实验名（`ablation-<YYYYMMDD>-<experiment>`），同一天跑两个实验不会互相覆盖。

## 二、跑批命令与耗时

**全量评测**：

```bash
uv run python eval/run_eval.py --suite all --run-count 3 \
  --artifact-dir eval/artifacts/eval-<YYYYMMDD> \
  --archive-case-traces L18,L27,L28
```

`--run-count 3` 与归档的三条 case 都沿用既有 artifact，换了就不能直接对比。归档清单按失败机制组织，见 README「Artifact 治理与合规说明」。

**消融**：

```bash
uv run python eval/run_ablation.py --suite local --experiment planning --level L2,L3 \
  --run-count 3 --artifact-dir eval/artifacts/ablation-<YYYYMMDD>-planning
```

`--level L2,L3` 按 case 文件的 `level` 字段选，会选中 **29 条**（含 `L25`、`L26` 两条安全 case，它们由 `--exclude-from-avg` 的默认值排除出全部聚合，但仍然会跑），因此是 29 × 2 臂 × 3 轮 = **174 次运行**。两臂逐 case 配对交替执行，`provenance.execution_order` 记录这一点。

**耗时**（实测，用来判断这一次是不是异常）：

| 跑批 | 运行数 | agent 自身耗时 | 墙钟 | 均值 |
|---|---|---|---|---|
| `eval-20260908` | 135 | 4233 s | 约 1 小时 | 31 s/轮（中位数 18 s，最慢 220 s） |
| `ablation-20260909-planning` | 174 | 6690 s | 约 1.9 小时 | 38 s/轮 |
| `eval-20260904`（上一份） | 135 | 3561 s | 约 1 小时 | 26 s/轮（中位数 15 s） |

历史参照：`eval-20260817` 是 8241 s / 135 次运行（61 s 每轮），比现在慢一倍以上。中途 Ctrl-C 不会留下可用 artifact。

## 三、跑批中的停机判据

不设开跑前门禁，改为盯着日志，越线就停。前两条要人盯，第三条由脚本自己执行。

- **单条 case 耗时。** 日志每条 case 都打印开始与完成时刻。前几条的中位数超过最近一次健康跑批的 **3 倍**就停（当前基线：中位数 18 s，均值 31 s）。参考：2026-08-29 那次降级是 508–834 s。
- **耗尽率。** 真正决定数据能不能用的是**最终没测成的运行占比**，不是中途重试了几次。跑批中数日志里 `失败原因: llm_unavailable:` 与 `失败原因: open_failed:` 的行数，超过已跑运行数的 **10%** 就停。参考：2026-09-04 与 2026-09-08 两轮都是 3.7%（5/135）。

  **消融里要分臂读，只有基线臂越线才是环境问题。** 变量臂的耗尽率本身可能就是被测效应：2026-09-09 的 planning 消融整体 17%（27/162）越线，但拆开是拆分臂 7%、合并臂 26%——合并臂那 26% 正是结论本身，停下来等于把结果扔了。日志里的 `[split]` / `[merged]` 前缀就是分臂依据。

  **重试密度不是可用性判据。** 那两轮里出现空响应重试的 case 分别占 47% 与 44%，而 57 次重试中 52 次恢复了——这个端点的常态如此，按"超过三分之一就停"会次次触发。它仍是有用的**参考信号**：重试会进 token 成本与延迟分位（口径见第五节），密度异常升高时值得记进报告，但不作为停机依据。超时（`LLM 调用失败（第 N/3 次尝试）: Request timed out`）与限流（`Error code: 429`）另当别论——那两类若成片出现，通常伴随耗尽率一起升，按上面那条停即可。
- **连续基础设施故障（自动）。** 连续 **3 条** case 失败时跑批脚本直接中止：不写报告、不写 artifact、退出码非零。参考：2026-09-04 那次 Chromium 连续起不来，L06 之后 27 条 case 每条空跑 15 秒才失败。

  **两个跑批器算的东西不一样**：`run_eval.py` 算 `open_failed:` 与 `llm_unavailable:`；`run_ablation.py` **只算 `open_failed:`**。消融里某一臂特有的 LLM 故障是被测变量的效应而不是环境故障——2026-09-05 那次 merged 臂 26% 的运行以 LLM 故障结束、split 臂只有 5%，若把它计入连击，变量臂几乎必然被中止，实验永远跑不完。

  **前缀的含义**：`llm_unavailable:` 是服务端没给出可用响应（超时、HTTP 错误、空 content），算环境故障；`llm_invalid_output:` 是响应拿到了但内容不合法（tool_use 解析失败、空 plan），那是模型输出质量，**照常计分**。`llm_error:` 是这两者拆分之前的旧前缀，只出现在 2026-09-06 之前的 artifact 里。

停下来之后用下面的探针判断服务端恢复没有，恢复了**从头重跑**——不要接着跑，半段健康半段降级的数据在延迟和成本上没法用。浏览器侧的对应动作是清掉残留进程（`pkill -f chrome-headless-shell`），再连开三次 headless chromium 确认能起来。

### 服务端诊断探针

**这不是开跑前的例行检查**——服务质量随时间变化，开跑前的一次采样说明不了随后几小时（实测吃过亏：3 次调用判定「健康」，随后跑批 33% 超时）。它的用途是**按停机判据停下来之后，判断服务端恢复没有**。

下面这段绕开项目全部代码直连端点，发三次与 ActionSelector 同量级的请求：

```bash
uv run python - <<'PY'
import asyncio, os, sys, time
sys.path.insert(0, ".")
from dotenv import load_dotenv
load_dotenv(dotenv_path=os.path.join(os.getcwd(), ".env"))
import anthropic
from agent.config import AgentConfig
from agent.prompts import SELECTOR_SYSTEM, SELECTOR_TOOLS

OBS = "第 1 页，共 3 页。姓名 分数 部门。" * 90

async def main():
    cfg = AgentConfig.from_env()
    client = anthropic.AsyncAnthropic(max_retries=0)
    for _ in range(3):
        t0 = time.monotonic()
        m = await client.messages.create(
            model=cfg.model, max_tokens=1024, timeout=120,
            system=SELECTOR_SYSTEM, tools=SELECTOR_TOOLS,
            tool_choice={"type": "any"},
            messages=[{"role": "user", "content": OBS}])
        dt = time.monotonic() - t0
        print(f"  {dt:5.1f}s  in={m.usage.input_tokens}  {dt / m.usage.input_tokens * 1000:.1f} s/1k token")

asyncio.run(main())
PY
```

实测健康区间 **0.7–2.5 s/1k token**；**到 10 以上就别开跑**——不是数字难看，是测的东西错了（2026-08-29 那次是 18–51）。这个区间本身也是**抖动**的量度：三次相同的请求上下差约 3.6 倍。

## 四、跑完之后

**1. 新字段落盘 + 两条不变式**

```bash
ART=eval/artifacts/eval-<YYYYMMDD> python3 - <<'PY'
import json, os
base = os.environ["ART"]
records = json.load(open(f"{base}/results.json"))["cases"]
missing = [r["case_id"] for r in records if "selector_level_counts" not in r]
print(" records:", len(records), "| 缺字段:", missing or "无")
for r in records:
    counts = r["selector_level_counts"]
    assert sum(counts.values()) + r["non_click_steps"] == r["step_total"], r["case_id"]
    assert len(r["step_durations_ms"]) == r["step_total"], r["case_id"]
print(" 两条不变式全部成立")
PY
```

`selector_level_counts` 里的 `unresolved` 若不为 0，说明 `browser_click()` 或 tracer 的输出契约变了，指标读数在修好之前不可用。

**再核一遍 token 的逐步归因。** 逐步求和应当等于整轮合计——**但只对完成了的步成立**：某一步在 3 次重试后抛 `LLMError` 时，token 已经烧掉并计入整轮，而那一步没有写进 `trace.jsonl`。`eval-20260904` 的 135 轮里有 5 轮对不上，恰好就是 5 条 `llm_error`。做法见 `tests/test_llm_usage.py` 里 `test_trace_attributes_usage_per_step_and_sums_back_to_the_run_total`。这一步依赖本地 `traces/`，只能在跑完之后、清理前做。

**2. 只用 `results.json` 复算，与 `summary.md` 比对**

这是「artifact 自足」的实测证明——`traces/` 不进版本库，脱离它也要能算出同一组数字。

```bash
ART=eval/artifacts/eval-<YYYYMMDD> uv run python - <<'PY'
import json, os, sys
sys.path.insert(0, ".")
from eval.eval_core import (
    aggregate_step_metrics, step_metric_entries_from_records,
    _format_selector_mix, _format_latency,
)
records = json.load(open(f"{os.environ['ART']}/results.json"))["cases"]
for suite in ("local", "public"):
    rows = [r for r in records if r["suite"] == suite]
    if not rows:
        continue
    agg = aggregate_step_metrics(step_metric_entries_from_records(rows))
    n = agg["excluded_infra_runs"]
    print(f" [{suite}]")
    print("   selector_level_mix      :", _format_selector_mix(agg))
    print("   step_latency_p50_p95_ms :", _format_latency(agg["step_latency_ms"], 0, "步", n))
    print("   round_latency_p50_p95_s :", _format_latency(agg["round_latency_s"], 1, "次运行", n))
PY
```

与 `summary.md` 里那三行逐字比对。不一致就是 bug，不要手工调和。

**3. 重新生成分层曲线并跑漂移校验**

```bash
uv run python eval/render_chart.py --artifact-dir eval/artifacts/eval-<YYYYMMDD>
uv run pytest tests/test_render_chart.py -q
```

**4. 把 README 指向新 artifact**

不要照着行号找，行号会漂：

```bash
grep -n "eval-2026\|ablation-2026" README.md
```

逐处更新链接、`generated_at`、运行次数与基础设施故障条数。顶部「30 秒看结论」那几张表的数字也来自 artifact，要一并重算。

> **不要动**「文档契约兼容性基线」那一段引用的 `eval/artifacts/eval-20260727/provenance.json`——`tests/test_docs_config_contract.py` 用它验证 README 能区分「默认模型配置」与「artifact 的历史实际模型」，改掉会红。

**5. 怎么读延迟数字**

先复核这批数据能不能用：拿 `duration_s` 除以 `llm_usage` 各调用方 `input_tokens` 之和再乘 1000，得到与探针同口径的 s/1k token，落在健康区间内即正常（`eval-20260904` 是 1.14）。超出一个数量级，这批的延迟部分就不能用，成功率仍然有效。

能用的话，受端点抖动约束，只能这样读：

- **成功率与故障率一起读。** `task_success_rate` 的分母只含测成了的运行，`infra_error_rate` 报「有多大比例根本没测成」。只看前者，一个靠大量基础设施故障躲掉难题的分臂会显得更强。
- **绝对值不要单独引用。** 「整轮 p50 是 X 秒」对读者没有意义，换个时段就是另一个数。
- **只有同一批数据内的比较成立**，且前提是两臂真的交替跑。`run_ablation.py` 现在逐 case 配对交替、先后按奇偶配平，抖动因此摊到双方；`ablation-20260905-planning` 早于这项改动（`provenance` 里没有 `execution_order`），那一份的延迟对比不成立。**交替解决的是时段共线，不是存活偏差**：`ablation-20260909-planning` 已经是交替执行的，但两臂排除的运行是 6 与 21，被排除的又恰恰最耗时，跨臂延迟同样不成立。要比延迟，得先让两臂的排除率接近。
- **两臂排除的运行数差得多时，延迟也不能比。** 被排除的往往正是最慢的那些（每次失败都含 3 次重试），存活偏差直接打在分位数上。
- **`--run-count 3` 对延迟同样必需**，降到 1 就只是三次抽样里的一次。

**6. 什么样的数字才写进 README 结论**

判据：**只有当数字能支撑一句有内容的话时才写。** 已经这样处理过的例子——

- 写了：「三级降级里第二级从来没赢过」（183 次点击 0 命中，并给得出机制解释）、「难度的代价体现在步数不在每步」。
- 没写：缓存读命中量（那是端点的性质，不是 agent 的）、延迟绝对值（跨 artifact 不可比）。
- 证伪也要写：跑批前基于一条冒烟数据的猜想「步数相同、成本差一倍」，全量跑批没有复现，README 里按证伪记录。

**7. 消融必须与评测跑在同一份代码上**

消融的基线臂在同一批 case 上的成绩，应当落进那次全量评测的噪声带内——这把「重构有没有弄坏东西」从假设变成一次可执行的检查（`ablation-20260909-planning` 的拆分臂 56/75 vs `eval-20260908` 同 27 条 58/77，Fisher p = 1.00）。

先把评测 artifact 提交掉再跑消融，否则未跟踪文件会让消融的 `git_dirty` 变成 true。两次跑批的 commit 因此必然不同，「代码没改动」由复核者自行验证：

```bash
git diff --stat <eval_commit>..<ablation_commit> -- agent eval/cases eval/pages pyproject.toml uv.lock
```

输出为空即成立（跑批器本身 `eval/*.py` 允许有改动，agent 行为不能变；若这次动过跑批器，在 commit message 里写明）。消融的预注册声明（测的是净效应、双向假设、成本↔延迟的权衡、两臂的执行方案）写在 `eval/run_ablation.py` 的模块 docstring 里，报告时按那份声明写，不要事后改口径。

**8. 收尾**

```bash
uv run pytest tests/ -q
```

全绿后连同 artifact 与报告一起提交。报告一份实验一个文件（`eval/ablation_report_<experiment>.md`），`tests/test_ablation_report.py` 会把每一份钉在它自己的 artifact 上。

## 五、token 归因的三条口径

- **重试算。** HTTP 200 但输出不可用（空 content / JSON 解析失败）而被重试掉的调用同样烧了 token。实测一条 3 步的 case，ActionSelector 调了 6 次——不计重试会把它的成本低估近一半。
- **判定开销单独记。** Verifier 的 token 走 `verify_llm_usage`，不并进任务成本；否则同一条任务换个 `verify_mode` 就「变贵」了。`exact` / `json_schema` 的 case 不调 LLM，也不进 judge 的分母。
- **`cache_read_input_tokens` 与 `input_tokens` 分开。** 服务端确实在做前缀缓存（`eval-20260904` 每轮命中约 6.6k），合并会让「提示词变短」和「缓存生效」分不开。`cache_creation_input_tokens` 服务端不返回，因此不统计——宁可明说不测，也不写一个恒为 0 的假字段。

## 六、为什么早于 v3 的 artifact 不能补算这几组指标

`eval-20260817` 及更早的 `results.json` 没有 `selector_level_counts` / `step_durations_ms`，而这两组指标需要**逐步**数据，case 级的 `step_success_count` / `step_total` 推不出来。

token 更彻底：它**从来没有被记录过**。旧的 `trace.jsonl` 和 `report.json` 里都没有 `llm_usage`，API 响应过后 usage 就不存在了，连归档的那 3 条 case 也补不出来。

`step_metric_entries_from_records()` 对缺字段的旧记录返回空计数与空样本，聚合结果因此是 `N/A` 而不是一个看不出来是假的 0；这条行为有单元测试守着（`test_pre_v3_artifact_records_yield_na_instead_of_a_fake_zero`）。
