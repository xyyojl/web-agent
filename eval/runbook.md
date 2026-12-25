# 跑批手册：全量评测与消融

本文记录评测与消融的运行命令、停机判据和归档复核步骤。指标实现见 `eval/eval_core.py` 和 `agent/llm_usage.py`。[评测分析与失败复盘](benchmark.md)

## 一、跑批前

1. **确认模型配置。** 跑批脚本通过 `AgentConfig.from_env()` 读取部署环境。确认 `WEBAGENT_MODEL` 与当前凭据匹配：

   ```bash
   grep '^WEBAGENT_MODEL=' .env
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

   脚本会拒绝覆盖已有内容。消融目录名可带实验名（`ablation-YYYYMMDD-EXPERIMENT`），方便同一天分别归档两个实验。

5. **固定运行环境。** 用 `uv sync --locked` 和 `uv run --frozen python -m playwright install --only-shell chromium` 同步当前提交的依赖及无头浏览器。随实验清单登记平台与架构、`uv run --frozen python --version` 输出、`uv.lock` 的 SHA-256，以及 `uv run --frozen python -m playwright install --dry-run --only-shell chromium` 列出的 Chromium 构建版本。对照组和实验组使用同一套已验收的环境。与环境不同的历史归档比较时，单独标注 Python、Chromium 和模型 SDK 的版本差异。

## 二、跑批命令与耗时

### 单用例评测

保持本地静态服务运行，在另一个终端从仓库根目录执行以下命令。L01 提取示例页面里的版本号，预期答案为 `v2.3.1`。通过时，本地任务的 `task_success_rate` 为 `1/1`。单用例运行也会覆盖 `eval/eval_summary.md`。

```bash
uv run python eval/run_eval.py --suite local --cases L01
```

### 全量评测

```bash
uv run python eval/run_eval.py --suite all --run-count 3 \
  --artifact-dir "eval/artifacts/eval-$(date +%Y%m%d)" \
  --archive-case-traces L18,L27,L28
```

`--suite` 支持 `local`、`public` 和 `all`。`--cases L18,L19` 按用例选取，`--level L2,L3` 按分级选取，两者同时指定时取交集。筛选结果为空时退出码为 `1`。`--case` 为旧版单用例参数，现用 `--cases`。

`--run-count` 默认为 1。多轮运行按轮次遍历套件。`task_success_rate` 按计入成绩的运行计算，基础设施故障单独统计。`stable_pass_rate` 的分母是至少有一次运行计入成绩的用例数，分子是计入成绩的运行全部通过的用例数。`results.json` 按 `run_index` 区分各次运行。复核历史评测时沿用其轮数和用例范围。

评测跑完会写入 `eval/eval_summary.md`，子集运行也会覆盖它。用 `--artifact-dir` 保留具备独立溯源的基线，目录中包含 `summary.md`、`results.json` 和 `provenance.json`。`--archive-case-traces` 可同时保存指定用例的轨迹、报告和截图。[Artifact 归档](#artifact-归档)

### 消融

```bash
uv run python eval/run_ablation.py --suite local --experiment planning --level L2,L3 \
  --run-count 3 --artifact-dir "eval/artifacts/ablation-$(date +%Y%m%d)-planning"
```

`--level L2,L3` 按 case 文件的 `level` 字段选，会选中 **29 条**（含 `L25`、`L26` 两条安全 case，它们由 `--exclude-from-avg` 的默认值排除出全部聚合，但仍然会跑），因此是 29 × 2 臂 × 3 轮 = **174 次运行**。两臂逐 case 配对交替执行，`provenance.execution_order` 记录这一点。

`--experiment vision`（默认）比较 DOM-only 与 DOM+Vision，`planning` 比较拆分与合并两种 LLM 调用方案。`--cases` 可与 `--level` 叠加。`--exclude-from-avg` 默认排除 `L11,L25,L26` 的聚合数据，仍会运行这些用例。

提供 `--artifact-dir` 时，消融会写出 `ablation_results.json` 和 `summary.md`。原始数据记录两臂的用例清单、各轮运行、模型与提示词配置。脚本在发布前核验两个实验臂的用例集合及聚合名单。省略该参数时写到本地的 `eval/ablation_results.json`。

### 判题、用量与分片

归档 v5 为逐轮结果记录 `judge_status` 和 `score_exclusion`。Judge 正常通过或判负时分别记录 `passed` 和 `failed`。只有 Judge 不可用或不可解析导致结论缺失时，该轮仍算已尝试，但不进入可判定分母。Agent 已失败时保留其失败归因。确定性判题和跳过 Judge 的情况记录 `not_run`。读取旧消融归档时，缺失的 Judge 状态和用量视为未知，沿用归档原始分母。

`all_attempt_cost` 按 Agent、Judge 分别汇总所有已记录尝试，包含重试、不可判定运行和安全排除题。已知 Token、字段未知的尝试数和缺少阶段计量的轮数分别记录。既有每轮用量指标保留原有采样口径。额度停止时当前批次不发布正式归档，已保存的 Agent report 和请求事件仍可从本地 trace 检查。

顺序分片可传入 `--infra-state-dir /私有路径/实验标识`，状态目录放在 `--artifact-dir` 之外。普通评测为每个实验版本使用独立目录，每个 suite 单独计数。消融的两臂共用同一实验目录和同一计数，仅累计 `open_failed:`。达到阈值后封存状态目录。该选项保存停机计数和已处理执行标识，分片槽位、配对顺序和已归档结果仍由实验清单管理。

### 跨窗保存与恢复

先按本窗口剩余额度决定能覆盖几道题或几对消融。下面用 Planner 举例。两次执行使用同一实验标识、私有状态目录、`WEBAGENT_TRACE_DIR`、模型配置、用例和轮数。首次只派发一个完整配对。恢复会跳过已结算的对，遇到中断留下的半对会按原顺序重跑。

```bash
uv run python eval/run_ablation.py --suite local --experiment planning --cases L17,L18 --run-count 2 \
  --resume-dir "$state_dir" --experiment-id planner-local --window window-01 --max-units 1
