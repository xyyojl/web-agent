"""LLM token 用量的采集与归因。

累加器经 contextvars 沿 await 链传递，调用方无需逐层传参——`browser_extract()`
是自由函数，隔着 executor 的动作分发，没有可以挂载 sink 的对象。

归因口径（改动前先读，这几条决定了数字的含义）：

- 计入每一次拿到 HTTP 200 的调用，**含输出不可用（`LLMOutputRetry`）而被重试掉的
  那几次**——它们同样消耗了 token。HTTP 层失败（429 / 5xx）没有响应体，无从计入。
  `calls` 独立计数，使重试次数可见。
- `cache_read_input_tokens` 与 `input_tokens` 分开累加：命中缓存的输入与新输入
  计价不同，合并后无法区分"提示词变短"和"缓存生效"。
- 不统计 `cache_creation_input_tokens`：实测当前服务端的响应 JSON 无此字段
  （SDK 解析为 None），补零会得到一个无法与真实 0 区分的字段。
"""

import contextvars
import logging
from contextlib import contextmanager
from typing import Iterator

from agent.request_usage import RequestLedger

logger = logging.getLogger(__name__)

# 累加的三项。刻意不包含 cache_creation_input_tokens，理由见模块 docstring。
USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens")

# agent/decider.py 引用此常量作 caller_name，避免日志字面量与下表两处各写一份。
CALLER_MERGED_DECIDER = "MergedDecider"

# caller_name（日志前缀）→ 写进 artifact 的稳定键名。两者刻意解耦：日志措辞可以改，
# 键名是口径的一部分。未登记的调用方落进 "other" 并打 warning，不静默并入已有的桶。
CALLER_USAGE_KEYS = {
    "WebPlanner": "planner",
    "ActionSelector": "selector",
    "browser_extract": "extractor",
    "LLM Judge": "judge",
    # 合并臂单独一个桶：它对应的是 planner + selector 之和。
    CALLER_MERGED_DECIDER: "merged_decider",
}
_UNKNOWN_CALLER_KEY = "other"


def usage_key_for(caller_name: str) -> str:
    key = CALLER_USAGE_KEYS.get(caller_name)
    if key is None:
        logger.warning("未登记的 LLM 调用方 %r，token 用量记入 %r", caller_name, _UNKNOWN_CALLER_KEY)
        return _UNKNOWN_CALLER_KEY
    return key


def _int_field(usage: object, name: str) -> int:
    """从 SDK 的 usage 对象取一个计数字段；缺失或非整数按 0 计。

    input_tokens / output_tokens 按 API 契约必然存在；
    cache_read_input_tokens 缺失时按 0 读，含义是"这次没有缓存命中"。
    """
    value = getattr(usage, name, None)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


class LLMUsageAccumulator:
    """一次采集区间内、按调用方分列的 token 累加器。"""

    def __init__(self, run_id=None, phase="agent", sink=None) -> None:
        self.requests = RequestLedger(run_id, phase, sink)
        self._by_caller: dict[str, dict[str, int]] = {}

    def add_message(self, caller_name: str, message: object) -> None:
        usage = getattr(message, "usage", None)
        if usage is None:
            # 响应里没有 usage：记一次调用，但不虚构任何 token 数。
            logger.warning("%s 的响应未携带 usage，仅计入调用次数", caller_name)
        bucket = self._by_caller.setdefault(
            usage_key_for(caller_name), {"calls": 0, **{f: 0 for f in USAGE_FIELDS}}
        )
        bucket["calls"] += 1
        if usage is not None:
            for field in USAGE_FIELDS:
                bucket[field] += _int_field(usage, field)

    def snapshot(self) -> dict[str, dict[str, int]]:
        """当前累计值的深拷贝，供调用方做差分（tracer 的逐步归因用它）。"""
        return {caller: dict(counts) for caller, counts in self._by_caller.items()}

    def totals(self) -> dict[str, int]:
        """跨全部调用方的合计。"""
        return totals_of(self._by_caller)


def totals_of(block: dict[str, dict[str, int]]) -> dict[str, int]:
    """把「按调用方分列」的一块用量汇总成单层合计。"""
    result = {"calls": 0, **{field: 0 for field in USAGE_FIELDS}}
    for counts in block.values():
        for key in result:
            result[key] += int(counts.get(key, 0))
    return result


def usage_delta(
    current: dict[str, dict[str, int]], previous: dict[str, dict[str, int]]
) -> dict[str, dict[str, int]]:
    """两次快照之差，即这段区间内新增的用量。

    tracer 用它把「整轮累计」切成「这一步花了多少」，与 duration_ms 以上一次
    record() 为基准是同一套做法。差值全为 0 的调用方不出现在结果里。
    """
    delta: dict[str, dict[str, int]] = {}
    for caller, counts in current.items():
        before = previous.get(caller, {})
        diff = {key: int(value) - int(before.get(key, 0)) for key, value in counts.items()}
        if any(diff.values()):
            delta[caller] = diff
    return delta


_active: contextvars.ContextVar[LLMUsageAccumulator | None] = contextvars.ContextVar(
    "llm_usage_accumulator", default=None
)


def activate(run_id=None, phase="agent", sink=None) -> tuple[LLMUsageAccumulator, contextvars.Token]:
    """开始采集，返回 (累加器, 供 deactivate 使用的 token)。

    语义与 collect_llm_usage() 相同，供本来就有 try/finally 的调用方使用
    （AgentController.run() 最外层已有一个释放浏览器资源的 finally）。
    """
    accumulator = LLMUsageAccumulator(run_id, phase, sink)
    return accumulator, _active.set(accumulator)


def deactivate(token: contextvars.Token) -> None:
    """结束 activate() 开启的采集区间。"""
    _active.reset(token)


@contextmanager
def collect_llm_usage(run_id=None, phase="agent", sink=None) -> Iterator[LLMUsageAccumulator]:
    """在这个区间内发生的全部 LLM 调用都记进 yield 出来的累加器。

    AgentController.run() 为整轮开一个，Eval 层在 Verifier.verify() 外面单独开
    一个：判定开销与任务成本必须分开统计。
    """
    accumulator, token = activate(run_id, phase, sink)
    try:
        yield accumulator
    finally:
        deactivate(token)


def current_accumulator() -> LLMUsageAccumulator | None:
    """当前生效的累加器；不在任何采集区间内时为 None。"""
    return _active.get()


def record_message(caller_name: str, message: object) -> None:
    """记一次已经拿到响应的 LLM 调用。不在采集区间内时是空操作。"""
    accumulator = _active.get()
    if accumulator is not None:
        accumulator.add_message(caller_name, message)
