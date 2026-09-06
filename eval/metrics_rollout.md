# 新增三组指标：全量跑批与后处理清单

**这是一份一次性的交接清单。** artifact 要提交进仓库,本文件不要——跑完并完成
后处理之后,在提交新 artifact 的那个 commit 里把**本文件**删掉(见第 8 步)。

统计实现与单元测试已完成,但仓库里还没有带这两组指标的 artifact——旧 artifact
的 `results.json` 没有对应字段,也无法补算(见第四节)。第一组真实数字只能来自
一次新的全量跑批。

新增指标:

| 指标 | 说明 |
|---|---|
| `selector_level_mix` | selector 三级降级各级命中占比 |
| `step_latency_p50_p95_ms` / `round_latency_p50_p95_s` | 单步与整轮延迟分位 |
| `agent_tokens_per_run` / `judge_tokens_per_run` | token 成本,agent 侧与评测侧分列 |

分层表(level / capability)另外多了一列 `avg_tokens`,即「成本 × 难度」。

**口径不在本文,在代码里**——`eval/eval_core.py` 的 `_selector_bucket()`、
`step_metrics_block()`、`percentile()`、`aggregate_step_metrics()`、
`aggregate_token_cost()`,以及 `agent/llm_usage.py` 的模块 docstring,是权威定义,
和实现放在一起就不会漂。本文只写 README 与 docstring 里都没有的东西。

token 归因有三条容易被问到、已在实跑中验证过的口径:

- **重试算。** HTTP 200 但输出不可用(空 content / JSON 解析失败)而被重试掉的调用
  同样烧了 token。实测一条 3 步的 case,ActionSelector 调了 6 次——不计重试会把
  它的成本低估近一半。
- **判定开销单独记。** Verifier 的 token 走 `verify_llm_usage`,不并进任务成本;
  否则同一条任务换个 `verify_mode` 就"变贵"了。`exact` / `json_schema` 的 case
  不调 LLM,也不进 judge 的分母。
- **`cache_read_input_tokens` 与 `input_tokens` 分开。** 实测服务端确实在做前缀
  缓存(冒烟跑批里每轮命中约 4k),合并会让"提示词变短"和"缓存生效"分不开。
  `cache_creation_input_tokens` 服务端不返回,因此不统计——宁可明说不测,也不写一
  个恒为 0 的假字段。

---

## 一、跑批前

1. **确认模型口径。** `AgentConfig()` 拿到的是裸默认值 `claude-sonnet-4-6`,
   会直接 404;正确构造是 `AgentConfig.from_env()`(`run_eval.py` 用的就是它)。
   写任何一次性脚本调 LLM 时都别踩这个:
   ```bash
   grep WEBAGENT_MODEL .env     # 应为 sensenova-6.8-flash-lite
   ```
   跑完再用 `provenance.json` 的 `model` 字段复核一次。模型不一致,新 artifact
   与 eval-20260817 就不可比。
2. **工作区干净。** `provenance.json` 会记 `git_dirty`,为 true 时 `summary.md`
   顶部会挂一条「结果可能不对应该 commit」的提示。
3. 起 8080 静态服务、命令形式、artifact 命名规则见 README「运行评测」一节。

## 二、跑批命令

```bash
uv run python eval/run_eval.py --suite all --run-count 3 \
  --artifact-dir eval/artifacts/eval-<YYYYMMDD> \
  --archive-case-traces L18,L27,L28
```

`--run-count 3` 与归档的三条 case 都沿用 eval-20260817,换了就不能直接对比。

**耗时**:eval-20260817 那次 135 轮运行 `sum(duration_s)` 为 8241 秒(均值 61
秒/轮,最慢 292 秒),即 agent 自身约 2.3 小时;加上每条 case 的 Verifier 调用与
浏览器启停,按 3–4 小时预留。中途 Ctrl-C 不会留下可用 artifact。

**跑批中的停机判据。** 不设开跑前门禁,改为盯着日志,越线就停。前两个信号都是现成
的,不需要额外工具;第三个由跑批脚本自己执行:

- **单条 case 耗时**。日志每条 case 都打印开始与完成时刻。前几条的中位数超过历史
  基线 61 秒的 **3 倍**(约 180 秒)就停。参考:2026-08-29 那次是 508–834 秒。
- **超时告警密度**。`LLM 调用失败（第 N/3 次尝试）: Request timed out` 这类 WARNING
  若出现在**超过三分之一**的 case 上就停。参考:2026-08-30 那次 L01–L04 每条都有
  1–2 次,早已越线,L01–L17 累计 38 次。
