"""ABLAT-001 消融实验脚本：同一批 case 用两套配置各跑一遍，两臂除该实验声明的
覆盖项外 AgentConfig 完全一致，对比 task_success_rate / avg_steps /
agent_tokens_per_run 等指标差异。

分臂由 `--experiment` 选择，注册在 `_EXPERIMENTS` 里：

- `vision`（默认）：DOM-only（vision=False）vs DOM+Vision（vision=True）。
- `planning`：Planner 与 ActionSelector 拆两次 LLM 调用 vs 合并成一次
  （`planning_mode`，实现见 agent/decider.py）。

**vision 实验的预注册声明：假设是有方向的，指向 D5。** 2026-07-30 那次在 L01–L10
上跑，全部位于 L1 层、两组都贴着天花板，得到的是关于 Vision 的零证据。重做的假设
写在前面：Observer 会把遮挡层下的元素当成可点击元素上报（已知缺陷 D5），那正是
"逻辑可见 vs 实际可交互"的视觉问题，因此——

- 若 Vision 有用，收益应当**集中在遮挡类 case**（L18、L19、L40）上；
- 若这几条仍然全挂，结论是"换模态解决不了 D5，瓶颈在 Observer 的可交互性判定"，
  同样是可发布的结论。

成本侧一并预注册：Vision 臂每步多发一张截图，token 与延迟都会显著上升。因此判据
不是"总体成功率有没有提高"，而是**提高的部分是否落在预测的那几条 case 上**，以及
每提高一分要多付多少 token。

**两臂的执行方案（对所有实验生效）：逐 case 配对交替。** 同一条 case 的两臂运行
相隔几十秒，先后顺序按奇偶配平；artifact 的 `execution_order` 字段记录它。这样
分臂与时段不共线，case 同时成为匹配块。`ablation-20260905-planning` 早于这项改动，
是两臂顺序跑的，其延迟对比不成立。

**planning 实验的预注册声明（一）：测的是什么。** 两臂的差异不止调用次数，还
包括 system prompt 文本、工具 schema 里多出的 plan 参数，以及"合并臂在规划时
看得见 selector 而拆分臂的 Planner 看不见"。这三处伴随差异无法与调用次数分离，
因此该实验测的是**合并相对拆分的净效应（含 prompt 重写的影响）**，不是
"调用次数的纯效应"。详见 agent/prompts.py 中合并版常量上方的说明。

**planning 实验的预注册声明（二）：假设是双向的。** 成本方向上有两股相反的力：

- 合并**省**下每步一份 history + observation——拆分实现里 Planner 与
  ActionSelector 两次调用各传一遍，合并后只传一遍。这是唯一的节省项，
  它的大小随 history 与页面观察结果的体量增长。
- 合并**多付**每次调用两段固定文本：衔接段（`MERGED_SYSTEM_EXTRA_CHARS`，
  517 字）与 7 个工具各多出的 `plan` 参数描述。注意**不是**"多付一份 system
  prompt"——拆分臂两次调用分别带 PLANNER_SYSTEM（2186 字）与 SELECTOR_SYSTEM
  （959 字），合起来 3145 字；合并臂一次带 3662 字，两者只差那段衔接文字。

净效应的正负因此取决于**省下的那一份 history + observation 有多大**：页面观察
结果长、history 深的 case 才可能让节省压过多出来的固定文本。这与"合并显然更省"
的朴素预期相反，所以预注册的是双向假设，不预设方向。

依据是实现完成后的冒烟观测（n=1，L20，3 步，不构成结论）：

    split  planner   5135 input tokens / 3 次 = 1712 每次
    split  selector  8182 input tokens / 3 次 = 2727 每次
    split  每步合计                            = 4439
    merged          18807 input tokens / 4 次 = 4702 每次   （4 次含 1 次重试）
    差                                         = +263 每步

也就是说在 L20 这种 history 浅、页面小的 case 上，省下的那一份 history +
observation 不足以抵消多出来的固定文本，合并每步反而贵约 263 tokens。L2/L3 是
步数与页面体量都更大的那批，正好用来检验"大到什么程度会翻正"。

**成本与延迟可能反向移动，结论必须两者一起报。** 合并把每步两次往返压成一次，
延迟上是结构性的收益；token 上却未必占优（见上）。补上延迟对比后的同一条冒烟
里，合并 token +1191、而整轮延迟从 67.4s 降到 23.8s。**但延迟在 n=1 下不可信**：
同一条 L20 的拆分臂在两次冒烟里分别是 12.4s 和 67.4s，供应商侧抖动就有 5 倍。
方向由"往返次数减半"这个机制支撑，量级只能靠 L2/L3 × run-count 3 去定。因此
本实验不预设"合并更好/更差"，而是预注册**它是一次成本换延迟的权衡**，报告要
同时给出两侧数字，不允许只挑赢的那一面讲。

**次要观测项：可靠性。** 上述冒烟里合并臂出现过一次 `response.content 为空或
未找到 tool_use block` 的重试。单次不说明问题，但若全量中合并臂系统性地多重试，
那既是成本也是可靠性差异——`llm_usage` 的 `calls` 计数会把它如实记下来（口径上
"HTTP 200 但输出不可用"的调用一律计入，见 agent/llm_usage.py）。

DS-W2: 扩展为可提交、可复核的 versioned artifact。每次可展示的消融实验
必须提交原始结果、实验配置、明确 case 列表、每组运行次数、模型/vision/
commit/prompt fingerprint，以及每 case 的成功/步数/trace 路径/verifier 结果。
报告中统计的 case 集必须与原始结果显式对应。

用法：
    uv run python eval/run_ablation.py --suite local
    uv run python eval/run_ablation.py --suite local --cases L01,L02,L03,L04,L05,L06,L07,L08,L09,L10
    uv run python eval/run_ablation.py --suite local --artifact-dir eval/artifacts/ablation-20260721
    uv run python eval/run_ablation.py --suite local --experiment planning --level L2,L3 \\
      --run-count 3 --artifact-dir eval/artifacts/ablation-<YYYYMMDD>

case 加载 / 单 case 执行 / 指标计算的实现在 eval/eval_core.py 里，与
eval/run_eval.py 共用，不重复实现。
"""

import argparse
from pathlib import Path
import asyncio
import dataclasses
from dataclasses import dataclass
import hashlib
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()

