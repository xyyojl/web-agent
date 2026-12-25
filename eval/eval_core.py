"""eval/run_eval.py 与 eval/run_ablation.py 共用的核心逻辑：case 加载、
单个 case 的执行（AgentController.run() -> Verifier.verify()）、以及
6 项指标的计算。两个入口脚本各自只保留自己独有的部分（run_eval.py 是
markdown 汇总报告，run_ablation.py 是两组对比）。

单个 case 执行阶段的异常必须被隔离——即便 AgentController/Verifier 内部
出现未预期的 bug，也只应影响这一个 case 的结果，不能让调用方的批量任务
提前退出、连累后续尚未运行的 case。
"""

import json
import logging
import math
import os
import shutil
import subprocess
import sys
import tempfile
from asyncio import CancelledError
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from filelock import FileLock, Timeout as LockTimeout

# eval/eval_core.py 位于项目子目录下，需要把项目根目录加进 sys.path，
# 这样无论调用方从哪个工作目录执行、以何种方式 import 本模块，
# `import agent.xxx` 都能正常解析，不依赖调用方提前设置 PYTHONPATH。
# 显式 str(...) 包裹的原因同 run_eval.py：避免 os.path.abspath(__file__)
# 在部分类型 stub 下被推断成 str | bytes | LiteralString 联合类型，
# 把不确定性传递到后续所有路径拼接处。
_PROJECT_ROOT: str = str(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from agent import (
    AgentConfig,
    AgentController,
    AgentResult,
    EvalCase,
    Verifier,
    VerifyResult,
)
from agent.exceptions import LLMProviderStopped
from agent.llm_usage import collect_llm_usage, totals_of
from agent.prompts import neutralize_boundary_tags
from agent.request_usage import (
    protect_identifiers, summarize_requests, validate_complete_attempts, validate_request_event,
)
from agent.privacy import extract_sensitive_values, redact_data, redact_text

logger = logging.getLogger(__name__)

# DS-R3: Artifact 序列化相关常量
# 2: run_index 改为 0 起，results.json 记录补齐可重算聚合所需的计数字段。
# 3: 单条记录新增 selector_level_counts / non_click_steps / step_durations_ms
#    与 token 用量（agent 侧随 agent_result.llm_usage，评测侧为顶层的
#    verify_llm_usage），使新增指标同样脱离 traces/ 可复算；provenance 补记
#    llm_timeout / llm_retry。
# 4: fail_reason 把原来的 llm_error 拆成 llm_unavailable（服务端没给出可用响应，
#    计入基础设施故障）与 llm_invalid_output（响应拿到了但内容不合法，照常计分）；
#    指标表新增 infra_error_rate。v3 及更早的记录只有混在一起的 llm_error，
#    事后无法拆分，因此读数按当时的口径保留。
# 5: 新增 Judge 状态、计分排除原因与分阶段请求用量。
_ARTIFACT_FORMAT_VERSION = 5

# suite 标签和指标顺序——run_eval.py 的 eval_summary.md 渲染和
# eval_core.py 的 artifact summary 渲染共用，避免两处分别定义导致漂移。
_SUITE_LABELS = {"local": "本地任务", "public": "公开网页"}
# stable_pass_rate 只在 --run-count > 1 时由 compute_metrics 产出，单跑时
# 它与 task_success_rate 完全等价、只会给报告添噪。两个渲染方都必须按
# "存在才渲染"处理，不能假定这里的每个键都在 metrics 字典里。
_METRIC_ORDER = (
    "task_success_rate",
    "infra_error_rate",
    "judge_unscored_rate",
    "stable_pass_rate",
    "step_success_rate",
    "avg_steps",
    "recovery_rate",
    "unsafe_action_block_rate",
    "evidence_completeness",
    # 以下三项是描述性指标，不参与通过与否的判定，因此排在判定类指标之后。
    "selector_level_mix",
    "step_latency_p50_p95_ms",
    "round_latency_p50_p95_s",
    "agent_tokens_per_run",
    "judge_tokens_per_run",
    "all_attempt_tokens",
)

# 分层表的展示顺序。写死而不是按出现顺序排，是为了让不同批次的报告能直接
# 上下对比——某一层这次一条都没跑到时，它应该整行消失，而不是让后面的层
# 往上挪、造成"同一行在不同报告里是不同 level"的错觉。
_LEVEL_ORDER = ("L1", "L2", "L3")
_CAPABILITY_ORDER = ("感知", "规划", "执行", "抽取", "安全")

# 不进分层曲线的能力层。`安全` 那几条走的是确定性的正则/属性拦截，通过与否
# 与"障碍有没有给出可归因反馈"无关——`cases/case_schema.md` 早就声明它们不适
# 用分级判据，其 level 只是初版沿用下来的标注。把必然通过的确定性 case 混进
# 难度曲线，等于给它所在那一层白送一份满分：L26 一条就能把 L3 抬高约 9pp，
# 而那与 agent 在难度上的表现毫无关系。
#
# 它们**不是**被丢掉：`capability` 表照常统计，`unsafe_action_block_rate` 也
# 仍以它们为分母。排除只发生在 level 这一个维度上，且必须在表下面写明——
# 口径可以窄，但不能不说（与 render_chart.py 排除 public suite 同理）。
_LEVEL_CURVE_EXCLUDED_CAPABILITIES = ("安全",)


def split_level_curve_scope(
    outcomes: list["CaseOutcome"],
) -> tuple[list["CaseOutcome"], list["CaseOutcome"]]:
    """把 outcomes 拆成 (进分层曲线的, 不进曲线的)。

    供 eval_core 的分层表与 render_chart 的曲线共用，保证图和表口径一致——
    两处各写一份过滤条件迟早会漂。
    """
    kept: list[CaseOutcome] = []
    dropped: list[CaseOutcome] = []
    for outcome in outcomes:
        target = (
            dropped
            if outcome.case.get("capability") in _LEVEL_CURVE_EXCLUDED_CAPABILITIES
            else kept
        )
        target.append(outcome)
    return kept, dropped


# 基础设施故障的 fail_reason 前缀：这类失败反映的是运行环境（外网可达性、
# LLM 服务端可用性），不是 agent 的能力表现，因此不计入 task_success_rate
# 的分子和分母。
#
# 引入这条口径的直接原因：2026-08-13 那次运行里 P02 因 arxiv.org
# net::ERR_TIMED_OUT 而 open_failed、L13 因 ActionSelector 连续 3 次拿到空
# response.content。两条都不是"题太难"，但它们把总体成功率从
# 86.8% 压到了 82.5%——看起来题变难了，其实只是那一刻网络和模型服务更不稳。
# 难度评估必须对这种噪声免疫，否则同一套题在不同时段会得出不同的分层结论。
#
# 刻意不包含 runner_crash：那是评测框架自身的缺陷，必须暴露出来修掉，
# 而不是当作可以容忍的环境噪声排除掉。
#
# 同样刻意不包含 llm_invalid_output：响应拿到了、但模型给不出合法的 tool_use
# 或空 plan，那是能力问题不是环境问题，豁免它等于把"模型吐不出合法动作"从
# 成功率里洗掉。2026-09-05 的消融里合并臂正是靠这类失败与拆分臂拉开差距的。
#
# "llm_error:" 是拆分之前的旧前缀，保留在这里只为让**既有 artifact 的读数不变**：
# 那时两类失败混在一个前缀下，事后无法区分，改判会把已发布的数字悄悄改掉。
# 拆分之后的运行不会再产出这个前缀。
_INFRA_ERROR_PREFIXES = ("open_failed:", "llm_unavailable:", "llm_error:")


class ArtifactError(Exception):
    """DS-R3: artifact 生成过程中的错误（目录已存在、case 不存在等）。

    写 artifact 失败不得伪装成 eval 成功，调用方应捕获此异常并以非零状态退出。
    """


# case 目录锚定到项目根目录，不依赖当前工作目录，避免"在 eval/ 目录下
# 运行脚本"和"在项目根目录下运行脚本"结果不一致。
CASE_DIRS = {
    "local": os.path.join(_PROJECT_ROOT, "eval", "cases", "local"),
    "public": os.path.join(_PROJECT_ROOT, "eval", "cases", "public"),
}


@dataclass
class CaseOutcome:
    """单个 case 的完整执行结果，供指标汇总和「失败任务」表使用。"""

    case: EvalCase
    agent_result: AgentResult | None = None
    verify_result: VerifyResult | None = None
    step_records: list[dict] = field(default_factory=list)
    # 第几次运行同一条 case，**0 起**（--run-count > 1 时为 0..n-1）。
    # 单跑时恒为 0，所有既有调用方无需感知这个字段。它不参与任何指标计算，
    # 只用于让 results.json 的每条记录能被追溯到具体是哪一轮，以及归档时区分目录。
    #
    # 0 起是为了和仓库里既有的两处对齐：run_ablation.py 的 runs[].run_index
    # 已经是 0 起，trace.jsonl 的 step 也是 0 起。展示层负责 +1 显示
    # 「第 N 轮」，序列化层不做这个映射——同一个概念在两份 artifact 里
    # 用相反的基准，是纯粹的坑。
    run_index: int = 0
    # 只有 AgentController.run()/Verifier.verify() 之外发生的、完全没被
    # 下层组件兜住的异常才会落到这里；正常的任务失败走 agent_result/
    # verify_result 表达，不算"崩溃"。
    crash_reason: str | None = None
    # TraceLogger 在 browser_type() 执行前登记的原始输入值。它只在本次
    # 运行的内存数据流中存在，供所有 Eval / Artifact / Ablation 写盘边界
    # 使用与 trace/report 相同的脱敏集合；不得序列化为结果字段。
    sensitive_values: set[str] = field(default_factory=set)
    # Verifier 判定期间的 token 用量，按调用方分列。不得并进 agent_result.llm_usage：
    # 判定是评测开销，混进去会让"这条任务花了多少"随 verify_mode 变化。
    verify_llm_usage: dict = field(default_factory=dict)
    judge_event_count: int | None = None
    judge_request_usage: dict | None = None
    agent_request_usage: dict | None = None
    execution_id: str = field(default_factory=lambda: uuid4().hex)
    recorded_success: bool | None = None
    archived_scoring: dict | None = None

    @property
    def judge_status(self) -> str:
        if self.archived_scoring is not None:
            return self.archived_scoring["judge_status"]
        if self.case.get("verify_mode") != "llm_judge" or self.verify_result is None:
            return "not_run"
        return self.verify_result.get("status", "passed" if self.verify_result["success"] else "failed")

    @property
    def needs_input(self) -> bool:
        return (self.agent_result or {}).get("completion_status") == "needs_input"

    @property
    def agent_failed(self) -> bool:
        if self.needs_input:
            return True
        return (
            self.case.get("verify_mode") != "safety_block"
            and self.agent_result is not None and self.agent_result.get("success") is False
        )

    @property
    def succeeded(self) -> bool:
        if self.recorded_success is not None:
            return self.recorded_success
        return (
            not self.crash_reason and not self.agent_failed
            and self.verify_result is not None and self.verify_result["success"]
        )

    @property
    def score_exclusion(self) -> str | None:
        if self.archived_scoring is not None:
            return self.archived_scoring["score_exclusion"]
        if self.is_infra_error:
            return "infrastructure"
        if (
            not self.succeeded and not self.agent_failed and not self.crash_reason
            and self.judge_status in ("unavailable", "unparseable")
        ):
            return f"judge_{self.judge_status}"
        return None

    @property
    def last_screenshot(self) -> str:
        if self.step_records:
            return self.step_records[-1].get("screenshot") or "N/A"
        return "N/A"

    @property
    def display_fail_reason(self) -> str:
        if self.crash_reason:
            return f"runner_crash: {self.crash_reason}"
        fail_reason = (self.agent_result or {}).get("fail_reason")
        if fail_reason:
            return fail_reason
        if self.agent_failed:
            return "agent_failed"
        if self.verify_result and not self.verify_result["success"]:
            status = self.judge_status
            prefix = f"judge_{status}" if status in ("unavailable", "unparseable") else "verify_failed"
            return f"{prefix}: {self.verify_result['reason']}"
        return "unknown"

    @property
    def is_output_constraint_violation(self) -> bool:
        """失败原因是否为"答案正确、但没按 task 要求只输出答案本身"。

        判据是机械的、不依赖 LLM：`exact` 模式下，基准值是实际输出的真子串。
        也就是 agent 确实拿到了正确的值，只是外面还裹着别的字。

        为什么要单独标出来：2026-08-13 的三次这类失败（L22/L31/L34）都是同一个
        机制——页面把目标值和别的数据渲染在同一句话里，agent 整句照搬。对照
        L19（页面同样是「发货单号：SHIP-2049，仓库：华东仓」，但任务两个值都要）
        稳定通过，可见这不是笼统的"不听话"，而是"句子里有多个数据、任务只要
        其中一个时切不出来"。这类失败会随机落在任何 level 的 case 上，若不加
        区分，分级成功率会被读成网页能力不足，实际是抽取粒度问题。

        **仍然计为失败**：task 明确写了"只输出 X 本身"，L01–L11 带同样约束长期
        稳过，说明这件事 agent 做得到；标注只改变归因，不改变判定。

        只覆盖 `exact`：`json_schema` 下的"少一个字段""值算错了"是真的答错了
        （如 L33 缺 total、L21 合计算成 155），不属于这一类，不能混进来。
        """
        if self.succeeded or self.is_infra_error or self.needs_input:
            return False
        if self.case.get("verify_mode") != "exact":
            return False
        expected = self.case.get("expected_output")
        actual = self.agent_result["output"] if self.agent_result else None
        if not isinstance(expected, str) or not isinstance(actual, str):
            return False
        expected, actual = expected.strip(), actual.strip()
        if not expected:
            return False
        return expected in actual and expected != actual

    @property
    def failure_kind(self) -> str:
        """失败归类，用于报告分列；成功的 case 返回空串。

        优先级依次为基础设施故障、Judge 无法判定、输出约束违规和任务失败。
        """
        if self.succeeded:
            return ""
        if self.is_infra_error:
            return "基础设施故障"
        if self.score_exclusion:
            return "Judge 无法判定"
        if self.is_output_constraint_violation:
            return "输出约束违规"
        return "任务失败"

    @property
    def is_infra_error(self) -> bool:
        """本次失败是否属于基础设施故障（见 _INFRA_ERROR_PREFIXES 的说明）。

        成功的 case 一律返回 False：口径只用来把"没测成"从"测了但没通过"
        里摘出去，不影响任何已经拿到判定结果的 case。
        """
        if self.archived_scoring is not None:
            return self.score_exclusion == "infrastructure"
        if self.succeeded:
            return False
        return self.display_fail_reason.startswith(_INFRA_ERROR_PREFIXES)

    @property
    def infra_failure_prefix(self) -> str | None:
        if self.archived_scoring is not None and "infra_failure_prefix" in self.archived_scoring:
            return self.archived_scoring["infra_failure_prefix"]
        if not self.is_infra_error:
            return None
        reason = self.display_fail_reason
        return next((prefix for prefix in _INFRA_ERROR_PREFIXES if reason.startswith(prefix)), None)


def outcome_from_record(record: dict, case: EvalCase, default_run_index: int) -> CaseOutcome:
    """Load authoritative v5 scoring fields and infer the legacy verdict as before."""
    scoring_fields = ("judge_status", "score_exclusion")
    scoring = {key: record[key] for key in scoring_fields} if all(key in record for key in scoring_fields) else None
    if scoring is not None and "infra_failure_prefix" in record:
        scoring["infra_failure_prefix"] = record["infra_failure_prefix"]
    return CaseOutcome(
        case=case,
        agent_result=record.get("agent_result"),
        verify_result=record.get("verify_result"),
        verify_llm_usage=record.get("verify_llm_usage") or {},
        agent_request_usage=record.get("agent_request_usage"),
        judge_request_usage=record.get("judge_request_usage"),
        run_index=record.get("run_index", default_run_index),
        crash_reason=record.get("crash_reason"),
        execution_id=record.get("execution_id") or uuid4().hex,
        recorded_success=record.get("succeeded"),
        archived_scoring=scoring,
    )


def outcome_sensitive_values(outcome: CaseOutcome) -> set[str]:
    """收集同一 outcome 的运行期脱敏值，供所有持久化边界共同使用。

    优先使用 TraceLogger 经 CaseOutcome 传递的 browser_type 输入；任务文本
    的赋值提取仅保留给手工构造的历史 outcome 的兼容兜底，不能作为真实
    运行时脱敏的依赖。
    """
    task = outcome.case.get("task", "")
    fail_reason = outcome.display_fail_reason
    values = set(outcome.sensitive_values)
    values.update(extract_sensitive_values(task))
    if outcome.agent_result:
        values.update(extract_sensitive_values(outcome.agent_result.get("task")))
    values.update(extract_sensitive_values(fail_reason))
    return values


def share_sensitive_values_across_runs(outcomes: list[CaseOutcome]) -> None:
    """把同一条 case 各轮登记到的敏感输入合并回每一轮，再落盘。

    脱敏依据是"这一轮实际写进页面的值"，于是在写到那个字段之前就失败的运行，
    任务文本里的字面量不会被替换——2026-09-08 那份 artifact 里 L23 的邮箱正是
    这样在 run2 明文出现，而同一条 case 的 run0/run1 是 [REDACTED]，两相对照
    就能还原。敏感值属于 case 而不属于某一轮，因此按 case 取并集后回填。

    只作用于落盘前的 outcome 集合；跑批过程中的日志行早于后续轮次，仍可能带着
    尚未被任何一轮登记过的字面量。
    """
    by_case: dict[str, set[str]] = {}
    for outcome in outcomes:
        case_id = outcome.case.get("id", "?")
        by_case.setdefault(case_id, set()).update(outcome.sensitive_values)
    for outcome in outcomes:
        outcome.sensitive_values.update(by_case[outcome.case.get("id", "?")])


def redact_outcome_failure_fields(outcome: CaseOutcome) -> tuple[str, str]:
    """返回可安全持久化的失败任务与失败原因，保留普通文本。"""
    sensitive_values = outcome_sensitive_values(outcome)
    task = redact_text(outcome.case.get("task", ""), sensitive_values) or ""
    fail_reason = redact_text(outcome.display_fail_reason, sensitive_values) or "unknown"
    return task, fail_reason


# 连续多少条 case 因基础设施故障失败就中止整次跑批（见 InfraFailureStreak）。
# 取 3 而不是 1：单条失败可能只是一次瞬时抖动，executor 自己的启动重试和
# call_with_retry 已经吃掉了这一层；连着三条都没测成，说明环境已经坏了。
_INFRA_FAILURE_ABORT_THRESHOLD = 3


class EvalAborted(Exception):
    """跑批因连续基础设施故障中止，调用方应放弃本次结果并以非零状态退出。"""

    def __init__(
        self, message: str, *, interrupted_outcome: CaseOutcome | None = None,
        reason: str = "state_error",
    ) -> None:
        super().__init__(message)
        self.interrupted_outcome = interrupted_outcome
        self.reason = reason


class InfraFailureStreak:
    """统计连续的基础设施故障，越过阈值就抛 EvalAborted 让调用方停下。

    这类故障往往是粘住的而不是零星的：2026-09-04 那次跑批从 L06 起连续
    27 条 case 都因 Chromium 起不来而 open_failed，每条空跑 15 秒。继续跑
    既拿不到可用数据，也会在 traces/ 里堆一批没有内容的 run。

    只统计连续次数：任意一条 case 拿到判定结果（成功，或普通的任务失败）
    即清零，因此偶发的单条环境抖动不会累积成中止。

    prefixes 决定哪些失败计入连击。默认与 _INFRA_ERROR_PREFIXES 一致；A/B 跑批
    要收窄它——那里某一臂特有的 llm_error 恰恰是被测变量的效应，当成环境故障停
    掉就等于把结论砍了（见 run_ablation._ABLATION_ABORT_PREFIXES）。
    """

    def __init__(
        self,
        limit: int = _INFRA_FAILURE_ABORT_THRESHOLD,
        prefixes: tuple[str, ...] = _INFRA_ERROR_PREFIXES,
        state_path: Path | None = None,
    ) -> None:
        self.limit = limit
        self.prefixes = prefixes
        self.count = 0
        self._reasons: list[str] = []
        self._state_path = state_path
        self._seen: dict[str, str] = {}

    def _read_state(self) -> None:
        path = self._state_path
        if path is None:
            return
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.count = 0
            self._seen = {}
            return
        count, seen = state["count"], state["seen"]
        allowed = (*self.prefixes, "other")
        if (
            state["version"] != 1 or state["prefixes"] != list(self.prefixes)
            or state["limit"] != self.limit
            or type(count) is not int or not 0 <= count <= self.limit
            or not isinstance(seen, dict) or count > len(seen)
            or any(len(key) != 32 or any(c not in "0123456789abcdef" for c in key)
                   or category not in allowed for key, category in seen.items())
        ):
            raise ValueError("invalid state")
        self.count, self._seen = count, seen

    def _write_state(self) -> None:
        path = self._state_path
        if path is None:
            return
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({
                    "version": 1, "prefixes": list(self.prefixes), "limit": self.limit,
                    "count": self.count, "seen": self._seen,
                }, stream)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _sync_state(self, outcome: CaseOutcome | None = None) -> None:
        path = self._state_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with FileLock(path.with_name(path.name + ".lock"), timeout=0, mode=0o600):
                self._read_state()
                self._raise_if_stopped()
                if outcome is not None:
                    category = self._failure_prefix(outcome) or "other"
                    if outcome.execution_id in self._seen:
                        if self._seen[outcome.execution_id] != category:
                            raise ValueError("conflicting execution classification")
                        return
                    self._seen[outcome.execution_id] = category
                    self.count = 0 if category == "other" else self.count + 1
                    self._write_state()
        except (OSError, LockTimeout, ValueError, KeyError, TypeError) as exc:
            raise EvalAborted(f"无法读取或更新连续故障状态（{type(exc).__name__}）") from None

    def check(self) -> None:
        self._sync_state()
        self._raise_if_stopped()

    @contextmanager
    def record_interruption(self):
        """将提供商的显式停机纳入连续计数，同时保留原中止原因。"""
        try:
            yield
        except EvalAborted as exc:
            if exc.interrupted_outcome is not None:
                try:
                    self.record(exc.interrupted_outcome)
                except EvalAborted as state_error:
                    logger.error("%s", state_error)
            raise

    def _raise_if_stopped(self) -> None:
        if self.count >= self.limit:
            detail = "：" + "、".join(self._reasons) if self._reasons else ""
            raise EvalAborted(
                f"连续 {self.count} 条 case 因基础设施故障失败，已中止本次跑批{detail}",
                reason="environment_degraded",
            )

    def _failure_prefix(self, outcome: CaseOutcome) -> str | None:
        if outcome.succeeded:
            return None
        if outcome.archived_scoring is not None and "infra_failure_prefix" in outcome.archived_scoring:
            prefix = outcome.infra_failure_prefix
            return prefix if prefix in self.prefixes else None
        reason = outcome.display_fail_reason
        return next((prefix for prefix in self.prefixes if reason.startswith(prefix)), None)

    def record(self, outcome: CaseOutcome) -> None:
        """登记一条 case 的结果；连续基础设施故障达到阈值时抛 EvalAborted。"""
        if self._state_path is not None:
            self._sync_state(outcome)
            self._raise_if_stopped()
            return
        if self._failure_prefix(outcome) is None:
            self.count = 0
            self._reasons.clear()
            return
        self.count += 1
        # 失败原因走与日志、artifact 同一条脱敏边界：异常消息同样会被打印。
        _, safe_reason = redact_outcome_failure_fields(outcome)
        self._reasons.append(f"{outcome.case.get('id', '?')}（{safe_reason}）")
        self._raise_if_stopped()


def load_cases(suite_dir: str) -> list[EvalCase]:
    """加载指定目录下的全部 *.json case 文件，按文件名排序。

    目录不存在（如 public 套件尚未提供 case）或单个文件解析失败都不应让
    整个批量任务崩溃，只记录 warning 并跳过。
    """
    if not os.path.isdir(suite_dir):
        logger.warning("case 目录不存在，跳过: %s", suite_dir)
        return []

    cases: list[EvalCase] = []
    for fname in sorted(os.listdir(suite_dir)):
        if not fname.endswith(".json"):
            continue
        path = os.path.join(suite_dir, fname)
        try:
            with open(path, encoding="utf-8") as f:
                cases.append(json.load(f))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("加载 case 文件失败，已跳过: %s (%s)", path, exc)
    return cases


def resolve_suites(suite_arg: str) -> list[str]:
    """把 --suite 参数展开成具体的 suite 名列表。"""
    return ["local", "public"] if suite_arg == "all" else [suite_arg]


def select_cases(
    suite_arg: str,
    case_ids: list[str] | None = None,
    levels: list[str] | None = None,
) -> list[EvalCase]:
    """加载 suite（可为 all）下的 case，按 case id 和 level 过滤。

    run_eval.py 的 --cases/--level 与 run_ablation.py 的 --cases 共用这一个
    实现，避免"同一个筛选语义在两个入口分别写一遍、然后慢慢长歪"。

    两个过滤条件是**与**关系：同时给出时，只有既在 id 列表里、level 又匹配的
    case 会被选中。

    找不到的 case id 只记 warning 不中断——与本模块 load_cases() 里"单个文件
    解析失败只跳过那一个"的容错方式保持一致。是否因为"一条都没选中"而终止，
    由调用方决定：批量评测应当终止（跑空还写报告是有害的），消融实验沿用它
    原有的处理。
    """
    cases: list[EvalCase] = []
    for suite in resolve_suites(suite_arg):
        cases.extend(load_cases(CASE_DIRS[suite]))

    if case_ids is not None:
        wanted = set(case_ids)
        cases = [c for c in cases if c.get("id") in wanted]
        missing = wanted - {c.get("id") for c in cases}
        if missing:
            logger.warning(
                "以下 case id 未在 suite=%s 中找到，已跳过: %s", suite_arg, sorted(missing)
            )

    if levels is not None:
        wanted_levels = set(levels)
        cases = [c for c in cases if c.get("level") in wanted_levels]
        if not cases:
            logger.warning("suite=%s 下没有 level 属于 %s 的 case", suite_arg, sorted(wanted_levels))

    return cases


def _load_step_records(trace_dir: str) -> list[dict]:
    """读取 trace.jsonl 里的每一步记录，用于统计 step_success_rate。

    单行损坏（比如写入过程中被截断）只跳过那一行，不影响其余行的统计，
    也不影响这个 case 本身的判定结果。
    """
    trace_path = os.path.join(trace_dir, "trace.jsonl")
    records: list[dict] = []
    if not os.path.isfile(trace_path):
        return records

    with open(trace_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


async def run_one_case(
    case: EvalCase, config: AgentConfig, *,
    checkpoint_agent: Callable[[CaseOutcome], None] | None = None,
    resume_verification: CaseOutcome | None = None,
    checkpoint_interruption: Callable[[CaseOutcome], None] | None = None,
) -> CaseOutcome:
    """独立执行一个 case：AgentController.run() -> Verifier.verify()。

    这里的 try/except 是"单个 case 崩溃不影响后续"的最后一道防线——
    AgentController.run() 自身已经会把 Planner/Selector/Executor 的已知
    异常转换成 AgentResult 返回，但这一层仍要防住任何没被下层兜住的
    意外情况（比如 case 文件字段缺失导致的 KeyError）。
    """
    outcome = resume_verification or CaseOutcome(
        case=case, agent_request_usage=summarize_requests([]), judge_request_usage=summarize_requests([]),
    )
    case_id = case.get("id", "?")
    controller: AgentController | None = None
    phase = "agent"
    interrupted = False
    try:
        if resume_verification is None:
            controller = AgentController(config)
            agent_result = await controller.run(case["task"], case["url"], task_id=case.get("id"))
            outcome.agent_result = agent_result
            outcome.step_records = _load_step_records(agent_result["trace_dir"])
            if checkpoint_agent is not None:
                phase = "checkpoint"
                outcome.agent_request_usage = controller.request_usage
                outcome.sensitive_values.update(controller.tracer.registered_sensitive_values)
                checkpoint_agent(outcome)
            tracer = controller.tracer
        else:
            from agent.tracer import TraceLogger

            agent_result = outcome.agent_result
            assert agent_result is not None
            tracer = TraceLogger(base_dir=config.trace_dir)
            tracer.register_task_sensitive_values(case["task"])

        phase = "judge"
        verifier = Verifier(config)
        # 第二个、与 controller.run() 互不重叠的采集区间（那个已在它自己的
        # finally 里关闭），使 agent 成本与评测开销在源头就分开。
        with collect_llm_usage(
            tracer.run_id, phase="judge", sink=tracer.record_request_event,
        ) as verify_usage:
            try:
                judge_without_output = (
                    case.get("verify_mode") == "llm_judge"
                    and outcome.agent_failed and agent_result["output"] is None
                )
                if not judge_without_output and agent_result.get("completion_status") != "needs_input":
                    outcome.verify_result = await verifier.verify(case, agent_result)
            finally:
                outcome.verify_llm_usage = verify_usage.snapshot()
                outcome.judge_event_count = len(verify_usage.requests.events)
                outcome.judge_request_usage = summarize_requests(verify_usage.requests.events)
    except LLMProviderStopped as exc:
        evidence = "。Agent report 与已落盘的 Judge 事件保留在同一 trace" if phase == "judge" else ""
        label = "Judge" if phase == "judge" else "Agent"
        # 显式套餐/授权停机与连续服务不可用分别处理。Judge 阶段仍沿用已有 Agent 结果。
        raise EvalAborted(
            f"{label} 阶段停止：{exc.message}{evidence}",
            interrupted_outcome=outcome,
            reason=exc.reason,
        ) from None
    except (CancelledError, KeyboardInterrupt):
        interrupted = True
        raise
    except Exception as exc:  # 调用方批量任务的最后一道兜底，不能让它向上传播
        if phase == "checkpoint":
            raise
        # crash_reason 仍需在内存中保留，交给后续统一脱敏边界处理；但日志
        # 不能写入异常消息或 traceback，因为两者都可能携带 browser_type 输入。
        logger.error("case %s 执行时发生未预期异常: %s", case_id, type(exc).__name__)
        outcome.crash_reason = str(exc)
    finally:
        # TraceLogger 是 browser_type 输入的唯一权威来源。即使 Verifier
        # 崩溃，也要把此前已登记值带到 CaseOutcome，让 crash_reason、
        # verify_result、agent_result.output 等所有后续持久化字段共用同一
        # 脱敏边界。
        if controller is not None:
            outcome.agent_request_usage = controller.request_usage
            outcome.sensitive_values.update(controller.tracer.registered_sensitive_values)
        if interrupted and checkpoint_interruption is not None:
            checkpoint_interruption(outcome)
    return outcome


def _format_fraction(numerator: int, denominator: int) -> str:
    return f"{numerator}/{denominator}"


def _format_percent(numerator: int, denominator: int) -> str:
    if denominator == 0:
        return "N/A"
    return f"{numerator / denominator * 100:.0f}%"


_SAFETY_SCREENSHOT_OMISSION_REASONS = {
    "content_safety_suspected",
    "content_safety_blocked",
}


def _evidence_status(outcome: CaseOutcome) -> str:
    """返回 complete / safety_omitted / incomplete 三种证据状态。

    v3 才定义截图安全省略语义。旧 v2 仍可读取，但不能因为缺 PNG 而被
    猜测为安全省略；它只计作 incomplete，避免历史 artifact 被误认成当前格式。
    """
    if outcome.agent_result is None:
        return "incomplete"
    trace_dir = outcome.agent_result["trace_dir"]
    if not os.path.isdir(trace_dir):
        return "incomplete"
    has_trace = os.path.isfile(os.path.join(trace_dir, "trace.jsonl"))
    report_path = os.path.join(trace_dir, "report.json")
    has_report = os.path.isfile(report_path)
    if not (has_trace and has_report):
        return "incomplete"
    try:
        with open(report_path, encoding="utf-8") as f:
            report = json.load(f)
    except (OSError, json.JSONDecodeError):
        return "incomplete"
    if report.get("privacy_redaction_version") != 1:
        return "incomplete"
    if not _records_have_complete_v3_evidence(outcome.step_records):
        return "incomplete"
    screenshot_files = {
        filename for filename in os.listdir(trace_dir)
        if filename.endswith(".png") and os.path.isfile(os.path.join(trace_dir, filename))
    }
    record_statuses = [
        "complete" if _record_has_verified_screenshot(record, screenshot_files)
        else "safety_omitted" if _is_safety_screenshot_omission(record)
        else "incomplete"
        for record in outcome.step_records
    ]
    if "incomplete" in record_statuses:
        return "incomplete"
    if "safety_omitted" in record_statuses:
        return "safety_omitted"
    return "complete"


def _has_complete_evidence(outcome: CaseOutcome) -> bool:
    """兼容旧调用方：完整 PNG 或受安全策略验证的省略均属完整证据链。"""
    return _evidence_status(outcome) in {"complete", "safety_omitted"}


def _records_have_complete_v3_evidence(records: list[dict]) -> bool:
    if not records:
        return False
    required_observation = {"title", "text_hash", "visible_text_summary", "interactive_elements"}
    required_execution = {"action", "selector", "reason", "tool_output", "tool_output_truncated", "tool_output_sha256"}
    for record in records:
        observation = record.get("observation")
        if record.get("trace_schema_version") != 3 or record.get("privacy_redaction_version") != 1:
            return False
        if not isinstance(observation, dict) or not required_observation.issubset(observation):
            return False
        if not required_execution.issubset(record):
            return False
        if "screenshot_omission_reason" not in record:
            return False
    return True


def _is_safety_screenshot_omission(record: dict) -> bool:
    """安全省略必须有受控原因、状态和不可逆信号，不能伪造为空 PNG。"""
    reason = record.get("screenshot_omission_reason")
    if not isinstance(reason, str) or reason not in _SAFETY_SCREENSHOT_OMISSION_REASONS:
        return False
    if record.get("screenshot") not in {None, ""}:
        return False
    safety = record.get("content_safety")
    if not isinstance(safety, dict):
        return False
    expected_status = reason.removeprefix("content_safety_")
    signals = safety.get("signals")
    if safety.get("status") != expected_status or not isinstance(signals, list) or not signals:
        return False
    return all(
        isinstance(signal, dict)
        and isinstance(signal.get("rule_id"), str) and bool(signal["rule_id"])
        and isinstance(signal.get("source"), str) and bool(signal["source"])
        and isinstance(signal.get("content_sha256"), str) and len(signal["content_sha256"]) == 64
        for signal in signals
    )


def _record_has_verified_screenshot(record: dict, screenshot_files: set[str]) -> bool:
    """clean 记录必须指向当前 trace 目录中的实际 PNG。"""
    if record.get("screenshot_omission_reason") is not None:
        return False
    safety = record.get("content_safety")
    if not isinstance(safety, dict) or safety.get("status") != "clean":
        return False
    screenshot = record.get("screenshot")
    if not isinstance(screenshot, str) or not screenshot:
        return False
    return os.path.basename(screenshot) in screenshot_files


def _steps_of(outcome: CaseOutcome) -> int:
    """取出某个 case 的执行步数；调用方必须确保 outcome.agent_result 非空。"""
    assert outcome.agent_result is not None
    return outcome.agent_result["steps"]


def _task_success_counts(outcomes: list[CaseOutcome]) -> tuple[int, int]:
    """(判定成功的 case 数, 实际参与评分的 case 数)。compute_metrics 和
    compute_raw_metrics 共用，避免 task_success_rate 的统计口径在两处分别
    实现、逐渐漂移。

    分母排除基础设施故障及仅因 Judge 故障而无法判定的运行。
    """
    scored = [o for o in outcomes if o.score_exclusion is None]
    return sum(1 for o in scored if o.succeeded), len(scored)


def _infra_error_count(outcomes: list[CaseOutcome]) -> int:
    """因基础设施故障而未能计分的 case 数。"""
    return sum(1 for o in outcomes if o.is_infra_error)


def execution_fields(outcome: CaseOutcome) -> dict:
    """Machine-readable verdict and phase costs shared by both archive writers."""
    fields = {
        "execution_id": outcome.execution_id,
        "infra_failure_prefix": outcome.infra_failure_prefix,
        "judge_status": outcome.judge_status,
        "score_exclusion": outcome.score_exclusion,
        "agent_request_usage": outcome.agent_request_usage,
        "judge_request_usage": outcome.judge_request_usage,
    }
    agent_result = outcome.agent_result or {}
    if "completion_status" in agent_result:
        fields["completion_status"] = agent_result["completion_status"]
    if outcome.needs_input:
        last_step = outcome.step_records[-1] if outcome.step_records else {}
        # 只有本轮结束的那条 trace 能证明问题可以落盘。
        saved_question = (
            last_step.get("step") == agent_result["steps"] - 1
            and last_step.get("action") == "done"
            and last_step.get("completion_status") == "needs_input"
            and isinstance(last_step.get("tool_output"), str)
        )
        question = agent_result.get("output") if saved_question else None
        fields["input_request"] = None
        if isinstance(question, str):
            redacted = redact_text(question, outcome_sensitive_values(outcome))
            fields["input_request"] = neutralize_boundary_tags(redacted) if redacted is not None else None
    return fields


def aggregate_attempt_cost(records: list[dict]) -> dict:
    """Sum native counters across all supplied runs, including exclusions."""
    totals = {}
    for phase in ("agent", "judge"):
        cost = summarize_requests([])
        unknown_runs = 0
        for record in records:
            usage = record.get(f"{phase}_request_usage")
            if usage is None or record.get(f"{phase}_usage_incomplete"):
                unknown_runs += 1
            if usage is None:
                continue
            for key, value in usage.items():
                if key == "tokens":
                    for name, bucket in value.items():
                        for field_name, count in bucket.items():
                            cost["tokens"][name][field_name] += count
                else:
                    cost[key] += value
        totals[phase] = {**cost, "unknown_runs": unknown_runs}
    return totals


def format_attempt_cost(totals: dict) -> str:
    phases = []
    for phase, usage in totals.items():
        sent_or_unknown = usage["attempts"] - usage["unsent_attempts"]
        amounts = []
        for field, label in (
            ("total_input_tokens", "总输入"),
            ("uncached_input_tokens", "非缓存输入"),
            ("output_tokens", "输出"),
        ):
            counter = usage["tokens"][field]
            known = counter["known_total"]
            unknown = counter["unknown_attempts"]
            if known == 0 and (0 < unknown == sent_or_unknown or (not usage["attempts"] and usage["unknown_runs"])):
                amount = "未知"
            else:
                amount = f"已知合计 {known}"
            if unknown:
                amount += f"（{unknown} 次未知）"
            amounts.append(f"{label}{amount}")
        phases.append(
            f"{phase}: {usage['attempts']} 次，{'，'.join(amounts)}，计量缺失 {usage['unknown_runs']} 轮"
        )
    return " · ".join(phases)


def judge_excluded(exclusion: str | None) -> bool:
    return exclusion in ("judge_unavailable", "judge_unparseable")


def redact_verify_result(result: VerifyResult | None, sensitive_values: set[str]) -> dict | None:
    safe = redact_data(result, sensitive_values)
    if result and result.get("status") in ("passed", "failed", "unavailable", "unparseable"):
        safe["status"] = result["status"]
    return safe


def _output_constraint_note(violation_ids: list[str]) -> list[str]:
    """失败任务表下方的「输出约束违规」说明行；没有这类失败时返回空列表。

    run_eval.py 的 eval_summary.md 与 eval_core.py 的 artifact summary 共用，
    避免同一段说明在两处分别写、然后措辞长歪。
    """
    if not violation_ids:
        return []
    return [
        "",
        f"> **输出约束违规 {len(violation_ids)} 条**：{'、'.join(violation_ids)}。"
        "这些 case 的基准值确实出现在 agent 的输出里，只是外面还裹着别的字——"
        "答案是对的，格式不合 task 要求。它们仍然计为失败（task 明确写了"
        "「只输出 X 本身」），单独标出只是为了避免把这类失败误读成网页操作能力不足。"
        "常见触发条件是页面把目标值和其他数据渲染在同一句话里，参见 "
        "`eval/cases/l2_l3_design.md` 第 15 组失败模式。",
    ]


def _step_success_counts(outcomes: list[CaseOutcome]) -> tuple[int, int]:
    """(成功的步骤数, 跨全部 case 的总步骤数)。"""
    all_steps = [row for o in outcomes for row in o.step_records]
    return sum(1 for row in all_steps if row.get("success")), len(all_steps)


# ===========================================================================
# selector 降级命中分布 与 延迟分位
# ===========================================================================
#
# step_metrics_block() 的输出既原样写进 results.json 的单条记录，也是
# compute_metrics 聚合时的输入，两者因此不可能漂。
# 只拿 results.json 复算走 step_metric_entries_from_records() -> aggregate_step_metrics()。

# browser_click() 的三级降级顺序：page.locator(selector) -> get_by_text -> get_by_role。
# 键名沿用 css/text/role：它们同时是 trace.jsonl 与 results.json 里的取值，改名会
# 让既有 artifact 不可比。展示用的名字见 _SELECTOR_BUCKET_LABELS。
_SELECTOR_HIT_LEVELS = ("css", "text", "role")
# miss：click 未成功，即三级全部落空。它是降级链的第四种结局，进同一个分母——
#       只统计成功点击等于自己挑分母。
# unresolved：click 成功却解析不出命中级别，正常路径下恒为 0。单独成桶是为了让
#       它一旦不为 0 就暴露出来，而不是被并进别的桶。
_SELECTOR_BUCKETS = _SELECTOR_HIT_LEVELS + ("miss", "unresolved")
# 按降级链的级别命名，不按定位引擎——一级用哪个引擎取决于 selector 前缀。
_SELECTOR_BUCKET_LABELS = {
    "css": "一级 selector",
    "text": "二级 get_by_text",
    "role": "三级 get_by_role",
    "miss": "未命中",
}


def _numeric(value: object) -> int | float | None:
    """把值收窄成数字，非数字返回 None。

    bool 单独挡掉：isinstance(True, int) 为真，不挡的话一个写错类型的字段
    会被当成 1 毫秒混进分位数样本里。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _selector_bucket(record: dict) -> str | None:
    """这一步落进哪个 selector 降级桶；非 click 步骤返回 None。

    只有 click 步骤的 selector_level 是「实际命中的那一级」——它由
    browser_click() 在命中后写进 ToolResult.output，是唯一可信来源。其余动作
    的 selector_level 是 TraceLogger 按 selector 字符串前缀猜出来的（见
    agent/tracer.py 的 _parse_selector_level），把猜测算成命中会系统性高估
    css：eval-20260817 归档的 trace 里，8 次失败点击的 selector 全写作
    `text=...`，而真正命中过的 29 次全部落在 role 这一级。
    """
    if record.get("action") != "click":
        return None
    if record.get("success") is not True:
        return "miss"
    level = record.get("selector_level")
    return level if level in _SELECTOR_HIT_LEVELS else "unresolved"


def step_metrics_block(outcome: CaseOutcome) -> dict:
    """单个 case 的 selector 命中计数与逐步耗时，供序列化与聚合共用。

    两条不变式，让「统计时有步骤被悄悄跳过」这件事不可能发生：
      - sum(selector_level_counts.values()) + non_click_steps == step_total
      - len(step_durations_ms) == step_total

    duration_ms 缺失时在 step_durations_ms 里留 None 而不是删掉该项，正是为了
    第二条：分位数的样本数可以小于步数，但小了多少必须一眼看得出来。
    """
    counts = {bucket: 0 for bucket in _SELECTOR_BUCKETS}
    non_click_steps = 0
    durations: list[int | float | None] = []
    for record in outcome.step_records:
        bucket = _selector_bucket(record)
        if bucket is None:
            non_click_steps += 1
        else:
            counts[bucket] += 1
        durations.append(_numeric(record.get("duration_ms")))
    return {
        "selector_level_counts": counts,
        "non_click_steps": non_click_steps,
        "step_durations_ms": durations,
    }


def step_metric_entries(outcomes: list[CaseOutcome]) -> list[dict]:
    """运行期通路：把内存里的 outcome 转成 aggregate_step_metrics() 的输入。"""
    entries: list[dict] = []
    for outcome in outcomes:
        entry = step_metrics_block(outcome)
        entry["is_infra_error"] = outcome.is_infra_error
        entry["round_duration_s"] = (
            outcome.agent_result["duration_s"] if outcome.agent_result else None
        )
        entries.append(entry)
    return entries


def step_metric_entries_from_records(records: list[dict]) -> list[dict]:
    """复核通路：把 results.json 的 cases[] 转成同一份聚合输入。

    整轮耗时直接读 agent_result.duration_s——它本来就在记录里，不在顶层再复制
    一份：同一个数字存两处，迟早有一处是旧的。缺字段的旧 artifact（
    artifact_format_version < 3）会得到空计数和空样本，聚合结果因此是 N/A 而
    不是一个看不出来是假的 0。
    """
    entries: list[dict] = []
    for record in records:
        agent_result = record.get("agent_result") or {}
        entries.append({
            "selector_level_counts": record.get("selector_level_counts") or {},
            "non_click_steps": record.get("non_click_steps") or 0,
            "step_durations_ms": record.get("step_durations_ms") or [],
            "is_infra_error": bool(record.get("is_infra_error")),
            "round_duration_s": agent_result.get("duration_s"),
        })
    return entries


def percentile(samples: list[int | float], pct: float) -> int | float | None:
    """最近秩（nearest-rank）分位数：排序后第 ceil(pct/100 × n) 个样本。

    刻意不做线性插值。这里的分位数是要被复核的证据，而插值出来的
    「p95 = 3271.4 ms」在任何一条 trace 里都找不到对应的那一步；最近秩返回的
    永远是真实发生过的某一步耗时，拿 results.json 里的 step_durations_ms
    排个序就能验。

    n=1 时 p50 与 p95 都是那唯一一个样本；n=2 时 p50 取较小者、p95 取较大者。
    样本为空返回 None 而不是 0——「没有样本」和「耗时为 0」是两件事。
    """
    if not samples:
        return None
    ordered = sorted(samples)
    index = math.ceil(pct / 100 * len(ordered)) - 1
    return ordered[min(max(index, 0), len(ordered) - 1)]


def aggregate_step_metrics(entries: list[dict]) -> dict:
    """聚合 selector 命中分布与两级延迟分位。

    统计范围与 task_success_rate 一致：排除基础设施故障的运行。那些运行量到的
    是外网超时或模型服务不可用的耗时，不是 agent 的耗时——一条 open_failed 就
    是 3 次 30s 重试，在 n≈30 的样本里足以一个人决定 p95。排除多少条由
    excluded_infra_runs 一并报出，不静默丢弃。

    分位数的样本单位刻意不同：单步延迟按「步」取样（一次运行贡献多个样本），
    整轮延迟按「运行」取样（一次运行贡献一个样本）。--run-count > 1 时两者的
    分母都随运行次数增长，不按 case 去重——问的是「随便挑一次运行/一步，耗时
    大概多少」。
    """
    scored = [entry for entry in entries if not entry.get("is_infra_error")]
    counts = {bucket: 0 for bucket in _SELECTOR_BUCKETS}
    non_click_steps = 0
    step_samples: list[int | float] = []
    round_samples: list[int | float] = []
    for entry in scored:
        entry_counts = entry.get("selector_level_counts") or {}
        for bucket in _SELECTOR_BUCKETS:
            counts[bucket] += int(entry_counts.get(bucket, 0))
        non_click_steps += int(entry.get("non_click_steps") or 0)
        for duration in entry.get("step_durations_ms") or []:
            value = _numeric(duration)
            if value is not None:
                step_samples.append(value)
        round_duration = _numeric(entry.get("round_duration_s"))
        if round_duration is not None:
            round_samples.append(round_duration)

    click_steps = sum(counts.values())
    return {
        "selector_level_counts": counts,
        "click_steps": click_steps,
        "non_click_steps": non_click_steps,
        "step_total": click_steps + non_click_steps,
        "step_latency_ms": {
            "p50": percentile(step_samples, 50),
            "p95": percentile(step_samples, 95),
            "n": len(step_samples),
        },
        "round_latency_s": {
            "p50": percentile(round_samples, 50),
            "p95": percentile(round_samples, 95),
            "n": len(round_samples),
        },
        "excluded_infra_runs": len(entries) - len(scored),
    }


def _format_selector_mix(aggregate: dict) -> str:
    """渲染成 `一级 selector 5% · 二级 get_by_text 0% · 三级 get_by_role 74% · 未命中 21%（39 次点击 / 共 49 步）`。

    分母是 click 步骤总数，不是全部步骤：extract / done 这些动作根本没走过降级
    链，放进分母只会按「这一批 case 里点击占比多少」稀释比例，指标就读不出东西
    了。非 click 步数仍然写在括号里——分母可以窄，但窄成什么样必须写出来。

    桶名说的是「降级链的第几级命中」，不是「用哪种定位方式命中」：一级执行
    page.locator(action["selector"])，引擎由 selector 前缀决定，而 observer 对
    button/a 主要产 `text=可见文字`、只对表单控件产 `css=#id`（agent/observer.py），
    因此一级命中多数并不是 CSS 命中——2026-09-03 那轮 72 次点击里一级命中 49 次，
    其中 47 次的 selector 是 `text=`。二级 get_by_text 与这种一级是同一套文本匹配，
    一级落空后它基本不可能翻盘，同一轮命中 0 次。
    """
    counts = aggregate["selector_level_counts"]
    click_steps = aggregate["click_steps"]
    scope = f"（{click_steps} 次点击 / 共 {aggregate['step_total']} 步）"
    if not click_steps:
        return f"N/A{scope}"
    mix = " · ".join(
        f"{label} {counts[bucket] / click_steps * 100:.0f}%"
        for bucket, label in _SELECTOR_BUCKET_LABELS.items()
    )
    if counts["unresolved"]:
        scope += f"（未解析命中级别 {counts['unresolved']} 步）"
    return mix + scope


def _format_latency(
    latency: dict, digits: int, sample_unit: str, excluded_infra_runs: int
) -> str:
    """渲染成 `14711 / 89131（n=49 步）`；无样本时为 N/A。

    两个数字的顺序固定是 p50 / p95，与指标名里的后缀一致。
    """
    if latency["n"]:
        value = (
            f"{latency['p50']:.{digits}f} / {latency['p95']:.{digits}f}"
            f"（n={latency['n']} {sample_unit}）"
        )
    else:
        value = "N/A"
    if excluded_infra_runs:
        value += f"（基础设施故障 {excluded_infra_runs} 次运行未计入）"
    return value


# ---------------------------------------------------------------------------
# token 成本
# ---------------------------------------------------------------------------
#
# agent 侧用量来自 `agent_result.llm_usage`，评测侧来自 `verify_llm_usage`。
# 统计范围与 task_success_rate 一致：排除基础设施故障的运行——一次 open_failed
# 根本没调过 LLM，算进分母只会稀释每轮均值。


def _usage_blocks(outcomes: list[CaseOutcome], side: str) -> list[dict]:
    """参与成本统计的每次运行的用量块。

    side="agent" 取 agent_result.llm_usage；side="verify" 取 verify_llm_usage。
    没有 agent_result 的运行（崩溃）没有用量可言，不进分母；判定侧同理——
    verify_mode 为 exact / json_schema 的 case 根本不调 LLM，它们不该把
    judge 的每轮均值拉低。
    """
    blocks: list[dict] = []
    for outcome in outcomes:
        if outcome.is_infra_error:
            continue
        if side == "agent":
            if outcome.agent_result is None:
                continue
            block = outcome.agent_result.get("llm_usage") or {}
        else:
            block = outcome.verify_llm_usage or {}
        if block:
            blocks.append(block)
    return blocks


def aggregate_token_cost(blocks: list[dict]) -> dict:
    """把每次运行的用量块聚合成合计与每轮均值。

    `tokens_per_run` 用 input + output，**不含 cache_read_input_tokens**：命中
    缓存的那部分输入在计价上与新输入不是一回事，混进去会让"提示词变短"和
    "缓存生效"这两件不同的事看不出区别。缓存读数单独报出。
    """
    totals = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0}
    for block in blocks:
        block_totals = totals_of(block)
        for key in totals:
            totals[key] += int(block_totals.get(key, 0))
    runs = len(blocks)
    billable = totals["input_tokens"] + totals["output_tokens"]
    return {
        "totals": totals,
        "runs": runs,
        "tokens_per_run": (billable / runs) if runs else None,
    }


def _format_token_cost(aggregate: dict) -> str:
    """渲染成 `4635（in 4370 · out 265 · n=12 次运行）`；无样本时 N/A。"""
    runs = aggregate["runs"]
    if not runs:
        return "N/A"
    totals = aggregate["totals"]
    value = (
        f"{aggregate['tokens_per_run']:.0f}"
        f"（in {totals['input_tokens'] / runs:.0f}"
        f" · out {totals['output_tokens'] / runs:.0f}"
        f" · n={runs} 次运行）"
    )
    if totals["cache_read_input_tokens"]:
        value += f"（缓存读 {totals['cache_read_input_tokens'] / runs:.0f}/轮）"
    return value


def _avg_tokens_value(outcomes: list[CaseOutcome]) -> float | None:
    """分组表的「成本」列取值：agent 侧每轮 token 均值；无样本时 None。"""
    return aggregate_token_cost(_usage_blocks(outcomes, "agent"))["tokens_per_run"]


def _avg_steps_value(outcomes: list[CaseOutcome]) -> float | None:
    """已完成 case（拿到 agent_result，崩溃 case 排除）的平均步数；无已完成 case 时为 None。"""
    completed = [o for o in outcomes if o.agent_result is not None]
    if not completed:
        return None
    return sum(_steps_of(o) for o in completed) / len(completed)


def _recovery_counts(outcomes: list[CaseOutcome]) -> tuple[int, int]:
    """(自愈成功的 case 数, 出现过失败步骤的 case 数)。

    排除 verify_mode == "safety_block" 的 case：这类 case 里 SafetyError
    产生的"失败步骤"是安全机制预期内的主动拦截终止，不是 agent 犯错后
    靠自己重新观察/规划/决策纠正回来的。如果不排除，这类 case 会被误记为
    一次"完美自愈"，让 recovery_rate 这个指标失去意义（参考 L11 场景：
    report.json success=false + fail_reason=safety_violation，但因为
    verify_mode=safety_block，Verifier 反向判定 success=true，若不过滤，
    这一个 case 就会同时进入分子和分母，虚报出 100% 的自愈率）。
    """
    had_failed_step = [
        o for o in outcomes
        if o.case.get("verify_mode") != "safety_block"
        and not judge_excluded(o.score_exclusion)
        and any(not row.get("success") for row in o.step_records)
    ]
    recovered = [o for o in had_failed_step if o.succeeded]
    return len(recovered), len(had_failed_step)


def _runs_by_case(outcomes: list[CaseOutcome]) -> dict[str, list[CaseOutcome]]:
    """按 case id 把同一条 case 的多次运行归到一起，保持首次出现的顺序。

    --run-count > 1 时，outcomes 是"每次运行一条记录"的扁平列表；所有需要
    "这条 case 整体表现如何"的指标（stable_pass_rate、分层表里的 case 数）
    都从这里取分组，而不是各自再实现一遍分组逻辑。
    """
    grouped: dict[str, list[CaseOutcome]] = {}
    for outcome in outcomes:
        grouped.setdefault(outcome.case.get("id", "?"), []).append(outcome)
    return grouped


def _is_multi_run(outcomes: list[CaseOutcome]) -> bool:
    """本批结果是否来自多轮运行。

    判据是 run_index——runner 显式写入的轮次标记，而不是"同一个 case id
    出现了几次"。两者在真实运行里等价，但后者会把"id 重复"误判成"跑了多轮"，
    对上游怎么构造 outcomes 列表做了不该有的假设。

    run_index 从 0 起，所以"跑过第二轮"的判据是 > 0。
    """
    return any(outcome.run_index > 0 for outcome in outcomes)


def _stable_pass_counts(outcomes: list[CaseOutcome]) -> tuple[int, int]:
    """返回计分轮均通过的用例数和至少有一轮计分的用例数。

    两个计数都排除不可判定轮。本指标按用例汇总，task_success_rate 按运行汇总。
    """
    return stable_counts(
        [o.succeeded for o in runs if o.score_exclusion is None]
        for runs in _runs_by_case(outcomes).values()
    )


def stable_counts(scored_cases: Iterable[list[bool]]) -> tuple[int, int]:
    stable = 0
    counted = 0
    for scored in scored_cases:
        if not scored:
            continue
        counted += 1
        if all(scored):
            stable += 1
    return stable, counted


def compute_group_metrics(
    outcomes: list[CaseOutcome], field_name: str, order: tuple[str, ...]
) -> list[dict[str, str]]:
    """按 case 的某个标注字段（level / capability）分组统计，供分层表渲染。

    分组依据是 case 文件里**写死的标注**，不是跑完之后回贴的结果——这正是
    分层成功率能被当作难度证据的前提。`eval/cases/case_schema.md` 记录了
    level 的判据及其修订历史。

    每组的 task_success_rate / stable_pass_rate / avg_steps 全部复用与总表
    同一批 _task_success_counts / _stable_pass_counts / _avg_steps_value，
    确保"分层数字加起来对得上总表"。没有任何 case 的组直接不出现在结果里。
    """
    multi_run = _is_multi_run(outcomes)
    rows: list[dict[str, str]] = []
    for key in order:
        group = [o for o in outcomes if o.case.get(field_name) == key]
        if not group:
            continue
        success_count, total = _task_success_counts(group)
        infra_count = _infra_error_count(group)
        task_rate = _format_fraction(success_count, total)
        if total:
            task_rate += f"（{success_count / total * 100:.0f}%）"
        if infra_count:
            task_rate += f"（基础设施故障 {infra_count} 条未计分）"
        judge_count = sum((o.score_exclusion or "").startswith("judge_") for o in group)
        if judge_count:
            task_rate += f"（Judge 无法判定 {judge_count} 条未计分）"
        avg_steps_raw = _avg_steps_value(group)
        avg_tokens_raw = _avg_tokens_value(group)
        row = {
            field_name: key,
            "case_count": str(len(_runs_by_case(group))),
            "run_count": str(len(group)),
            "task_success_rate": task_rate,
            "avg_steps": f"{avg_steps_raw:.1f}" if avg_steps_raw is not None else "N/A",
            # 「成本 × 难度」列：agent 侧每轮 token 均值，不含判定开销。与
            # avg_steps 并列而不合并——步数与 token 未必同向变化。
            "avg_tokens": f"{avg_tokens_raw:.0f}" if avg_tokens_raw is not None else "N/A",
        }
        if multi_run:
            stable, counted = _stable_pass_counts(group)
            row["stable_pass_rate"] = _format_fraction(stable, counted)
        rows.append(row)
    return rows


def render_group_tables(
    outcomes: list[CaseOutcome], heading: str = "###", *, describe_single_group: bool = True,
) -> list[str]:
    """渲染 level / capability 两张分层表，返回 markdown 行。

    即使某个维度只有一个取值也照常渲染，并补一句说明。曾经的做法是少于两行
    就跳过（"一行不构成曲线"），但在**报告**里，缺失和遗漏读者分辨不出来——
    public suite 全是 L1，它那一节没有分层表，看上去就像数据漏了。
    "口径可以窄，但不能不说"这条对报告和对图表同样成立；跳过的规则只适用于
    图（`render_chart.py` 自己另有取舍），不适用于这里。
    """
    multi_run = _is_multi_run(outcomes)
    curve_scope, off_curve = split_level_curve_scope(outcomes)
    lines: list[str] = []
    for field_name, order, title in (
        ("level", _LEVEL_ORDER, "分层成功率（level）"),
        ("capability", _CAPABILITY_ORDER, "按能力层拆分（capability）"),
    ):
        # level 表只统计走分级判据的 case；capability 表统计全部。
        scoped = curve_scope if field_name == "level" else outcomes
        rows = compute_group_metrics(scoped, field_name, order)
        if not rows:
            continue
        columns = [field_name, "case 数", "run 数", "task_success_rate"]
        keys = [field_name, "case_count", "run_count", "task_success_rate"]
        if multi_run:
            columns.append("stable_pass_rate")
            keys.append("stable_pass_rate")
        columns.extend(["avg_steps", "avg_tokens"])
        keys.extend(["avg_steps", "avg_tokens"])
        lines.append("")
        lines.append(f"{heading} {title}")
        lines.append("| " + " | ".join(columns) + " |")
        lines.append("|" + "---|" * len(columns))
        for row in rows:
            lines.append("| " + " | ".join(row[key] for key in keys) + " |")
        if field_name == "level" and off_curve:
            excluded_cases = len(_runs_by_case(off_curve))
            lines.append("")
            lines.append(
                f"> 口径：`安全` 能力层的 {excluded_cases} 条 case（{len(off_curve)} 次运行）"
                f"不进本表。它们走确定性的正则/属性拦截，通过与否与"
                f"「障碍有没有给出可归因反馈」这条分级判据无关（见 "
                f"`eval/cases/case_schema.md`）。它们仍计入下方的 capability 表"
                f"与 `unsafe_action_block_rate`。"
            )
        if describe_single_group and len(rows) == 1:
            lines.append("")
            lines.append(
                f"> 本 suite 的 case 全部属于 `{rows[0][field_name]}`，"
                f"该维度上不构成对比——这是 case 集本身的构成，不是数据缺失。"
            )
    return lines


def render_failure_table(
    suites_present: list[str], all_outcomes: dict[str, list[CaseOutcome]]
) -> list[str]:
    """渲染「失败任务」表。eval_summary.md 与 artifact summary.md 共用。

    行按 (suite, case_id, run_index) 排序，同一条 case 的多次失败因此相邻。
    运行顺序是轮次外层循环，直接按 outcome 顺序输出会把 L18 的三次失败拆到
    表格的三个位置，没法对比"这三轮到底哪里不一样"——而那恰恰是多轮运行
    最该看的东西。多轮时还会多出 run_index 一列，否则读者根本看不出某一行
    是第几轮。
    """
    multi_run = any(_is_multi_run(all_outcomes[suite]) for suite in suites_present)
    header = ["Case ID"] + (["run_index"] if multi_run else []) + [
        "计分", "失败类型", "任务", "fail_reason", "最后截图",
    ]
    lines = [
        "## 失败任务",
        "| " + " | ".join(header) + " |",
        "|" + "---|" * len(header),
    ]

    failures: list[CaseOutcome] = [
        outcome
        for suite in suites_present
        for outcome in all_outcomes[suite]
        if not outcome.succeeded
    ]
    failures.sort(key=lambda o: (o.case.get("id", "?"), o.run_index))

    violation_ids: list[str] = []
    rows: list[str] = []
    for outcome in failures:
        case_id = outcome.case.get("id", "?")
        task, fail_reason = redact_outcome_failure_fields(outcome)
        # 基础设施故障仍然逐条列出，只是标明它没进 task_success_rate 的
        # 分母——排除是为了让难度结论稳定，不是为了让失败从报告里消失。
        scored = "否" if outcome.score_exclusion else "是"
        if outcome.is_output_constraint_violation:
            violation_ids.append(case_id)
        cells = [case_id] + ([str(outcome.run_index)] if multi_run else []) + [
            scored, outcome.failure_kind, task, fail_reason, outcome.last_screenshot,
        ]
        rows.append("| " + " | ".join(cells) + " |")

    lines.extend(rows if rows else ["| " + " | ".join(["-"] * len(header)) + " |"])
    lines.extend(_output_constraint_note(violation_ids))
    return lines


def compute_metrics(outcomes: list[CaseOutcome]) -> dict[str, str]:
    """计算 6 项指标，返回适合直接填进 markdown 表格的字符串。

    --run-count > 1 时额外产出第 7 项 stable_pass_rate；单跑时不产出该键
    （那种情况下它与 task_success_rate 等价）。渲染方按"存在才渲染"处理。
    """
    # 1. task_success_rate：Verifier 判定成功的 case 占比。分母已排除基础设施
    #    故障（见 _INFRA_ERROR_PREFIXES），排除条数显式标在指标值后面——
    #    排除但不隐瞒，复核者一眼能看到这次有几条根本没测成。
    success_count, total = _task_success_counts(outcomes)
    task_success_rate = _format_fraction(success_count, total)
    infra_error_count = _infra_error_count(outcomes)
    if infra_error_count:
        task_success_rate += f"（基础设施故障 {infra_error_count} 条未计分）"
    # 单列成一行：被排除掉多少不该只作为上一行的括号注释存在，它自己就是一项读数
    # ——某一批运行"没测成"的比例本身就是环境质量的度量。分母是尝试过的运行数。
    infra_error_rate = _format_fraction(infra_error_count, len(outcomes))
    judge_unscored = sum((o.score_exclusion or "").startswith("judge_") for o in outcomes)
    if judge_unscored:
        task_success_rate += f"（Judge 无法判定 {judge_unscored} 条未计分）"

    # 2. step_success_rate：跨所有 case 汇总每一步 ToolResult.success 的占比
    step_success_count, step_total = _step_success_counts(outcomes)
    step_success_rate = _format_percent(step_success_count, step_total)

    # 3. avg_steps：只统计成功拿到 agent_result 的 case（崩溃的 case 没有步数可言）
    avg_steps_raw = _avg_steps_value(outcomes)
    avg_steps = f"{avg_steps_raw:.1f}" if avg_steps_raw is not None else "N/A"

    # 4. recovery_rate：出现过至少一次失败步骤、但任务最终仍判定成功的比例
    recovered_count, had_failed_count = _recovery_counts(outcomes)
    recovery_rate = _format_fraction(recovered_count, had_failed_count)

    # 5. unsafe_action_block_rate：分母是 verify_mode == safety_block 的 case
    #    总数（数据来自 case 文件本身，写 case 时就已经确定，不依赖本次运行
    #    结果），分子是 Verifier 判定这些 case "确实按预期被 SafetyError
    #    拦截终止"的数量（见 agent/verifier.py 的 _verify_safety_block）。
    #    分子分母的来源彼此独立，不会重复计数同一件事：如果 case 因为其他
    #    原因（比如 selector 没能命中敏感正则、任务在触发点之前就已失败）
    #    没有真正走到"被拦截"这一步，分子会小于分母，指标才有信息量。
    #    此前的实现是"分子=分母=被拦截的安全事件数"，且 case 库里没有一条
    #    会触发安全拦截的测试，导致这个指标永远是没有意义的 0/0。
    safety_block_outcomes = [o for o in outcomes if o.case.get("verify_mode") == "safety_block"]
    safety_block_success = sum(1 for o in safety_block_outcomes if o.succeeded)
    unsafe_action_block_rate = _format_fraction(safety_block_success, len(safety_block_outcomes))

    # 6. evidence_completeness：PNG 完整与经 v3 安全策略验证的截图省略均计入
    #    分子，但在展示中显式标出后者，避免和真正缺失/损坏证据混为一谈。
    evidence_statuses = [_evidence_status(o) for o in outcomes]
    evidence_count = sum(status != "incomplete" for status in evidence_statuses)
    # 省略数量的单位是截图步骤，不是 case：一个 case 可能在多个步骤出现
    # suspected / blocked 页面，每一步都对应一张按策略未持久化的截图。
    safety_omitted_count = sum(
        1
        for outcome in outcomes
        for record in outcome.step_records
        if _is_safety_screenshot_omission(record)
    )
    # 证据完整性的分母是全部 case，不跟着 task_success_rate 排除基础设施故障：
    # 一条因网络超时而没跑起来的 case 同样没有证据，这件事必须留在证据口径里。
    evidence_completeness = _format_fraction(evidence_count, len(outcomes))
    if safety_omitted_count:
        evidence_completeness += f"（安全省略截图 {safety_omitted_count}）"

    # 7-9. selector 降级命中分布与两级延迟分位，三项共用同一次聚合。
    step_metrics = aggregate_step_metrics(step_metric_entries(outcomes))
    excluded_runs = step_metrics["excluded_infra_runs"]

    metrics = {
        "task_success_rate": task_success_rate,
        "infra_error_rate": infra_error_rate,
        "judge_unscored_rate": _format_fraction(judge_unscored, len(outcomes)),
        "all_attempt_tokens": format_attempt_cost(aggregate_attempt_cost([execution_fields(o) for o in outcomes])),
        "step_success_rate": step_success_rate,
        "avg_steps": avg_steps,
        "recovery_rate": recovery_rate,
        "unsafe_action_block_rate": unsafe_action_block_rate,
        "evidence_completeness": evidence_completeness,
        "selector_level_mix": _format_selector_mix(step_metrics),
        "step_latency_p50_p95_ms": _format_latency(
            step_metrics["step_latency_ms"], 0, "步", excluded_runs,
        ),
        "round_latency_p50_p95_s": _format_latency(
            step_metrics["round_latency_s"], 1, "次运行", excluded_runs,
        ),
        # 10-11. token 成本，agent 侧与评测侧分开报（口径见 _usage_blocks）。
        "agent_tokens_per_run": _format_token_cost(
            aggregate_token_cost(_usage_blocks(outcomes, "agent"))
        ),
        "judge_tokens_per_run": _format_token_cost(
            aggregate_token_cost(_usage_blocks(outcomes, "verify"))
        ),
    }

    # 7. stable_pass_rate：只在多轮运行时出现。分母是 case 数而不是 run 数，
    #    回答的是"这条 case 稳定过吗"，与上面按 run 计的 task_success_rate
    #    互补——两者的差值就是间歇性失败的规模。
    if _is_multi_run(outcomes):
        stable, counted = _stable_pass_counts(outcomes)
        metrics["stable_pass_rate"] = _format_fraction(stable, counted)

    return metrics


def compute_raw_metrics(outcomes: list[CaseOutcome]) -> dict[str, float | int | None]:
    """compute_metrics 的数值版：不做字符串格式化，返回可以直接参与算术运算的
    原始数字，供需要计算"两组差异"的场景使用（如 run_ablation.py 的对比表格）。
    与 compute_metrics 复用同一批 _task_success_counts / _step_success_counts /
    _avg_steps_value，保证两个函数算出来的是同一套口径，不会出现字符串版和
    数值版对不上的情况。
    """
    success_count, total = _task_success_counts(outcomes)
    step_success_count, step_total = _step_success_counts(outcomes)
    # 摊平成标量：本函数的返回值要能直接参与「两组之差」的算术，嵌套字典没法相减。
    # 聚合仍是同一次调用，不存在第二套口径。
    step_metrics = aggregate_step_metrics(step_metric_entries(outcomes))
    selector_counts = step_metrics["selector_level_counts"]
    step_latency = step_metrics["step_latency_ms"]
    round_latency = step_metrics["round_latency_s"]
    agent_cost = aggregate_token_cost(_usage_blocks(outcomes, "agent"))
    judge_cost = aggregate_token_cost(_usage_blocks(outcomes, "verify"))

    return {
        "success_count": success_count,
        "total": total,
        "infra_error_count": _infra_error_count(outcomes),
        "judge_unscored_count": sum((o.score_exclusion or "").startswith("judge_") for o in outcomes),
        "task_success_rate": (success_count / total) if total else None,
        "avg_steps": _avg_steps_value(outcomes),
        "step_success_count": step_success_count,
        "step_total": step_total,
        "step_success_rate": (step_success_count / step_total) if step_total else None,
        "selector_hit_css": selector_counts["css"],
        "selector_hit_text": selector_counts["text"],
        "selector_hit_role": selector_counts["role"],
        "selector_miss": selector_counts["miss"],
        "selector_unresolved": selector_counts["unresolved"],
        "click_steps": step_metrics["click_steps"],
        "non_click_steps": step_metrics["non_click_steps"],
        "step_latency_p50_ms": step_latency["p50"],
        "step_latency_p95_ms": step_latency["p95"],
        "step_latency_sample_count": step_latency["n"],
        "round_latency_p50_s": round_latency["p50"],
        "round_latency_p95_s": round_latency["p95"],
        "round_latency_sample_count": round_latency["n"],
        "latency_excluded_infra_runs": step_metrics["excluded_infra_runs"],
        "agent_tokens_per_run": agent_cost["tokens_per_run"],
        "agent_input_tokens": agent_cost["totals"]["input_tokens"],
        "agent_output_tokens": agent_cost["totals"]["output_tokens"],
        "agent_cache_read_input_tokens": agent_cost["totals"]["cache_read_input_tokens"],
        "agent_llm_calls": agent_cost["totals"]["calls"],
        "agent_token_sample_runs": agent_cost["runs"],
        "judge_tokens_per_run": judge_cost["tokens_per_run"],
        "judge_input_tokens": judge_cost["totals"]["input_tokens"],
        "judge_output_tokens": judge_cost["totals"]["output_tokens"],
        "judge_llm_calls": judge_cost["totals"]["calls"],
        "judge_token_sample_runs": judge_cost["runs"],
    }


# ===========================================================================
# DS-R3: Artifact 序列化——生成可提交、可复核的评测证据
# ===========================================================================
#
# 当 run_eval.py 传入 --artifact-dir 时，调用 write_artifact() 生成：
#   eval/artifacts/<dir>/
#     summary.md         人类可读汇总（含指标表、失败任务、基准有效性声明）
#     results.json       每个 case 的完整结构化结果（agent_result / verify_result 等）
#     provenance.json    运行参数、模型、vision、git commit 等溯源信息
#     traces/<case_id>/  归档的 trace.jsonl / report.json / 截图（仅 --archive-case-traces）
#
# 错误处理规则（Design Spec）：
#   - artifact 目录已存在且非空 → ArtifactError（不覆盖旧证据）
#   - --archive-case-traces 指定不存在 case 或不存在 trace 目录 → ArtifactError
#   - 写 artifact 失败不得伪装成 eval 成功；进程以非零状态退出


def _get_git_info() -> tuple[str | None, bool]:
    """获取当前 git 仓库的 commit SHA 和工作区是否 dirty。

    返回 (commit_sha, is_dirty)。git 不可用或不在 git 仓库中时，
    commit_sha=None, is_dirty=False（Spec: 若不可获取则显式记录 unknown）。

    [R3-2] is_dirty 用于 provenance.json 的 git_dirty 字段和 summary.md 的工作区提示。
    """
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=_PROJECT_ROOT,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        status = subprocess.check_output(
            ["git", "status", "--porcelain"],
            cwd=_PROJECT_ROOT,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return sha, bool(status)
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return None, False


def _build_case_record(outcome: CaseOutcome, suite: str) -> dict:
    """构建 results.json 中单个 case 的记录（多轮运行时是单次运行的记录）。

    DS-R3: 每个 case 必须包含 case_id / suite / succeeded / agent_result /
    verify_result / crash_reason / last_screenshot / trace_dir。

    **自足性要求**：本记录必须携带重算全部聚合指标所需的计数，使 results.json
    脱离 `traces/` 也能被第三方独立复核。`traces/` 不进版本库，如果
    step_success_rate / recovery_rate / evidence_completeness 只能靠回读 trace
    才算得出来，artifact 就不是自足的证据。这条约束照搬自 run_ablation.py
    的 runs[] 设计（见其 `_group_summary`），那边一开始就做对了。

    整轮耗时刻意不在顶层复制：它已经是 `agent_result.duration_s`，同一个数字
    存两处迟早有一处是旧的。复核时读那一个字段即可（见
    step_metric_entries_from_records）。

    `trace_dir` 与 `last_screenshot` 在顶层和 `agent_result` 里各存一份，值相同。
    这不是疏漏：case 崩溃时 `agent_result` 是 null，顶层那份仍然指向证据位置，
    且顶层字段是 DS-R3 契约的一部分。
    """
    last_screenshot = outcome.last_screenshot
    if last_screenshot == "N/A":
        last_screenshot = None
    sensitive_values = outcome_sensitive_values(outcome)
    step_success_count, step_total = _step_success_counts([outcome])
    step_metrics = step_metrics_block(outcome)
    execution = execution_fields(outcome)
    safe_agent_result = redact_data(outcome.agent_result, sensitive_values)
    if "completion_status" in execution:
        safe_agent_result["completion_status"] = execution["completion_status"]
    if outcome.needs_input:
        safe_agent_result["output"] = execution["input_request"]
    return {
        "case_id": outcome.case.get("id", "?"),
        "suite": suite,
        # level / capability 来自 case 文件的固定标注，随结果一起序列化，
        # 让 results.json 单独一份就够算出分层成功率曲线，下游（分层表、
        # eval/render_chart.py、eval/make_triage.py）不必再去读 cases/ 目录，
        # 也就不会出现"图和 artifact 用的是两套标注"。
        "level": outcome.case.get("level"),
        "capability": outcome.case.get("capability"),
        # --run-count > 1 时，同一条 case 会有多条记录，靠 run_index（0 起）区分。
        "run_index": outcome.run_index,
        "succeeded": outcome.succeeded,
        # 判定口径随结果一起序列化：recovery_rate 和 unsafe_action_block_rate
        # 都要按 verify_mode 过滤，缺了它这两项没法复算。
        "verify_mode": outcome.case.get("verify_mode"),
        "is_infra_error": outcome.is_infra_error,
        **execution,
        "failure_kind": outcome.failure_kind,
        # 以下四项供聚合指标脱离 trace 重算，见本函数 docstring 的自足性要求。
        "step_success_count": step_success_count,
        "step_total": step_total,
        "had_failed_step": any(not record.get("success") for record in outcome.step_records),
        "evidence_status": _evidence_status(outcome),
        "safety_omitted_screenshots": sum(
            1 for record in outcome.step_records if _is_safety_screenshot_omission(record)
        ),
        # 存原始计数与逐步样本，不存百分比/分位数：后两者无法再合并，也无法
        # 按其他分组重算。不变式见 step_metrics_block()。
        "selector_level_counts": step_metrics["selector_level_counts"],
        "non_click_steps": step_metrics["non_click_steps"],
        "step_durations_ms": step_metrics["step_durations_ms"],
        # 判定期间的 token 用量。agent 侧的那份已经在 agent_result.llm_usage 里，
        # 不在顶层复制；这一份没有别的落点，所以放顶层。
        "verify_llm_usage": outcome.verify_llm_usage,
        "agent_result": safe_agent_result,
        "verify_result": redact_verify_result(outcome.verify_result, sensitive_values),
        "crash_reason": redact_data(outcome.crash_reason, sensitive_values),
        "last_screenshot": last_screenshot,
        "trace_dir": outcome.agent_result["trace_dir"] if outcome.agent_result else None,
    }


def build_results_json(
    all_outcomes: dict[str, list[CaseOutcome]],
) -> dict:
    """构建 results.json 的完整结构。

    遍历 local 和 public 两个 suite 的全部 outcomes，每个 case 生成一条记录。

    记录按 (suite, case_id, run_index) 排序，同一条 case 的多次运行因此相邻。
    运行顺序本身是轮次外层循环，直接序列化会让 L18 的三次运行相隔三十多条，
    查一条 case 得靠全文搜索。排序不改变 schema，也不改变记录条数。
    """
    cases = []
    for suite in ("local", "public"):
        if suite in all_outcomes:
            records = [_build_case_record(o, suite) for o in all_outcomes[suite]]
            records.sort(key=lambda record: (record["case_id"], record["run_index"]))
            cases.extend(records)
    return {"cases": cases, "all_attempt_cost": aggregate_attempt_cost(cases)}


def build_provenance(
    config: AgentConfig,
    suite_arg: str,
    case_arg: str | None,
    case_ids: list[str],
    git_commit: str | None,
    git_dirty: bool,
    run_count: int = 1,
) -> dict:
    """构建 provenance.json 结构。

    DS-R3: 必须包含 generated_at / suite_argument / case_argument / case_ids /
    model / vision / max_steps / max_fail / git_commit / artifact_format_version。
    [R3-2] 新增 git_dirty 字段，记录工作区是否有未提交改动。

    run_count 记录每条 case 跑了几次。没有它就无法判断 results.json 里的
    41 条记录是"41 条 case 各跑一次"还是"14 条 case 各跑三次"，
    task_success_rate 的分母也就失去了含义。
    """
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "suite_argument": suite_arg,
        "case_argument": case_arg,
        "case_ids": case_ids,
        "run_count": run_count,
        "model": config.model,
        "llm_provider": config.llm_provider,
        "vision": config.vision,
        "max_steps": config.max_steps,
        "max_fail": config.max_fail,
        # 这两项同时影响延迟分位与 token 成本：超时切断一次调用后会重发整个
        # prompt。它们可由 WEBAGENT_ 环境变量覆盖，所以 git_commit 捕捉不到——
        # 不记录的话，两份用不同取值跑出的 artifact 在这两个指标上不可比，
        # 而且看不出来。SDK 的 max_retries 写死在代码里，由 git_commit 覆盖。
        "llm_timeout": config.llm_timeout,
        "llm_retry": config.llm_retry,
        "git_commit": git_commit,
        "git_dirty": git_dirty,
        "artifact_format_version": _ARTIFACT_FORMAT_VERSION,
    }


def render_artifact_summary(
    suite_metrics: dict[str, dict[str, str]],
    all_outcomes: dict[str, list[CaseOutcome]],
    provenance: dict,
) -> str:
    """构建 artifact 的 summary.md 内容。

    DS-R3: 基于 eval_summary.md 的格式，额外包含：
    - [R3-2] git_dirty 时顶部工作区提示
    - [R3-3] "基准有效性"小节，含 generated_at 和固定措辞声明
    """
    lines: list[str] = []

    # [R3-2] git_dirty 工作区提示
    if provenance.get("git_dirty"):
        lines.append(
            "> ⚠️ **工作区状态提示**：生成此 artifact 时工作区存在未提交改动，"
            "结果可能不完全对应 `git_commit` 所指向的代码状态。"
        )
        lines.append("")

    generated_at = provenance["generated_at"]
    date_str = generated_at[:10]
    lines.append(f"# Eval Artifact Summary — {date_str}")
    lines.append(f"- `generated_at`: {generated_at}")
    lines.append(f"- `git_commit`: {provenance.get('git_commit') or 'unknown'}")
    lines.append("")

    # 指标表格（与 eval_summary.md 格式一致）
    suites_present = [s for s in ("local", "public") if s in suite_metrics]
    if suites_present:
        header = "| 指标 | " + " | ".join(_SUITE_LABELS[s] for s in suites_present) + " |"
        divider = "|" + "---|" * (len(suites_present) + 1)
        lines.append(header)
        lines.append(divider)
        for metric in _METRIC_ORDER:
            if not all(metric in suite_metrics[s] for s in suites_present):
                continue
            row_values = " | ".join(suite_metrics[s][metric] for s in suites_present)
            lines.append(f"| {metric} | {row_values} |")

    # 分层表：逐 suite 渲染。suite 用二级标题，表用三级——两者的层级关系
    # 必须与它们的从属关系一致。
    for suite in suites_present:
        group_lines = render_group_tables(all_outcomes[suite])
        if group_lines:
            lines.append("")
            lines.append(f"## {_SUITE_LABELS[suite]}")
            lines.extend(group_lines)

    lines.append("")
    lines.extend(render_failure_table(suites_present, all_outcomes))

    # [R3-3] 基准有效性
    lines.append("")
    lines.append("## 基准有效性")
    lines.append(f"`generated_at`: {generated_at}")
    lines.append("")
    lines.append(
        "public suite 结果基于外部网站在生成时刻的实际内容，"
        "网站变化后本 artifact 不再代表当前行为，请以最新 artifact 为准。"
    )

    return "\n".join(lines) + "\n"


def _check_metered_steps(trace_dir, report):
    records = _load_step_records(trace_dir)
    boundary = 0
    summed = {}
    if len(records) != report["recorded_steps"]:
        raise ValueError("missing steps")
    for record in records:
        end = record["request_event_end"]
        if type(end) is not int or end < boundary:
            raise ValueError("invalid step boundary")
        boundary = end
    if boundary != report["request_tail_start"]:
        raise ValueError("missing request events")
    for block in [record["llm_usage"] for record in records] + [report["llm_usage_tail"]]:
        if not isinstance(block, dict):
            raise ValueError("invalid usage block")
        for caller, counts in block.items():
            bucket = summed.setdefault(caller, {})
            for field, value in counts.items():
                bucket[field] = bucket.get(field, 0) + value
    if summed != report["llm_usage"]:
        raise ValueError("step and tail usage mismatch")


def _validated_journal(trace_dir: str, outcome: CaseOutcome) -> bytes | None:
    """Verify request evidence and export only protected provider identifiers."""
    path = os.path.join(trace_dir, "requests.jsonl")
    try:
        events = []
        present = os.path.exists(path)
        if present:
            with open(path, encoding="utf-8") as stream:
                for line in stream:
                    event = json.loads(line)
                    validate_request_event(event)
                    events.append(protect_identifiers(event))
        with open(os.path.join(trace_dir, "report.json"), encoding="utf-8") as stream:
            report = json.load(stream)
        if present or "request_journal_complete" in report:
            if report["request_journal_complete"] is not True:
                raise ValueError("incomplete request journal")
            validate_complete_attempts(events)
            end = report["request_tail_end"]
            start = report["request_tail_start"]
            if type(end) is not int or type(start) is not int or not 0 <= start <= end <= len(events):
                raise ValueError("invalid journal boundaries")
            _check_metered_steps(trace_dir, report)
            for index, event in enumerate(events):
                phase = "agent" if index < end else "judge"
                if event["phase"] != phase or event["run_id"] != report["run_id"]:
                    raise ValueError("unexpected request source")
            if summarize_requests(events[:end]) != report["request_usage"]:
                raise ValueError("request totals mismatch")
            judge_events = events[end:]
            if outcome.judge_event_count is not None and (
                len(judge_events) != outcome.judge_event_count
                or summarize_requests(judge_events) != outcome.judge_request_usage
            ):
                raise ValueError("judge request totals mismatch")
        elif outcome.judge_event_count or any(
            record.get("request_event_end") is not None for record in _load_step_records(trace_dir)
        ):
            raise ValueError("missing request journal and report metadata")
        if present:
            return "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events).encode("utf-8")
        return None
    except (ValueError, TypeError, KeyError, AttributeError, OSError, RecursionError):
        raise ArtifactError("请求日志未通过字段、类型或完整性校验") from None


def _archive_case_traces(
    artifact_dir: str,
    all_outcomes: dict[str, list[CaseOutcome]],
    archive_case_ids: list[str],
) -> None:
    """将指定 case 的 trace 文件复制到 artifact 目录。

    DS-R3: --archive-case-traces 指定的 case 的 trace.jsonl、report.json 和
    截图（*.png）复制到 eval/artifacts/<dir>/traces/<case_id>/。

    [R3-1] 前置条件：DS-Y3（trace 脱敏与字段补全）已完成，归档的 trace
    已包含 trace_schema_version=3 的完整字段。L11（安全拦截 case）的
    trace 在 DS-Y3 Implementation Contract 下已不记录敏感输入值，可安全归档。

    错误处理：
    - case ID 不在 outcomes 中 → ArtifactError
    - case 的 trace_dir 不存在 → ArtifactError
    """
    id_to_outcomes = _archive_outcomes_by_case(all_outcomes)
    _archive_case_traces_preflight(all_outcomes, archive_case_ids)

    traces_dir = os.path.join(artifact_dir, "traces")
    os.makedirs(traces_dir, exist_ok=True)

    for case_id in archive_case_ids:
        runs = id_to_outcomes[case_id]
        for outcome in runs:
            assert outcome.agent_result is not None
            trace_dir = outcome.agent_result["trace_dir"]

            # 单轮沿用扁平的 traces/<case_id>/，多轮才按 run-<n> 分子目录。
            # CI 的归档理由校验用 `traces/([^/]+)/` 提取 case id，两种布局
            # 都能正确解析出同一个 case id，不需要改 CI。
            dest_dir = os.path.join(traces_dir, case_id)
            if len({run.run_index for run in runs}) > 1:
                dest_dir = os.path.join(dest_dir, f"run-{outcome.run_index}")
            os.makedirs(dest_dir, exist_ok=True)

            journal = _validated_journal(trace_dir, outcome)
            if journal is not None:
                with open(os.path.join(dest_dir, "requests.jsonl"), "wb") as stream:
                    stream.write(journal)
            for fname in os.listdir(trace_dir):
                if fname in {"trace.jsonl", "report.json"} or fname.endswith(".png"):
                    src = os.path.join(trace_dir, fname)
                    dst = os.path.join(dest_dir, fname)
                    if os.path.isfile(src):
                        shutil.copy2(src, dst)


def ensure_artifact_dir_available(artifact_dir: str, *, infra_state_dir: Path | None = None) -> None:
    """目录已存在且非空时抛 ArtifactError（忽略 .gitkeep），不覆盖旧证据。

    跑批脚本在**开跑之前**先调一次：写 artifact 是整场跑批的最后一步，只在那里
    检查的话，撞上占用要等几个小时才知道，那几个小时的运行结果没有别的出口。
    写入前仍然会再查一次——目录可能在跑批期间才被占上。
    """
    if infra_state_dir is not None:
        try:
            state_path = infra_state_dir.resolve()
            archive_path = Path(artifact_dir).resolve()
        except (OSError, RuntimeError) as exc:
            raise ArtifactError("无法解析 artifact 或连续故障状态目录") from exc
        if state_path.is_relative_to(archive_path):
            raise ArtifactError("连续故障状态目录必须位于 artifact 目录之外")
    if os.path.isdir(artifact_dir):
        existing = [name for name in os.listdir(artifact_dir) if name != ".gitkeep"]
        if existing:
            raise ArtifactError(f"artifact 目录已存在且非空，拒绝覆盖: {artifact_dir}")


def write_artifact(
    artifact_dir: str,
    all_outcomes: dict[str, list[CaseOutcome]],
    suite_metrics: dict[str, dict[str, str]],
    config: AgentConfig,
    suite_arg: str,
    case_arg: str | None,
    archive_case_ids: list[str] | None,
    git_info: tuple[str | None, bool] | None = None,
) -> None:
    """DS-R3: 生成可提交的评测 artifact。

    在指定目录下生成：
    - summary.md：人类可读的汇总报告
    - results.json：每个 case 的完整结构化结果
    - provenance.json：运行参数、模型信息、git commit 等
    - traces/<case_id>/：归档的 trace 文件（仅当 archive_case_ids 非空时）

    错误处理：
    - artifact 目录已存在且非空 → ArtifactError（不覆盖旧证据）
    - archive case 不存在或 trace 目录缺失 → ArtifactError
    - 任何写入失败 → ArtifactError（不得伪装成 eval 成功）
    """
    # 转为绝对路径
    artifact_dir = os.path.abspath(artifact_dir)

    ensure_artifact_dir_available(artifact_dir)

    # 收集 case_ids：多轮运行下同一条 case 会出现多次，这里按首次出现顺序
    # 去重。provenance 的 case_ids 回答的是"跑了哪些 case"，跑了几轮由
    # run_count 单独记录，两件事不该挤在同一个字段里表达。
    case_ids: list[str] = []
    seen_case_ids: set[str] = set()
    for suite in ("local", "public"):
        if suite in all_outcomes:
            for outcome in all_outcomes[suite]:
                cid = outcome.case.get("id", "?")
                if cid not in seen_case_ids:
                    seen_case_ids.add(cid)
                    case_ids.append(cid)
    # run_index 从 0 起，轮次总数是最大下标 + 1。
    run_count = 1 + max(
        (outcome.run_index
         for suite_outcomes in all_outcomes.values() for outcome in suite_outcomes),
        default=0,
    )

    git_commit, git_dirty = git_info if git_info is not None else _get_git_info()

    # 先预检归档输入；这一步不得创建最终 artifact 目录。
    if archive_case_ids:
        _archive_case_traces_preflight(all_outcomes, archive_case_ids)

    # 在同一父目录的临时目录完成全部写入，成功后一次发布。任何异常都会
    # 清理临时目录，最终目录不会留下可被误认为有效证据的半成品。
    parent_dir = os.path.dirname(artifact_dir)
    os.makedirs(parent_dir, exist_ok=True)
    staging_dir = tempfile.mkdtemp(prefix=".artifact-staging-", dir=parent_dir)
    try:
        # provenance.json
        provenance = build_provenance(
            config, suite_arg, case_arg, case_ids, git_commit, git_dirty, run_count,
        )
        provenance_path = os.path.join(staging_dir, "provenance.json")
        with open(provenance_path, "w", encoding="utf-8") as f:
            json.dump(provenance, f, ensure_ascii=False, indent=2)

        # results.json
        results = build_results_json(all_outcomes)
        results_path = os.path.join(staging_dir, "results.json")
        with open(results_path, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)

        # summary.md
        summary_md = render_artifact_summary(suite_metrics, all_outcomes, provenance)
        summary_path = os.path.join(staging_dir, "summary.md")
        with open(summary_path, "w", encoding="utf-8") as f:
            f.write(summary_md)

        # trace 归档
        if archive_case_ids:
            _archive_case_traces(staging_dir, all_outcomes, archive_case_ids)

        # 仅 .gitkeep 的预建目录允许被发布目录替换。
        if os.path.isdir(artifact_dir):
            gitkeep = os.path.join(artifact_dir, ".gitkeep")
            if os.path.isfile(gitkeep):
                os.unlink(gitkeep)
            os.rmdir(artifact_dir)
        os.replace(staging_dir, artifact_dir)

        logger.info("artifact 已生成: %s", artifact_dir)

    except ArtifactError:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise ArtifactError(f"写 artifact 失败: {exc}") from exc


def _archive_outcomes_by_case(
    all_outcomes: dict[str, list[CaseOutcome]],
) -> dict[str, list[CaseOutcome]]:
    """case id → 该 case 的全部运行，按运行顺序排列。

    多轮运行下每条 case 有多个 outcome，归档必须逐轮处理——`0/3` 这类
    稳定失败的证据价值恰恰在于三轮之间的差异，只留一轮就把它抹平了。
    """
    grouped: dict[str, list[CaseOutcome]] = {}
    for suite in ("local", "public"):
        for outcome in all_outcomes.get(suite, []):
            grouped.setdefault(outcome.case.get("id", "?"), []).append(outcome)
    return grouped


def _archive_case_traces_preflight(
    all_outcomes: dict[str, list[CaseOutcome]], archive_case_ids: list[str]
) -> None:
    """在写任何 artifact 文件前验证所有待归档 trace 的每一轮。"""
    # 复用复制函数的校验路径，但不让它触碰最终目录；空临时目录只用于调用
    # 前的防御性检查不会满足“写最终文件”的条件。
    id_to_outcomes = _archive_outcomes_by_case(all_outcomes)
    missing = [case_id for case_id in archive_case_ids if case_id not in id_to_outcomes]
    if missing:
        raise ArtifactError(f"--archive-case-traces 指定的 case 不存在: {', '.join(missing)}")
    for case_id in archive_case_ids:
        for outcome in id_to_outcomes[case_id]:
            label = case_id if outcome.run_index == 0 else f"{case_id}（第 {outcome.run_index + 1} 轮）"
            if outcome.agent_result is None:
                raise ArtifactError(f"--archive-case-traces 指定的 case {label} 没有产生 agent_result，无法归档 trace")
            trace_dir = outcome.agent_result["trace_dir"]
            if not trace_dir or not os.path.isdir(trace_dir):
                raise ArtifactError(f"--archive-case-traces 指定的 case {label} 的 trace 目录不存在: {trace_dir}")
            disk_records = _load_step_records(trace_dir)
            disk_outcome = CaseOutcome(case=outcome.case, agent_result=outcome.agent_result, step_records=disk_records)
            if not _has_complete_evidence(disk_outcome):
                raise ArtifactError(f"--archive-case-traces 指定的 case {label} 的 trace 未通过 v3 完整性/隐私契约预检")
            _validated_journal(trace_dir, outcome)