- **连续基础设施故障(自动)**。连续 **3 条** case 失败时跑批脚本直接中止:不写
  `eval_summary.md`、不写 artifact、退出码非零。参考:2026-09-04 那次 Chromium 连续
  起不来(崩溃报告见 `~/Library/Logs/DiagnosticReports/chrome-headless-shell-*.ips`),
  L06 之后 27 条 case 每条空跑 15 秒才失败。这一条不需要人盯,前两条仍然要盯。

  **两个跑批器算的东西不一样**:`run_eval.py` 算 `open_failed:` 与 `llm_error:`;
  `run_ablation.py` **只算 `open_failed:`**。因为消融里某一臂特有的 `llm_error` 是
  被测变量的效应,不是环境故障——2026-09-05 那次 merged 臂 36% 的运行以 `llm_error`
  结束(含 `tool_use 解析失败` 这类模型输出非法),split 臂只有 7%;若把它计入连击,
  变量臂在 87 次运行里被中止的概率约 94%,实验永远跑不完。消融的 LLM 侧仍然靠上面
  那两条人工判据盯。

停下来之后用下面的诊断探针判断服务端恢复没有,恢复了从头重跑——**不要接着跑**,
半段健康半段降级的数据在延迟和成本上没法用。浏览器侧的对应动作是清掉残留进程
(`pkill -f chrome-headless-shell`),再连开三次 headless chromium 确认能起来。

### 服务端诊断探针

**这不是开跑前的例行检查**——服务质量随时间变化,开跑前的一次采样说明不了随后几
小时(实测吃过亏:3 次调用判定"健康",随后跑批 33% 超时)。它的用途是**按停机
判据停下来之后,判断服务端恢复没有**。

下面这段绕开项目全部代码直连端点,发三次与 ActionSelector 同量级的请求:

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

实测健康区间 **0.7–2.5 s/1k token**;**到 10 以上就别开跑**——不是数字难看,
是测的东西错了(08-29 那次是 18–51)。

这个区间本身就是**抖动**的量度:三次相同的请求上下差约 3.6 倍。抖动是端点的性质、
不是 agent 的,它会进入每一个延迟样本——怎么读见第 5 步。


## 三、跑完之后

下面两段脚本已在冒烟 artifact 上实测通过,把 `ART` 换成新目录直接跑。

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

`selector_level_counts` 里的 `unresolved` 若不为 0,说明 `browser_click()` 或
tracer 的输出契约变了,指标读数在修好之前不可用。

**再核一遍 token 的逐步归因。** 逐步求和必须恒等于整轮合计,这是没有漏账的机械
证明;脚本见 `tests/test_llm_usage.py` 里
`test_trace_attributes_usage_per_step_and_sums_back_to_the_run_total` 的做法,把
每条记录的 `trace_dir/trace.jsonl` 各行 `llm_usage` 按调用方累加,与
`agent_result.llm_usage` 比对即可。这一步依赖本地 `traces/`,只能在跑批完成后、
清理 traces 之前做。

**2. 只用 `results.json` 复算,与 `summary.md` 比对**

这一步是「artifact 自足」的实测证明——`traces/` 不进版本库,脱离它也要能算出
同一组数字。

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

与 `summary.md` 里那三行逐字比对。不一致就是 bug,不要手工调和。

**3. 重新生成分层曲线并跑漂移校验**

```bash
uv run python eval/render_chart.py --artifact-dir eval/artifacts/eval-<YYYYMMDD>
uv run pytest tests/test_render_chart.py -q
```

新指标目前不出图,只在 `summary.md` 的指标表和 `results.json` 里。

**4. 改 README 指向新 artifact**

`eval-20260817` 在 README 里硬编码于 8 处:第 25 行(归档 trace 路径)、37 行
(顶部证据链接)、264–267 行(artifact 四个链接)、273 行(模型口径段)、360 行
(归档理由段)。同步更新 `generated_at`、case 数、运行次数。

> **不要动第 273 行提到的 `eval/artifacts/eval-20260727/provenance.json`**——
> `tests/test_docs_config_contract.py` 用它验证 README 能区分「默认模型配置」与
> 「artifact 的历史实际模型」,改掉会红。

**5. 怎么读延迟数字(读之前先看这条)**

先复核这批数据能不能用:拿 `duration_s` 除以 `llm_usage` 各调用方
`input_tokens` 之和再乘 1000,得到与跑前探针同口径的 s/1k token,落在探针小节
那个健康区间内即正常。超出一个数量级,这批的延迟部分就不能用,成功率仍然有效。