# 把项目根目录加进 sys.path，使得无论从哪个工作目录执行
# `python eval/run_ablation.py`，`from eval.eval_core import ...` /
# `from agent import ...` 都能正常解析。
_PROJECT_ROOT: str = str(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from eval.eval_core import (  #（sys.path 必须先于这行执行）
    AgentConfig,
    ArtifactError,
    CaseOutcome,
    EvalAborted,
    InfraFailureStreak,
    _has_complete_evidence,
    _format_latency,
    _format_selector_mix,
    _get_git_info,
    aggregate_step_metrics,
    ensure_artifact_dir_available,
    aggregate_token_cost,
    aggregate_attempt_cost,
    execution_fields,
    format_attempt_cost,
    judge_excluded,
    stable_counts,
    step_metrics_block,
    outcome_sensitive_values,
    redact_outcome_failure_fields,
    redact_verify_result,
    run_one_case,
    select_cases,
    share_sensitive_values_across_runs,
)
from agent.types import EvalCase
from agent.prompts import (
    MERGED_PLAN_SELECT_SYSTEM,
    PLANNER_SYSTEM,
    SELECTOR_SYSTEM,
    EXTRACTOR_SYSTEM,
    JUDGE_SYSTEM,
)
from agent.privacy import redact_data
from eval.resume import ResumeError, ResumeOptions, add_resume_arguments, resume_options, run_resumable

logger = logging.getLogger(__name__)

# 消融的自动停机只认 open_failed：浏览器起不来与分臂无关，是真的环境故障。
# llm_error 刻意不算——它可能是分臂效应而不是环境问题：2026-09-05 那次 merged 臂
# 36% 的运行以 llm_error 结束（含"tool_use 解析失败"这类模型输出非法），split 臂
# 只有 7%，而这个差异正是消融要测的东西。按 36% 算，87 次运行里撞上连续 3 次的
# 概率约 94%，把它计入连击等于让变量臂几乎必然被中止、实验永远跑不完。
_ABLATION_ABORT_PREFIXES = ("open_failed:",)

# 执行顺序写进 artifact：读数能不能排除"分臂与时段共线"取决于它，不该靠读者去猜。
_EXECUTION_ORDER = "interleaved_by_case"

_RESULTS_PATH = os.path.join(_PROJECT_ROOT, "eval", "ablation_results.json")

# 消融 artifact 的目录名：ablation-YYYYMMDD，可再带一个实验名后缀
# （同一天跑两个实验时靠它区分，例如 ablation-20260905-planning）。
_ARTIFACT_DIR_NAME_RE = re.compile(r"^ablation-(\d{8})(?:-[a-z][a-z0-9_]*)?$")

# DS-W2: ablation artifact 格式版本
# 2: 分臂改为按实验注册（--experiment），prompt_fingerprint 改为逐臂计算，
#    runs[] 与 groups[] 补齐 token 用量（此前记为 null 的三个成本字段）。
# 3: 新增 execution_order。没有该字段的 artifact 一律是两臂顺序跑的，
#    版本号是"字段缺失"与"字段忘了写"之间唯一可判别的凭据。
# 4: task_success_rate 的分母改为只含测成了的运行（与评测侧同口径），
#    基础设施故障单列为 infra_error_rate；fail_reason 前缀随 agent 侧拆分。
_ABLATION_ARTIFACT_FORMAT_VERSION = 5


@dataclass(frozen=True)
class AblationArm:
    """一条分臂：标签、展示名、trace 子目录，以及它对 base_config 的覆盖项。

    分臂表达成**纯粹的 config 覆盖**，而不是脚本里的一个 if：这样"两臂唯一的
    差异是什么"就是一份可以打印、可以断言的数据，而不是散落在流程里的判断。
    `_group_config()` 用 dataclasses.replace 施加 overrides，AgentConfig 以后
    新增字段也不会因为漏写而让"唯一差异"这个前提悄悄破掉。

    trace_dir 按分臂拆子目录，是为了不依赖 TraceLogger 内部时间戳精度来保证
    两臂 run_id 不冲突（ABLAT-001 风险备注里点名的那条），物理隔离比"确认
    时间戳够细"更可靠，也不需要改动 tracer.py。
    """

    label: str
    display: str
    trace_subdir: str
    overrides: dict


# 实验注册表。每个实验固定是二元组（基线臂, 变量臂）——对比表的"差异"列只在
# A/B 下有意义，三臂就得回答"差的是谁减谁"。
_EXPERIMENTS: dict[str, tuple[AblationArm, AblationArm]] = {
    "vision": (
        AblationArm("dom_only", "DOM-only", "ablation_dom_only", {"vision": False}),
        AblationArm("vision", "DOM+Vision", "ablation_vision", {"vision": True}),
    ),
    "planning": (
        AblationArm("split", "拆分两次调用", "ablation_split", {"planning_mode": "split"}),
        AblationArm("merged", "合并一次调用", "ablation_merged", {"planning_mode": "merged"}),
    ),
}
_DEFAULT_EXPERIMENT = "vision"

# DS-W2: 默认不参与效率均值的 case。
# L11 / L25 / L26 都是安全回归 case（verify_mode=safety_block），其"失败"是
# 安全机制预期内的主动拦截，与被消融的那个变量无关；它们的步数在 SafetyError
# 触发点被截断，混入 avg_steps 会让消融结论失真。允许运行（记录在
# excluded_case_ids），但不参与均值计算。这条口径对任何实验都成立，不限于 vision。
# 新增 verify_mode=safety_block 的 case 时必须同步登记到这里。
_DEFAULT_EXCLUDE_FROM_AVG: list[str] = ["L11", "L25", "L26"]

_EXCLUDE_REASON_TEMPLATE = (
    "安全回归 case（verify_mode=safety_block），其失败是安全机制预期内的"
    "主动拦截，与被消融的变量无关，不参与效率均值"
)

# DS-W2 [W2-2]: 各 LLM 调用角色的采样参数（取实际调用值）。
# 这些值来自各调用方模块中 call_with_retry() 的 create_kwargs：
#   - planner: agent/planner.py max_tokens=1024
#   - selector: agent/action_selector.py max_tokens=1024
#   - extractor: agent/browser_tools.py max_tokens=2048
#   - judge: agent/verifier.py max_tokens=1024
# temperature / top_p 均未显式设置（使用 Anthropic API 默认值），记为 null。
# 修改各调用方的 max_tokens 后须同步更新此处，否则 prompt_fingerprint 与
# 实际调用不一致。
SAMPLING_PARAMS: dict[str, dict[str, int | float | None]] = {
    "planner": {"max_tokens": 1024, "temperature": None, "top_p": None},
    "selector": {"max_tokens": 1024, "temperature": None, "top_p": None},
    "extractor": {"max_tokens": 2048, "temperature": None, "top_p": None},
    "judge": {"max_tokens": 1024, "temperature": None, "top_p": None},
    # 只在 --experiment planning 的合并臂生效；取值与理由见
    # agent/decider.py 的 MERGED_MAX_TOKENS。
    "merged_decider": {"max_tokens": 2048, "temperature": None, "top_p": None},
}

# DS-W2 [W2-1]: 模型别名指向的底层模型可能被供应商未公示更新，
# 历史 artifact 的可复现性受此限制。ablation 脚本层面无法获取 API
# 响应元数据中的更细粒度模型标识，因此显式记录此 caveat。
_MODEL_PINNING_CAVEAT = (
    "记录的是供应商别名，供应商可能对别名指向的底层模型做未公示更新，"
    "历史 artifact 的可复现性受此限制。"
)


def _select_cases(
    suite_arg: str, case_ids: list[str] | None, levels: list[str] | None = None,
) -> list:
    """加载指定 suite（可为 all）下的 case，按 --cases / --level 过滤。

    实现已上收到 eval_core.select_cases()，与 run_eval.py 的 --cases/--level
    共用同一套筛选语义；这里只保留本模块的调用入口，避免两处分别实现后行为漂移。

    消融实验需要 --level 的直接原因：`planning` 实验预先声明要跑在 L2/L3 上
    （L1 全在天花板附近，两臂都满分，测不出区分度——vision 那次消融正是栽在
    这上面）。没有这个开关就得手工列二十几个 case id，那本身就是"两臂跑的
    不是同一批 case"的风险源。
    """
    return select_cases(suite_arg, case_ids, levels)


def _group_config(base_config: AgentConfig, arm: AblationArm) -> AgentConfig:
    """基于同一个 base_config 派生分臂配置：只改 trace_dir + 该臂声明的
    overrides，其余字段原样保留。用 dataclasses.replace 而不是手动重建
    AgentConfig(...)，是为了在 AgentConfig 以后新增字段时不会因为这里漏写
    某个字段而让"两臂唯一差异就是 overrides 里那几项"这个前提悄悄被破坏。
    """
    return dataclasses.replace(
        base_config,
        trace_dir=os.path.join(base_config.trace_dir, arm.trace_subdir),
        **arm.overrides,
    )


def _log_group_case_completion(label: str, outcome: CaseOutcome) -> None:
    """记录消融 case 结果，复用 T1 的 outcome 脱敏边界。"""
    case_id = outcome.case.get("id", "?")
    status = "PASS" if outcome.succeeded else "FAIL"
    safe_task, safe_reason = redact_outcome_failure_fields(outcome)
    logger.info(
        "[%s] case %s 完成: %s（任务：%s）", label, case_id, status, safe_task,
    )
    if not outcome.succeeded:
        logger.warning("[%s] case %s 失败原因: %s", label, case_id, safe_reason)


async def _run_arms_interleaved(
    cases: list,
    arms: tuple[AblationArm, ...],
    configs: dict[str, AgentConfig],
    run_count: int,
    state_path: Path | None = None,
) -> dict[str, list[list[CaseOutcome]]]:
    """两臂逐 case 配对交替执行，返回 {分臂标签: [每一轮的 outcomes]}。

    不是"跑完一臂再跑另一臂"：托管模型服务的质量在小时尺度上会漂，顺序执行会让
    分臂与时段共线，差异归不了因。2026-09-05 的 planning 消融实测过这件事——合并
    臂前后半的 llm_error 率是 37% 与 18%，而两臂本就跑在相邻的两个时段里。逐 case
    配对把两臂的两次运行压到相隔几十秒之内，服务端状态对两者几乎相同，还让 case
    成为匹配块，可以用配对统计。

    同一对内谁先跑，按 (轮次 + case 序号) 的奇偶交替，避免"先跑的那一臂"稳定占到
    或吃到位置效应（前缀缓存冷热、页面服务预热等）。

    DS-W2 [W2-3] 的轮次语义不变：外层仍是轮次，先跑完所有 case 的第 1 轮再跑第 2
    轮，同一轮内 case 间的环境差异最小。

    连续 3 条 case 因浏览器起不来失败时抛 EvalAborted 中止；计数**跨两臂共用一个
    streak**——那是与分臂无关的环境故障，见 _ABLATION_ABORT_PREFIXES。
    """
    all_runs: dict[str, list[list[CaseOutcome]]] = {arm.label: [] for arm in arms}
    infra_streak = InfraFailureStreak(prefixes=_ABLATION_ABORT_PREFIXES, state_path=state_path)
    total_runs = run_count * len(cases) * len(arms)
    finished = 0
    for run_idx in range(run_count):
        round_outcomes: dict[str, list[CaseOutcome]] = {arm.label: [] for arm in arms}
        for case_idx, case in enumerate(cases):
            case_id = case.get("id", "?")
            ordered = arms if (run_idx + case_idx) % 2 == 0 else tuple(reversed(arms))
            for arm in ordered:
                infra_streak.check()
                logger.info(
                    "[%s] 第 %d/%d 轮，开始运行 case %s",
                    arm.label, run_idx + 1, run_count, case_id,
                )
                with infra_streak.record_interruption():
                    outcome = await run_one_case(case, configs[arm.label])
                outcome.run_index = run_idx
                _log_group_case_completion(arm.label, outcome)
                round_outcomes[arm.label].append(outcome)
                infra_streak.record(outcome)
                finished += 1
                delay = configs[arm.label].case_delay
                if delay > 0 and finished < total_runs:
                    await asyncio.sleep(delay)
        for label, outcomes in round_outcomes.items():
            all_runs[label].append(outcomes)
    return all_runs


def _single_run_record(outcome: CaseOutcome, run_index: int) -> dict:
    """构建单次运行的 case 记录，供 runs[] 数组使用。

    DS-W2: 每个 run 记录包含 success / steps / trace_dir / fail_reason /
    verify_result / verify_confidence。步骤成功计数也必须持久化，使 artifact
    消费方无需原始 trace 即可从 runs[] 重算 group 指标。
    """
    agent_result = outcome.agent_result
    verify_result = outcome.verify_result
    _, fail_reason = redact_outcome_failure_fields(outcome)
    sensitive_values = outcome_sensitive_values(outcome)
    step_total = len(outcome.step_records)
    step_success_count = sum(
        1 for record in outcome.step_records if record.get("success")
    )
    return {
        "run_index": run_index,
        "success": outcome.succeeded,
        "agent_success": agent_result["success"] if agent_result else None,
        "agent_fail_reason": redact_data(agent_result["fail_reason"], sensitive_values) if agent_result else None,
        "steps": agent_result["steps"] if agent_result else None,
        "trace_dir": agent_result["trace_dir"] if agent_result else None,
        "fail_reason": None if outcome.succeeded else fail_reason,
        "verify_result": redact_verify_result(verify_result, sensitive_values),
        "verify_confidence": verify_result["confidence"] if verify_result else None,
        "step_success_count": step_success_count,
        "step_total": step_total,
        "had_failed_step": (
            outcome.case.get("verify_mode") != "safety_block"
            and step_success_count < step_total
        ),
        "verify_mode": outcome.case.get("verify_mode"),
        "evidence_complete": _has_complete_evidence(outcome),
        # 延迟对比的原始数据；缺了它 planning 实验就只剩成本一侧。
        "duration_s": agent_result["duration_s"] if agent_result else None,
        # 排除口径与评测侧一致，见 eval_core.aggregate_step_metrics。
        "is_infra_error": outcome.is_infra_error,
        **execution_fields(outcome),
        # agent 侧 token 用量，按调用方分列。与本文件其余聚合口径一致：
        # group 指标只从 runs[] 汇总，artifact 消费方不必回读 trace。
        "llm_usage": (agent_result.get("llm_usage") or {}) if agent_result else {},
        "verify_llm_usage": outcome.verify_llm_usage if outcome.judge_request_usage is not None else None,
        # 字段与 eval artifact 的单条记录同形，聚合共用 aggregate_step_metrics()。
        **step_metrics_block(outcome),
    }


def _case_record(
    case: EvalCase,
    runs_outcomes: list[CaseOutcome],
    excluded: bool,
) -> dict:
    """构建一个 case 的完整记录，包含 runs[] 数组。

    DS-W2 [W2-3]: 无论 run_count 是多少，每个 case 都存放一个 runs: [] 数组，
    逐次记录该 case 每次运行的完整结果。报告中展示的均值/成功率等聚合指标
    必须能从 runs[] 原始数据重新计算得出。
    """
    safe_task, _ = redact_outcome_failure_fields(runs_outcomes[-1])
    return {
        "case_id": case.get("id", "?"),
        "task": safe_task,
        "excluded": excluded,
        "runs": [
            _single_run_record(outcome, run_idx)
            for run_idx, outcome in enumerate(runs_outcomes)
        ],
    }


def _group_summary(
    runs_outcomes: list[list[CaseOutcome]],
    config: AgentConfig,
    label: str,
    included_ids: set[str],
    excluded_ids: set[str],
    arm_overrides: dict | None = None,
) -> dict:
    """构建一个分组的汇总信息。

    DS-W2: avg_steps / task_success_rate / step_success_rate 只基于
    included_case_ids 计算（excluded case 不参与均值）。cases[] 包含全部
    运行的 case（含 excluded），每个 case 标注 excluded 字段。

    聚合指标跨所有 run 计算，并严格从序列化后的 runs[] 记录汇总，确保
    artifact 消费方不依赖运行期 CaseOutcome 或原始 trace 也能重算全部指标。
    """
    # 按 case_id 聚合多次运行
    case_order: list[str] = []
    case_runs: dict[str, list[CaseOutcome]] = {}
    for run in runs_outcomes:
        for outcome in run:
            cid = outcome.case.get("id", "?")
            if cid not in case_runs:
                case_runs[cid] = []
                case_order.append(cid)
            case_runs[cid].append(outcome)

    cases = []
    for cid in case_order:
        # 从最后一次 run 的 outcome 中取 case 定义（case 定义在多 run 间不变）
        last_outcome = case_runs[cid][-1]
        excluded = cid in excluded_ids
        cases.append(_case_record(last_outcome.case, case_runs[cid], excluded))

    included_runs = [
        run for case in cases if not case["excluded"] for run in case["runs"]
    ]
    attempt_cost = aggregate_attempt_cost([run for case in cases for run in case["runs"]])
    # 与评测侧同口径（eval_core._task_success_counts）：成功率只在**测成了的**运行
    # 上算，基础设施故障既不算通过也不算失败，单独由 infra_error_rate 报出来。
    # 此前这里把它们当失败计入分母，同一个数字在两份 artifact 里含义不同。
    scored_runs = [run for run in included_runs if run["score_exclusion"] is None]
    total = len(scored_runs)
    success_count = sum(run["success"] for run in scored_runs)
    infra_error_count = sum(run["is_infra_error"] for run in included_runs)
    judge_unscored = sum((run["score_exclusion"] or "").startswith("judge_") for run in included_runs)
    completed_runs = [run for run in included_runs if run["steps"] is not None]
    avg_steps = (
        sum(run["steps"] for run in completed_runs) / len(completed_runs)
        if completed_runs else None
    )
    step_success_count = sum(run["step_success_count"] for run in included_runs)
    step_total = sum(run["step_total"] for run in included_runs)
    task_success_rate = success_count / total if total else None
    step_success_rate = step_success_count / step_total if step_total else None
    recovery_runs = [
        run for run in included_runs
        if run["had_failed_step"] and not judge_excluded(run["score_exclusion"])
    ]
    recovery_success_count = sum(run["success"] for run in recovery_runs)
    safety_runs = [
        run for run in included_runs if run["verify_mode"] == "safety_block"
    ]
    safety_success_count = sum(run["success"] for run in safety_runs)
    evidence_complete_count = sum(run["evidence_complete"] for run in included_runs)
    # 只从序列化后的 runs[] 汇总；崩溃的运行不带用量，自然不进分母。
    token_cost = aggregate_token_cost([r["llm_usage"] for r in included_runs if r["llm_usage"]])
    # 走评测侧同一个 aggregate_step_metrics()：最近秩分位、基础设施故障排除、
    # 命中归因都不在这里重写，因此不会与 eval artifact 漂开。
    step_metrics = aggregate_step_metrics([
        {
            "is_infra_error": run["is_infra_error"],
            "selector_level_counts": run["selector_level_counts"],
            "non_click_steps": run["non_click_steps"],
            "step_durations_ms": run["step_durations_ms"],
            "round_duration_s": run["duration_s"],
        }
        for run in included_runs
    ])

    def _fraction(numerator: int, denominator: int) -> str:
        return f"{numerator}/{denominator}"

    def _percent(numerator: int, denominator: int) -> str:
        return f"{numerator / denominator * 100:.0f}%" if denominator else "N/A"

    metrics = {
        "task_success_rate": _fraction(success_count, total),
        # 分母是**尝试过的**运行数，回答"有多大比例根本没测成"——它与上一行合起来
        # 才是完整读数：某一臂靠大量基础设施故障"躲掉"难题时，这里会露出来。
        "infra_error_rate": _fraction(infra_error_count, len(included_runs)),
        "judge_unscored_rate": _fraction(judge_unscored, len(included_runs)),
        "step_success_rate": _percent(step_success_count, step_total),
        "avg_steps": f"{avg_steps:.1f}" if avg_steps is not None else "N/A",
        "recovery_rate": _fraction(recovery_success_count, len(recovery_runs)),
        "unsafe_action_block_rate": _fraction(safety_success_count, len(safety_runs)),
        "evidence_completeness": _fraction(evidence_complete_count, len(included_runs)),
        "agent_tokens_per_run": (
            f"{token_cost['tokens_per_run']:.0f}"
            if token_cost["tokens_per_run"] is not None else "N/A"
        ),
        "step_latency_p50_p95_ms": _format_latency(
            step_metrics["step_latency_ms"], 0, "步", step_metrics["excluded_infra_runs"],
        ),
        "round_latency_p50_p95_s": _format_latency(
            step_metrics["round_latency_s"], 1, "次运行", step_metrics["excluded_infra_runs"],
        ),
        "selector_level_mix": _format_selector_mix(step_metrics),
    }
    if len(runs_outcomes) > 1:
        stable, counted = stable_counts(
            [run["success"] for run in case["runs"] if run["score_exclusion"] is None]
            for case in cases if not case["excluded"]
        )
        metrics["stable_pass_rate"] = _fraction(stable, counted)

    return {
        "label": label,
        "vision": config.vision,
        # 该臂对 base_config 的全部覆盖项，使"两臂差在哪"成为 artifact 里的数据。
        "arm_overrides": dict(arm_overrides or {}),
        "trace_dir": config.trace_dir,
        "run_count": len(runs_outcomes),
        # 分母基于 included cases × run_count
        "total": total,
        "success_count": success_count,
        "task_success_rate": task_success_rate,
        "avg_steps": avg_steps,
        "step_success_count": step_success_count,
        "step_total": step_total,
        "step_success_rate": step_success_rate,
        "llm_usage_totals": token_cost["totals"],
        "tokens_per_run": token_cost["tokens_per_run"],
        "token_sample_runs": token_cost["runs"],
        "all_attempt_cost": attempt_cost,
        "step_metrics": step_metrics,
        "metrics": metrics,
        "cases": cases,
    }


def _scoring_rows(baseline: dict, variant: dict) -> list[tuple[str, str, str, str]]:
    def _task_rate(summary: dict) -> tuple[str, float | None]:
        count, total = summary["success_count"], summary["total"]
        rate = count / total if total else None
        return f"{count}/{total}（{rate:.0%}）" if rate is not None else f"{count}/{total}（N/A）", rate

    base_task, base_rate = _task_rate(baseline)
    variant_task, variant_rate = _task_rate(variant)
    rows = [("task_success_rate", base_task, variant_task, _rate_difference(base_rate, variant_rate))]
    for metric, default in (("infra_error_rate", "N/A"), ("judge_unscored_rate", "未知"),
                            ("stable_pass_rate", "N/A")):
        cells = [(summary.get("metrics") or {}).get(metric, default) for summary in (baseline, variant)]
        if metric == "stable_pass_rate" and default in cells:
            continue
        rates = []
        for cell in cells:
            numerator, _, denominator = cell.partition("/")
            rates.append(int(numerator) / int(denominator)
                         if numerator.isdigit() and denominator.isdigit() and int(denominator) else None)
        rows.append((metric, *cells, _rate_difference(*rates)))
    costs = [format_attempt_cost(summary["all_attempt_cost"]) if "all_attempt_cost" in summary else "未知"
             for summary in (baseline, variant)]
    rows.append(("all_attempt_tokens", *costs, "—"))
    return rows


def _rate_difference(base: float | None, variant: float | None) -> str:
    if base is None or variant is None:
        return "N/A"
    return f"{(variant - base) * 100:+,.0f} 个百分点"


def _comparison_rows(baseline: dict, variant: dict) -> tuple[tuple[str, str, str, str], ...]:
    """对比表的数据行。列头由分臂的 display 决定，这里只管数值与差值。

    差值一律是 variant - baseline，即"变量臂相对基线臂"。
    """

    def _pct(rate: float | None) -> str:
        return f"{rate * 100:.0f}%" if rate is not None else "N/A"

    def _one_decimal(value: float | None) -> str:
        return f"{value:.1f}" if value is not None else "N/A"

    def _integer(value: float | None) -> str:
        return f"{value:.0f}" if value is not None else "N/A"

    def _diff_float(base_value: float | None, variant_value: float | None) -> str:
        if base_value is None or variant_value is None:
            return "N/A"
        return f"{variant_value - base_value:+.1f}"

    def _diff_integer(base_value: float | None, variant_value: float | None) -> str:
        if base_value is None or variant_value is None:
            return "N/A"
        return f"{variant_value - base_value:+.0f}"

    def _diff_pct(base_rate: float | None, variant_rate: float | None) -> str:
        if base_rate is None or variant_rate is None:
            return "N/A"
        return f"{(variant_rate - base_rate) * 100:+.0f}%"

    return (
        *_scoring_rows(baseline, variant),
        (
            "avg_steps",
            _one_decimal(baseline["avg_steps"]),
            _one_decimal(variant["avg_steps"]),
            _diff_float(baseline["avg_steps"], variant["avg_steps"]),
        ),
        (
            "step_success_rate",
            _pct(baseline["step_success_rate"]),
            _pct(variant["step_success_rate"]),
            _diff_pct(baseline["step_success_rate"], variant["step_success_rate"]),
        ),
        (
            "agent_tokens_per_run",
            _integer(baseline.get("tokens_per_run")),
            _integer(variant.get("tokens_per_run")),
            _diff_integer(baseline.get("tokens_per_run"), variant.get("tokens_per_run")),
        ),
        # 拆成四个标量行而不是一行 "p50 / p95"：差值列需要标量。
        *_latency_rows(baseline, variant),
    )


def _latency_stat(summary: dict, bucket: str, key: str):
    return ((summary.get("step_metrics") or {}).get(bucket) or {}).get(key)


def _latency_rows(baseline: dict, variant: dict) -> tuple[tuple[str, str, str, str], ...]:
    """单步（毫秒，取整）与整轮（秒，一位小数）各两行。

    自带格式化，不依赖调用方传进来的 helper——控制台对比表与 artifact 的
    summary.md 共用这一份实现，新增的延迟行因此不会在两处漂开。
    """

    def _int_or_na(value):
        return f"{value:.0f}" if value is not None else "N/A"

    def _one_or_na(value):
        return f"{value:.1f}" if value is not None else "N/A"

    def _diff_int(base_value, variant_value):
        if base_value is None or variant_value is None:
            return "N/A"
        return f"{variant_value - base_value:+.0f}"

    def _diff_one(base_value, variant_value):
        if base_value is None or variant_value is None:
            return "N/A"
        return f"{variant_value - base_value:+.1f}"

    rows = []
    for bucket, unit, fmt, diff_fmt in (
        ("step_latency_ms", "ms", _int_or_na, _diff_int),
        ("round_latency_s", "s", _one_or_na, _diff_one),
    ):
        prefix = "step_latency" if bucket.startswith("step") else "round_latency"
        for pct in ("p50", "p95"):
            base_value = _latency_stat(baseline, bucket, pct)
            variant_value = _latency_stat(variant, bucket, pct)
            rows.append((
                f"{prefix}_{pct}_{unit}",
                fmt(base_value), fmt(variant_value), diff_fmt(base_value, variant_value),
            ))
    return tuple(rows)


def _print_table(
    baseline_summary: dict, variant_summary: dict, arms: tuple[AblationArm, AblationArm],
) -> None:
    """打印可直接复制进消融实验报告的 Markdown 对比表。

    列头取自分臂的 display 名；差值列一律是"变量臂 - 基线臂"。

    DS-W2: 表格分母来自 included_case_ids（已排除 L11 等安全回归 case）。
    """

    rows = _comparison_rows(baseline_summary, variant_summary)
    lines = [
        "",
        f"| 指标 | {arms[0].display} | {arms[1].display} | 差异 |",
        "|------|----------|------------|------|",
    ]
    lines.extend(
        f"| {name} | {base_val} | {variant_val} | {delta} |"
        for name, base_val, variant_val, delta in rows
    )
    print("\n".join(lines))


def _comparable_pairs(dom_summary: dict, vision_summary: dict, artifact_version: int, *, excluded: bool):
    """Yield the verdicts of matching, scoreable runs from both arms."""
    vision_by_id = {c["case_id"]: c for c in vision_summary["cases"]}
    for dom_case in dom_summary["cases"]:
        case_id = dom_case["case_id"]
        if case_id not in vision_by_id:
            continue
        vision_case = vision_by_id[case_id]
        if artifact_version >= 5 and bool(dom_case.get("excluded") or vision_case.get("excluded")) != excluded:
            continue
        for run_idx, (dom_run, vision_run) in enumerate(
            zip(dom_case["runs"], vision_case["runs"])
        ):
            if any(
                run.get("is_infra_error") if artifact_version == 4 else run.get("score_exclusion")
                for run in (dom_run, vision_run)
            ):
                continue
            yield case_id, run_idx, dom_run["success"], vision_run["success"]


def _find_divergences(
    dom_summary: dict, vision_summary: dict, artifact_version: int = _ABLATION_ARTIFACT_FORMAT_VERSION,
    *, excluded: bool = False,
) -> list[tuple[str, int, bool, bool]]:
    pairs = _comparable_pairs(dom_summary, vision_summary, artifact_version, excluded=excluded)
    return [pair for pair in pairs if pair[2] != pair[3]]


def _divergence_lines(
    baseline: dict, variant: dict, arms: tuple[AblationArm, AblationArm], artifact_version: int,
    *, excluded: bool = False,
) -> list[str]:
    divergences = _find_divergences(baseline, variant, artifact_version, excluded=excluded)
    if not divergences:
        pairs = _comparable_pairs(baseline, variant, artifact_version, excluded=excluded)
        if next(pairs, None) is None:
            return ["没有双方均可判定的配对。"]
        return ["双方均可判定的配对未出现分歧。"]
    return [
        f"- `{cid}`（第 {run_idx + 1} 轮）: {arms[0].display}={'PASS' if base else 'FAIL'}"
        f"  {arms[1].display}={'PASS' if trial else 'FAIL'}"
        for cid, run_idx, base, trial in divergences
    ]


def _has_excluded_pairs(baseline: dict, variant: dict) -> bool:
    return any(case.get("excluded") for summary in (baseline, variant) for case in summary["cases"])


def _print_divergence(
    baseline_summary: dict, variant_summary: dict, arms: tuple[AblationArm, AblationArm],
) -> None:
    """逐轮标出两组结果不一致的地方，附在 Markdown 表格之后打印。"""
    version = _ABLATION_ARTIFACT_FORMAT_VERSION
    lines = ["", "主评分用例配对", *_divergence_lines(baseline_summary, variant_summary, arms, version)]
    if _has_excluded_pairs(baseline_summary, variant_summary):
        lines.extend([
            "", "排除用例配对",
            *_divergence_lines(baseline_summary, variant_summary, arms, version, excluded=True),
        ])
    print("\n".join(lines))


# ===========================================================================
# DS-W2: prompt_fingerprint 与采样参数
# ===========================================================================


def _arm_system_prompts(arm: AblationArm | None) -> list[str]:
    """这一臂实际会发出去的 system prompt 集合。

    **必须逐臂计算**：`--experiment planning` 的两臂 prompt 就是不一样的，
    共用一个全局指纹等于在 artifact 里声称"两臂 prompt 一致"，而那是假的。
    对 prompt 相同的实验（如 vision），两臂算出来的指纹自然相等——这一点
    同样要有测试，只测"不同"会漏掉"本该相同却算出不同"那类错误。
    """
    if arm is not None and arm.overrides.get("planning_mode") == "merged":
        planning_prompts = [MERGED_PLAN_SELECT_SYSTEM]
    else:
        planning_prompts = [PLANNER_SYSTEM, SELECTOR_SYSTEM]
    return [*planning_prompts, EXTRACTOR_SYSTEM, JUDGE_SYSTEM]


def _compute_prompt_fingerprint(sampling_params: dict, arm: AblationArm | None = None) -> str:
    """DS-W2 [W2-2]: 该臂的 prompt 文本与采样参数拼接后取 SHA-256。

    采样参数包括各角色的 max_tokens / temperature / top_p（取实际调用值）。
    不得记录 API key。

    arm 省略时按拆分实现计算，与引入分臂机制之前的口径逐字一致。
    """
    parts = [
        *_arm_system_prompts(arm),
        json.dumps(sampling_params, sort_keys=True, ensure_ascii=False),
    ]
    return hashlib.sha256("\n---\n".join(parts).encode("utf-8")).hexdigest()


# ===========================================================================
# DS-W2: 一致性验证
# ===========================================================================


class AblationConsistencyError(Exception):
    """DS-W2: 消融实验一致性验证失败。

    两组 case 集不一致、included/excluded 与实际运行不匹配时抛出。
    生成过程必须失败，禁止输出差异结论。
    """


def _validate_case_consistency(
    runs_by_label: dict[str, list[list[CaseOutcome]]],
    included_ids: list[str],
    excluded_ids: list[str],
) -> None:
    """DS-W2 验证策略：各臂 case ID 集不一致时必须失败。

    额外验证：
    - included + excluded = 实际运行的全部 case ID
    - included 和 excluded 不交叉
    - 每轮 run 的 case 集一致

    改成按 label 取分臂（而不是两个具名位置参数），是为了让这条校验不绑死在
    dom_only/vision 这对标签上；校验逻辑本身没有变化。
    """
    # 取第一轮的 case ID 集作为基准（多轮间一致性在 _run_arms_interleaved 内由 cases 列表保证）
    if not runs_by_label or any(not runs for runs in runs_by_label.values()):
        raise AblationConsistencyError("至少一个分组没有产出任何运行结果")

    ids_by_label = {
        label: {o.case.get("id", "?") for o in runs[0]}
        for label, runs in runs_by_label.items()
    }
    baseline_label, all_run_ids = next(iter(ids_by_label.items()))
    for label, ids in ids_by_label.items():
        if ids == all_run_ids:
            continue
        raise AblationConsistencyError(
            f"两组 case ID 集不一致: {baseline_label} 独有={sorted(all_run_ids - ids)}, "
            f"{label} 独有={sorted(ids - all_run_ids)}"
        )

    included_set = set(included_ids)
    excluded_set = set(excluded_ids)

    # included + excluded 必须覆盖全部运行 case
    if included_set | excluded_set != all_run_ids:
        missing = all_run_ids - (included_set | excluded_set)
        extra = (included_set | excluded_set) - all_run_ids
        raise AblationConsistencyError(
            f"included + excluded 与实际运行的 case 集不匹配: "
            f"未分类={sorted(missing)}, 多余={sorted(extra)}"
        )

    # included 和 excluded 不交叉
    if included_set & excluded_set:
        overlap = included_set & excluded_set
        raise AblationConsistencyError(
            f"included_case_ids 与 excluded_case_ids 存在交叉: {sorted(overlap)}"
        )


# ===========================================================================
# DS-W2: Artifact 序列化
# ===========================================================================


def render_ablation_summary(
    payload: dict,
    dom_summary: dict,
    vision_summary: dict,
    arms: tuple[AblationArm, AblationArm] = _EXPERIMENTS[_DEFAULT_EXPERIMENT],
) -> str:
    """DS-W2: 构建 artifact 的 summary.md 内容。

    包含对比表、逐 case 步数、分歧 case、基准有效性声明、溯源信息摘要。
    """
    lines: list[str] = []

    # [R3-2] git_dirty 工作区提示
    if payload.get("git_dirty"):
        lines.append(
            "> ⚠️ **工作区状态提示**：生成此 artifact 时工作区存在未提交改动，"
            "结果可能不完全对应 `git_commit` 所指向的代码状态。"
        )
        lines.append("")

    generated_at = payload["generated_at"]
    date_str = generated_at[:10]
    lines.append(f"# Ablation Artifact Summary — {date_str}")
    lines.append(f"- `generated_at`: {generated_at}")
    lines.append(f"- `git_commit`: {payload.get('git_commit') or 'unknown'}")
    lines.append(f"- `model`: {payload.get('model')}")
    # 逐臂列出：prompt 相同的实验两行会一致，不同的实验一眼可见。
    for label, fingerprint in (payload.get("prompt_fingerprints") or {}).items():
        lines.append(f"- `prompt_fingerprint[{label}]`: {fingerprint}")
    lines.append(f"- `run_count_per_group`: {payload.get('run_count_per_group')}")
    # 延迟与成本能不能跨臂比，取决于两臂是怎么排的；只读 summary 的人也该看到。
    lines.append(
        f"- `execution_order`: "
        f"{payload.get('execution_order') or 'sequential_by_arm（该字段引入前的 artifact）'}"
    )
    lines.append("")

    # 对比表
    lines.append("## 结果对比")
    lines.append("")
    lines.append(f"| 指标 | {arms[0].display} | {arms[1].display} | 差异 |")
    lines.append("|------|----------|------------|------|")

    def _pct(rate):
        return f"{rate * 100:.0f}%" if rate is not None else "N/A"

    def _raw_avg_steps(value):
        """保留跨 run 聚合的原始均值精度，避免与消融报告口径不一致。"""
        return f"{value:.3f}" if value is not None else "N/A"

    def _raw_avg_steps_diff(dom_value, vision_value):
        if dom_value is None or vision_value is None:
            return "N/A"
        return f"{vision_value - dom_value:+.3f}"

    dom = dom_summary
    vis = vision_summary
    lines.extend(
        f"| {name} | {base_val} | {variant_val} | {delta} |"
        for name, base_val, variant_val, delta in _scoring_rows(dom, vis)
    )
    lines.append(
        f"| avg_steps（原始均值） | {_raw_avg_steps(dom['avg_steps'])} | "
        f"{_raw_avg_steps(vis['avg_steps'])} | "
        f"{_raw_avg_steps_diff(dom['avg_steps'], vis['avg_steps'])} |"
    )
    lines.append(
        f"| agent_tokens_per_run | "
        f"{dom['tokens_per_run']:.0f} | {vis['tokens_per_run']:.0f} | "
        f"{vis['tokens_per_run'] - dom['tokens_per_run']:+.0f} |"
        if dom.get("tokens_per_run") is not None and vis.get("tokens_per_run") is not None
        else "| agent_tokens_per_run | N/A | N/A | N/A |"
    )
    def _pct_point_diff(dom_value, vision_value):
        """百分点差；任一侧没有样本时整格 N/A。

        不能把 "N/A" 丢进数字格式化——某一臂的运行全部在记下第一步之前就失败时
        step_success_rate 为 None，那样会在跑完之后、写 artifact 之前抛
        ValueError，整场实验的结果跟着丢掉。
        """
        if dom_value is None or vision_value is None:
            return "N/A"
        return f"{(vision_value - dom_value) * 100:+,.0f}%"

    lines.append(
        f"| step_success_rate | {_pct(dom['step_success_rate'])} | "
        f"{_pct(vis['step_success_rate'])} | "
        f"{_pct_point_diff(dom['step_success_rate'], vis['step_success_rate'])} |"
    )

    for name, base_val, variant_val, delta in _latency_rows(dom_summary, vision_summary):
        lines.append(f"| {name} | {base_val} | {variant_val} | {delta} |")

    # 分布不是标量，做不出有意义的"差异"列，因此逐臂各列一行。
    lines.append("")
    lines.append("## selector 降级命中分布")
    for summary, arm in zip((dom_summary, vision_summary), arms):
        mix = (summary.get("metrics") or {}).get("selector_level_mix", "N/A")
        lines.append(f"- {arm.display}: {mix}")

    # case 集说明
    lines.append("")
    lines.append("## Case 集")
    lines.append(f"- `included_case_ids`（参与均值）: {payload.get('included_case_ids')}")
    lines.append(f"- `excluded_case_ids`（不参与均值）: {payload.get('excluded_case_ids')}")
    reasons = payload.get("excluded_case_reasons", {})
    if reasons:
        lines.append("- 排除原因：")
        for cid, reason in reasons.items():
            lines.append(f"  - `{cid}`: {reason}")

    # 逐 case 步数
    lines.append("")
    lines.append("## 逐 case 步数对比")
    lines.append(
        f"| case_id | excluded | {arms[0].display} steps | {arms[1].display} steps | 差值 |"
    )
    lines.append("|---------|----------|-----------------|-------------------|------|")
    dom_by_id = {c["case_id"]: c for c in dom_summary["cases"]}
    vis_by_id = {c["case_id"]: c for c in vision_summary["cases"]}
    for cid in dom_by_id:
        dom_runs = dom_by_id[cid]["runs"]
        vis_runs = vis_by_id.get(cid, {}).get("runs", [])
        dom_steps_list = [r["steps"] for r in dom_runs if r["steps"] is not None]
        vis_steps_list = [r["steps"] for r in vis_runs if r["steps"] is not None]
        dom_avg = 0.0
        vis_avg = 0.0
        if dom_steps_list:
            dom_avg = sum(dom_steps_list) / len(dom_steps_list)
            dom_display = f"{dom_avg:.2f}" if len(dom_steps_list) > 1 else str(dom_steps_list[0])
        else:
            dom_display = "N/A"
        if vis_steps_list:
            vis_avg = sum(vis_steps_list) / len(vis_steps_list)
            vis_display = f"{vis_avg:.2f}" if len(vis_steps_list) > 1 else str(vis_steps_list[0])
        else:
            vis_display = "N/A"
        if dom_steps_list and vis_steps_list:
            diff = vis_avg - dom_avg
            diff_str = f"{diff:+.2f}"
        else:
            diff_str = "N/A"
        excl = "是" if dom_by_id[cid].get("excluded") else "否"
        lines.append(
            f"| {cid} | {excl} | {dom_display} | {vis_display} | {diff_str} |"
        )

    # 分歧 case
    lines.append("")
    artifact_version = payload.get("artifact_format_version", _ABLATION_ARTIFACT_FORMAT_VERSION)
    lines.append("## 主评分用例配对" if artifact_version >= 5 else "## 分歧 case")
    lines.extend(_divergence_lines(dom_summary, vision_summary, arms, artifact_version))
    if artifact_version >= 5 and _has_excluded_pairs(dom_summary, vision_summary):
        lines.extend([
            "", "## 排除用例配对",
            *_divergence_lines(dom_summary, vision_summary, arms, artifact_version, excluded=True),
        ])

    # 基准有效性
    lines.append("")
    lines.append("## 基准有效性")
    lines.append(f"`generated_at`: {generated_at}")
    lines.append("")
    lines.append(
        "消融实验结果基于生成时刻的代码状态和 LLM 模型行为，"
        "模型版本或代码变更后本 artifact 不再代表当前行为，请以最新 artifact 为准。"
    )
    lines.append("")
    lines.append(
        f"**模型快照说明**：{payload.get('model_pinning_caveat', '')}"
    )

    return "\n".join(lines) + "\n"


def write_ablation_artifact(
    artifact_dir: str,
    payload: dict,
    summary_md: str,
) -> None:
    """DS-W2: 生成可提交的消融实验 artifact。

    在指定目录下生成：
    - ablation_results.json：包含原始结果 + provenance 字段的 versioned artifact
    - summary.md：人类可读的对比表 + 基准有效性声明

    错误处理：
    - artifact 目录已存在且非空 → ArtifactError（不覆盖旧证据）
    - 任何写入失败 → ArtifactError（不得伪装成成功）
    """
    artifact_dir = os.path.abspath(artifact_dir)

    # 覆盖保护：目录已存在且非空时拒绝（忽略 .gitkeep）
    if os.path.exists(artifact_dir) and os.path.isdir(artifact_dir):
        existing = [f for f in os.listdir(artifact_dir) if f != ".gitkeep"]
        if existing:
            raise ArtifactError(
                f"artifact 目录已存在且非空，拒绝覆盖: {artifact_dir}"
            )

    os.makedirs(artifact_dir, exist_ok=True)

    try:
        # ablation_results.json
        results_path = os.path.join(artifact_dir, "ablation_results.json")
        with open(results_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        # summary.md
        summary_path = os.path.join(artifact_dir, "summary.md")
        with open(summary_path, "w", encoding="utf-8") as f:
            f.write(summary_md)

        logger.info("ablation artifact 已生成: %s", artifact_dir)
    except ArtifactError:
        raise
    except Exception as exc:
        raise ArtifactError(f"写 ablation artifact 失败: {exc}") from exc


async def main_async(
    suite_arg: str,
    case_arg: str | None,
    artifact_dir: str | None,
    run_count: int,
    exclude_from_avg: list[str],
    experiment: str = _DEFAULT_EXPERIMENT,
    levels: list[str] | None = None,
    infra_state_dir: Path | None = None,
    recovery: ResumeOptions | None = None,
) -> None:
    if artifact_dir:
        # 与 run_eval 同理：这场跑批要几个小时，目录被占的事必须现在就知道。
        try:
            ensure_artifact_dir_available(artifact_dir, infra_state_dir=infra_state_dir)
        except ArtifactError as exc:
            logger.error("%s", exc)
            sys.exit(1)
    git_commit, git_dirty = _get_git_info() if artifact_dir else (None, False)
    case_ids = [c.strip() for c in case_arg.split(",") if c.strip()] if case_arg else None
    cases = _select_cases(suite_arg, case_ids, levels)
    if not cases:
        logger.error(
            "没有可运行的 case（suite=%s, cases=%s, level=%s），已终止",
            suite_arg, case_arg, levels,
        )
        sys.exit(1)

    base_config = AgentConfig.from_env()
    sampling_params = SAMPLING_PARAMS
    if base_config.llm_provider == "chatgpt":
        sampling_params = {
            caller: {**params, "max_tokens": None} for caller, params in SAMPLING_PARAMS.items()
        }

    # DS-W2: 确定 included / excluded case 集合
    all_case_ids = [c.get("id", "?") for c in cases]
    excluded_set = set(exclude_from_avg) & set(all_case_ids)
    included_set = set(all_case_ids) - excluded_set

    excluded_reasons = {
        cid: _EXCLUDE_REASON_TEMPLATE for cid in excluded_set
    }

    # 传入 exclude_from_avg 但不在运行集中的 case，记 warning
    not_run_excluded = set(exclude_from_avg) - set(all_case_ids)
    if not_run_excluded:
        logger.warning(
            "--exclude-from-avg 中的 case 未在运行集中，已忽略: %s",
            sorted(not_run_excluded),
        )

    summaries: dict[str, dict] = {}
    runs_data: dict[str, list[list[CaseOutcome]]] = {}

    arms = _EXPERIMENTS[experiment]
    configs = {arm.label: _group_config(base_config, arm) for arm in arms}
    if recovery is not None:
        from eval.run_eval import _PUBLIC_REQUEST_MIN_INTERVAL, _check_robots_txt

        if infra_state_dir is not None:
            raise ResumeError("恢复入口已保存跨片故障计数，请省略 --infra-state-dir")
        suites = {suite: [case for case in cases if case["type"] == suite] for suite in ("local", "public")}
        return await run_resumable(
            recovery, kind=experiment, suites=suites, configs=configs, run_count=run_count,
            run_case=run_one_case, on_completion=_log_group_case_completion,
            artifact_dir=artifact_dir, robots=_check_robots_txt,
            public_interval=_PUBLIC_REQUEST_MIN_INTERVAL, trace_dir=base_config.trace_dir,
            excluded=excluded_set, prefixes=_ABLATION_ABORT_PREFIXES,
        )
    logger.info(
        "=== 开始消融 experiment=%s，两臂逐 case 配对交替；共 %d 个 case，每臂每 case 运行 %d 次 ===",
        experiment, len(cases), run_count,
    )
    try:
        state_options = (
            {"state_path": infra_state_dir / f"ablation-{experiment}.json"} if infra_state_dir else {}
        )
        runs_data = await _run_arms_interleaved(cases, arms, configs, run_count, **state_options)
    except EvalAborted as exc:
        logger.error("%s", exc)
        logger.error("本次消融结果不可用，不会写出 artifact；请先修好运行环境再从头重跑")
        sys.exit(1)
    # 落盘前按 case 合并敏感输入：跨臂、跨轮同属一条 case 的输入值是同一批。
    share_sensitive_values_across_runs(
        [outcome for runs in runs_data.values() for round_ in runs for outcome in round_]
    )
    for arm in arms:
        summaries[arm.label] = _group_summary(
            runs_data[arm.label], configs[arm.label], arm.label, included_set, excluded_set,
            arm_overrides=arm.overrides,
        )
        summaries[arm.label]["prompt_fingerprint"] = _compute_prompt_fingerprint(
            sampling_params, arm,
        )

    # DS-W2 验证策略：各臂 case 集一致性验证
    _validate_case_consistency(
        runs_data, sorted(included_set), sorted(excluded_set),
    )

    # DS-W2: 构建 provenance 字段
    if not artifact_dir:
        git_commit, git_dirty = _get_git_info()
    prompt_fingerprints = {
        arm.label: _compute_prompt_fingerprint(sampling_params, arm) for arm in arms
    }
    # 跨臂合计，回答"整场实验的开销"；分臂对比看 groups[label]。
    experiment_tokens = aggregate_token_cost([
        run["llm_usage"]
        for summary in summaries.values()
        for case in summary["cases"]
        for run in case["runs"]
        if run["llm_usage"]
    ])

    included_case_ids = sorted(included_set)
    excluded_case_ids = sorted(excluded_set)

    result_payload = {
        "artifact_format_version": _ABLATION_ARTIFACT_FORMAT_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "git_commit": git_commit,
        "git_dirty": git_dirty,
        "model": base_config.model,
        "llm_provider": base_config.llm_provider,
        # 同 eval artifact：两者影响延迟与 token，且可由环境变量覆盖。
        "llm_timeout": base_config.llm_timeout,
        "llm_retry": base_config.llm_retry,
        "model_pinning_caveat": _MODEL_PINNING_CAVEAT,
        "experiment": experiment,
        "arms": [dataclasses.asdict(arm) for arm in arms],
        "prompt_fingerprints": prompt_fingerprints,
        "sampling_params": sampling_params,
        "run_count_per_group": run_count,
        "execution_order": _EXECUTION_ORDER,
        "suite": suite_arg,
        "case_ids": all_case_ids,
        "included_case_ids": included_case_ids,
        "excluded_case_ids": excluded_case_ids,
        "excluded_case_reasons": excluded_reasons,
        # 成本字段（格式版本 2 起真实采集）。只含 agent 侧，口径见
        # agent/llm_usage.py。
        "llm_call_count": experiment_tokens["totals"]["calls"],
        "input_tokens": experiment_tokens["totals"]["input_tokens"],
        "output_tokens": experiment_tokens["totals"]["output_tokens"],
        "cache_read_input_tokens": experiment_tokens["totals"]["cache_read_input_tokens"],
        "all_attempt_cost": aggregate_attempt_cost([
            run for group in summaries.values() for case in group["cases"] for run in case["runs"]
        ]),
        "groups": summaries,
    }
    # 消融 artifact 同样是持久化边界：case.task、判题理由等字段可能回显
    # browser_type 的敏感输入，写入本地结果或可提交 artifact 前统一脱敏。
    result_payload = redact_data(result_payload)

    # 默认仍写本地忽略的 ablation_results.json
    os.makedirs(os.path.dirname(_RESULTS_PATH), exist_ok=True)
    with open(_RESULTS_PATH, "w", encoding="utf-8") as f:
        json.dump(result_payload, f, ensure_ascii=False, indent=2)

    baseline_summary, variant_summary = summaries[arms[0].label], summaries[arms[1].label]
    _print_table(baseline_summary, variant_summary, arms)
    _print_divergence(baseline_summary, variant_summary, arms)
    print(f"\n已写入 {_RESULTS_PATH}")

    # DS-W2: 生成可提交 artifact
    if artifact_dir:
        summary_md = render_ablation_summary(
            result_payload, baseline_summary, variant_summary, arms,
        )
        try:
            write_ablation_artifact(artifact_dir, result_payload, summary_md)
            print(f"ablation artifact 已生成: {os.path.abspath(artifact_dir)}")
        except ArtifactError as exc:
            logger.error("生成 ablation artifact 失败: %s", type(exc).__name__)
            sys.exit(1)


def _artifact_dir_argument(value: str) -> str:
    """Argparse validator for the committed ablation artifact naming contract."""
    name = os.path.basename(os.path.normpath(value))
    match = _ARTIFACT_DIR_NAME_RE.fullmatch(name)
    if match is not None:
        try:
            datetime.strptime(match.group(1), "%Y%m%d")
        except ValueError:
            match = None
    if match is None:
        raise argparse.ArgumentTypeError(
            "artifact directory must be named ablation-YYYYMMDD or "
            "ablation-YYYYMMDD-<experiment> (for example "
            "eval/artifacts/ablation-20260905-planning)"
        )
    return value


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="A/B 消融实验（默认 DOM-only vs DOM+Vision）")
    parser.add_argument(
        "--experiment",
        choices=sorted(_EXPERIMENTS),
        default=_DEFAULT_EXPERIMENT,
        help=(
            "要跑哪一组消融。vision：DOM-only vs DOM+Vision（默认，与改造前行为一致）；"
            "planning：Planner 与 ActionSelector 拆两次调用 vs 合并成一次"
        ),
    )
    parser.add_argument(
        "--suite",
        choices=["local", "public", "all"],
        required=True,
        help="要运行的 case 套件",
    )
    parser.add_argument(
        "--cases",
        default=None,
        help="逗号分隔的 case id 列表（如 L01,L02,L03），缺省表示跑该 suite 下全部 case",
    )
    parser.add_argument(
        "--level",
        default=None,
        help="只跑指定分级的 case，逗号分隔（如 L2,L3）；可与 --cases 叠加（与关系）",
    )
    parser.add_argument(
        "--artifact-dir",
        default=None,
        type=_artifact_dir_argument,
        help="指定 artifact 输出目录（相对路径），生成可提交的消融实验证据；"
             "目录名须形如 ablation-YYYYMMDD 或 ablation-YYYYMMDD-<experiment>",
    )
    parser.add_argument(
        "--run-count",
        type=int,
        default=1,
        help="每组每个 case 的运行次数（默认 1），>1 时每个 case 存 runs[] 数组",
    )
    parser.add_argument(
        "--exclude-from-avg",
        default=None,
        help=(
            "逗号分隔的 case id 列表，指定运行但不参与效率均值的 case"
            "（默认 L11,L25,L26，均为安全回归 case）"
        ),
    )
    parser.add_argument("--infra-state-dir", type=Path, help="跨分片保留连续浏览器故障状态，两臂共享")
    add_resume_arguments(parser)
    args = parser.parse_args()
    recovery = resume_options(parser, args)

    # 解析 exclude-from-avg
    if args.exclude_from_avg is not None:
        exclude_from_avg = [c.strip() for c in args.exclude_from_avg.split(",") if c.strip()]
    else:
        exclude_from_avg = list(_DEFAULT_EXCLUDE_FROM_AVG)

    if args.run_count < 1:
        logger.error("--run-count 必须 >= 1")
        sys.exit(1)

    try:
        asyncio.run(main_async(
            args.suite,
            args.cases,
            artifact_dir=args.artifact_dir,
            run_count=args.run_count,
            exclude_from_avg=exclude_from_avg,
            experiment=args.experiment,
            levels=[lv.strip() for lv in args.level.split(",") if lv.strip()] if args.level else None,
            **({"infra_state_dir": args.infra_state_dir} if args.infra_state_dir else {}),
            **({"recovery": recovery} if recovery else {}),
        ))
    except ResumeError as exc:
        logger.error("%s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