uv run python eval/run_ablation.py --suite local --experiment planning --cases L17,L18 --run-count 2 \
  --resume-dir "$state_dir" --experiment-id planner-local --window window-02 \
  --artifact-dir "$output_dir/ablation-20261223-planning"
```

普通评测使用 `eval/run_eval.py` 和相同的恢复参数。能从已脱敏的报告验证原始 Agent 输出时，只恢复对应的确定性判题或 Judge。其余情况重新派发整题。`--slice START:STOP` 选择冻结清单中从零开始的连续单元，保留全局轮号和首臂顺序。`--pause-file` 在下一完整单元前检查。`--window-reset-at` 接受带时区的时间。公网用例在同域等待和 robots.txt 检查完成后开始计时，执行阶段跨过边界时单列无法精确拆分的开销。额度查询及下一窗口预算由操作者提供。

状态目录和原始轨迹留在私有位置。正式批从干净 checkout 建立清单，跨窗使用同一提交和锁定环境。恢复归档写出 `manifest.json` 与 `results.json`，其中 `resume_format_version` 区分该格式。报告同时保留入选槽位和实际尝试。`--report-only` 只结算现有状态，可配合新的 `--artifact-dir` 写出部分或完整报告。`--import-state` 可重复导入同清单的状态目录，共用该实验的私有轨迹根目录。环境降级可用 `--seal` 封存，服务恢复后另建实验。

恢复归档的 `not_dispatched_slots` 单列被 robots.txt 禁止的槽位。这些槽位已结算跳过，排除在实际启动、成绩和完整消融对之外。稳定通过率沿用计分轮口径，另报完成所有计划轮数的用例数。逐次派发记录包含由快照或请求日志恢复的用量，用于复算窗口开销。只有请求日志前缀时，保留已知用量并把对应阶段计入 `unknown_runs`。

全量评测和消融结算后，用归档生成 Markdown 汇总。用例标注从本地 Git 的冻结提交读取并按清单校验。当前目录可有后续代码改动。

```bash
uv run python eval/render_resume_summary.py --artifact-dir "$artifact_dir"
```

命令默认写入归档目录的 `summary.md`，用 `--out` 可指定其他位置。传入 `--points-file "$reconciliation_json"` 可补通用池积分。对账文件使用 `cumulative_settled_slots`（整数）、`cumulative_account_points`（建议用十进制字符串）、`results_fingerprint`，以及可选的 `experiment_id` 和 `by_suite`（`local` 和 `public`）。对账时从当次结算的 `results.json` 计算指纹，写入本地对账文件：

```bash
uv run python -c 'import json, sys; from pathlib import Path; from eval.resume import _digest; print(_digest(json.loads(Path(sys.argv[1]).read_bytes())))' "$artifact_dir/results.json"
```

同一批次续跑后，需要按新归档重新核对扣减再记录指纹。部分归档也可生成汇总，未结算槽位会单列。

### 历史耗时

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

在仓库根目录设置本次复核使用的归档路径。以下以 2026-09-08 的归档为例，前三步在同一个终端运行。

```bash
eval_artifact_dir=eval/artifacts/eval-20260908
```

**1. 新字段落盘 + 两条不变式**

```bash
uv run python - "$eval_artifact_dir" <<'PY'
import json
import sys
from pathlib import Path

results = Path(sys.argv[1]) / "results.json"
records = json.loads(results.read_text(encoding="utf-8"))["cases"]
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
uv run python - "$eval_artifact_dir" <<'PY'
import json
import sys
from pathlib import Path