能用的话,受端点抖动(见探针小节)约束,只能这样读:

- **绝对值不要单独引用。** "整轮 p50 是 X 秒"对读者没有意义,换个时段就是另一个数。
- **只有同一批数据内的比较成立**,且前提是两臂真的交替跑。`run_ablation.py` 现在
  逐 case 配对交替执行(同一对内的先后按奇偶配平),抖动因此摊到双方,"合并臂比拆分臂
  低多少"可信;跨 artifact 比延迟不可信。**`ablation-20260905-planning` 早于这项改动**,
  它是两臂顺序跑的,provenance 里没有 `execution_order` 字段——那一份的延迟对比不成立。
- **`--run-count 3` 对延迟同样必需**,不只是为成功率。降到 1,延迟分位就只是
  三次抽样里的一次。

**6. 决定新指标要不要写进 README 结论**

判据:**只有当数字能支撑一句有内容的话时才写。**

参考:eval-20260817 归档的 3 条 case(39 次点击)里 role 命中 29 次、css 2 次、
text 0 次、未命中 8 次。若全量跑批也呈现「text 那一级基本不命中」,那是关于降级
链设计的真实结论,值得写;若只是「css 占多数」,没说出任何东西,不如不写。延迟
分位同理——p95 明显长于 p50 才有话可说。

**「成本 × 难度」这一列大概率有话可说。** 冒烟跑批里 L2 每轮 13726 token、L3 每轮
29177 token,而两者的 `avg_steps` 都是 3.0——**步数相同、成本差一倍**。若全量跑批
也保持这个形状,它说明难度的代价体现在每步的上下文长度与重试次数上,而不是步数,
这比单看成功率曲线多一个维度。注意那只是 n=1 的冒烟数据,不能当结论用。

**7. 接着跑消融**

评测与消融**必须跑在同一份代码上**——消融的基线臂(`split`)在 L2/L3 上的成绩
应当落进上面那次全量评测的噪声带内,这把"decider 重构有没有弄坏东西"从假设变成
一次可执行的检查。

```bash
uv run python eval/run_ablation.py --suite local --experiment planning --level L2,L3 \
  --run-count 3 --artifact-dir eval/artifacts/ablation-<YYYYMMDD>
```

注意**中间要先把评测 artifact 提交掉**,让消融也在干净工作区里跑:`eval/artifacts/`
不在 `.gitignore` 里,不提交的话第一份 artifact 会以未跟踪文件的形式让
`git_dirty` 变成 true,消融 summary 顶上就会挂一条由"另一个实验的产物"触发的
误导性警告。两次跑批的 commit 因此必然不同,"代码没改动"由复核者自行验证:

```bash
git diff --stat <eval_commit>..<ablation_commit> \
  -- agent eval/cases eval/pages eval/*.py pyproject.toml uv.lock
```

输出为空即成立。承载 artifact 的 commit 的 message 要写明"本次只新增 artifact、
不含代码改动"。

消融的预注册声明(测的是净效应、双向假设、成本↔延迟的权衡)写在
`eval/run_ablation.py` 的模块 docstring 里,报告时按那份声明写,不要事后改口径。

耗时:L2 11 条 + L3 16 条 = 27 条 × 2 臂 × 3 轮 = **162 次运行**,比全量评测还多,
按 4–5 小时预留。

**8. 收尾**

```bash
uv run pytest tests/ -q
```

全绿后连同两份 artifact 一起提交,并在最后那个 commit 里**删除本文件**。

---

## 四、为什么旧 artifact 不能补算

`eval-20260817` 及更早的 `results.json` 没有 `selector_level_counts` /
`step_durations_ms`,而这两组指标需要**逐步**数据,case 级的 `step_success_count`
/ `step_total` 推不出来。

token 更彻底:它**从来没有被记录过**。旧的 `trace.jsonl` 和 `report.json` 里都没有
`llm_usage`,API 响应过后 usage 就不存在了,连归档的那 3 条 case 也补不出来。

本地 `traces/` 还留着历史 `trace.jsonl`,但它不进版本库,也没有可靠的「哪次运行
属于哪条 case 的第几轮」映射——只有 artifact 里归档的 3 条 case 有。拿 3 条难题
case 的分布代表 45 条 case 的整体分布,偏得很厉害。

`step_metric_entries_from_records()` 对缺字段的旧记录返回空计数与空样本,聚合结果
因此是 `N/A` 而不是一个看不出来是假的 0;这条行为有单元测试
(`test_pre_v3_artifact_records_yield_na_instead_of_a_fake_zero`)守着。