from eval.eval_core import (
    aggregate_step_metrics, step_metric_entries_from_records,
    _format_selector_mix, _format_latency,
)
results = Path(sys.argv[1]) / "results.json"
records = json.loads(results.read_text(encoding="utf-8"))["cases"]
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
uv run python eval/render_chart.py --artifact-dir "$eval_artifact_dir"
uv run pytest tests/test_render_chart.py -q
```

**4. 更新 README 和评测分析**

更新 README 的评测日期、实际模型、图表替代文字和归档链接，并核对评测分析中受新结果影响的结论。文档测试会比对 README 中的报告、溯源链接与 SVG 来源，并核对日期和实际模型。[评测分析](benchmark.md)

```bash
uv run pytest tests/test_docs_config_contract.py -q
```

**5. 怎么读延迟数字**

先复核这批数据能不能用：拿 `duration_s` 除以 `llm_usage` 各调用方 `input_tokens` 之和再乘 1000，得到与探针同口径的 s/1k token，落在健康区间内即正常（`eval-20260904` 是 1.14）。超出一个数量级，这批的延迟部分就不能用，成功率仍然有效。

能用的话，受端点抖动约束，只能这样读：

- **成功率与故障率一起读。** `task_success_rate` 的分母只含测成了的运行，`infra_error_rate` 报「有多大比例根本没测成」。只看前者，一个靠大量基础设施故障躲掉难题的分臂会显得更强。
- **绝对值不要单独引用。** 「整轮 p50 是 X 秒」对读者没有意义，换个时段就是另一个数。
- **只有同一批数据内的比较成立**，且前提是两臂真的交替跑。`run_ablation.py` 现在逐 case 配对交替、先后按奇偶配平，抖动因此摊到双方；`ablation-20260905-planning` 早于这项改动（`provenance` 里没有 `execution_order`），那一份的延迟对比不成立。**交替解决的是时段共线，不是存活偏差**：`ablation-20260909-planning` 已经是交替执行的，但两臂排除的运行是 6 与 21，被排除的又恰恰最耗时，跨臂延迟同样不成立。要比延迟，得先让两臂的排除率接近。
- **两臂排除的运行数差得多时，延迟也不能比。** 被排除的往往正是最慢的那些（每次失败都含 3 次重试），存活偏差直接打在分位数上。
- **`--run-count 3` 对延迟同样必需**，降到 1 就只是三次抽样里的一次。

**6. 什么样的数字才写进评测分析**

判据：**只有当数字能支撑一句有内容的话时才写。** 已经这样处理过的例子——

- 写了：「三级降级里第二级从来没赢过」（183 次点击 0 命中，并给得出机制解释）、「难度的代价体现在步数不在每步」。
- 没写：缓存读命中量（那是端点的性质，不是 agent 的）、延迟绝对值（跨 artifact 不可比）。
- 记录被全量数据推翻的猜想，例如一次冒烟中观察到的「步数相同、成本差一倍」。

**7. 消融必须与评测跑在同一份代码上**

消融的基线臂在同一批 case 上的成绩，应当落进那次全量评测的噪声带内——这把「重构有没有弄坏东西」从假设变成一次可执行的检查（`ablation-20260909-planning` 的拆分臂 56/75 vs `eval-20260908` 同 27 条 58/77，Fisher p = 1.00）。

先把评测 artifact 提交掉再跑消融，否则未跟踪文件会让消融的 `git_dirty` 变成 true。

对照两份归档记录的 Git 提交，检查评测和消融使用的 Agent 代码、用例、页面夹具和依赖配置是否一致。下面以 2026-09-08 的全量评测和 2026-09-09 的 Planner 消融为例。复核其他批次时，从评测归档的 `provenance.json` 和消融归档的 `ablation_results.json` 各取一个 `git_commit`，按这个顺序替换命令中的两个提交号。

```bash
git diff --stat 582234e..430ea90 -- agent eval/cases eval/pages pyproject.toml uv.lock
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

## Artifact 归档

按失败机制挑选代表用例，例如遮挡、目标信息不存在、跨步记忆。评测分析中引用了某个具体动作、理由或 selector 时，应归档该用例的 trace，以便逐步核验。`--archive-case-traces` 在跑批完成后复制证据，多轮分别放入 `traces/<case_id>/run-<n>/`。[2026-09-08 归档实例](artifacts/eval-20260908/traces/)

- 单次建议归档最多 5 条用例。修改 `eval/artifacts/**/traces/**` 的 PR 需填写 **Artifact archive rationale**，说明用例、归档必要性、截图范围、robots/ToS 核验与第三方数据检查情况。CI 会核对填写的用例 ID 和变更目录。[PR 模板](../.github/pull_request_template.md)
- 2026-09-08 归档了 L18、L27 和 L28 各 3 轮。用例均来自本地页面夹具，归档前已检查截图和文本中的第三方数据。
- 版本库中的历史归档超过 90 天且未被项目文档引用时，可以按需清理。
- 公网套件检查 `robots.txt`，记录明确禁止访问的情况为 `robots_txt_disallowed`，同一域名的用例启动间隔至少为 2 秒。浏览器启动与页面打开各自执行有界重试。站点条款禁止归档或证据含敏感第三方数据时，保留通过或失败摘要即可。
- 归档发布前校验 `trace_schema_version=3`、`privacy_redaction_version=1`、观察与执行证据以及安全截图省略字段。校验成功后才从临时目录发布。[Trace 字段与脱敏说明](../docs/usage.md#脱敏与截图省略)
