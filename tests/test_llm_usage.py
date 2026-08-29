"""agent/llm_usage.py 与其两个接入点（LLMClient / TraceLogger）的单元测试。

覆盖的是归因口径本身：谁的 token 记到哪个桶、重试算不算、采集区间之间是否
互不污染、逐步差分与整轮合计是否恒等。全部用伪造的 Message，不发起任何真实调用。
"""

import json
import tempfile
import types
from unittest.mock import AsyncMock, patch

import anthropic
import httpx
import pytest
from anthropic.types import Message, TextBlock, Usage

from agent.config import AgentConfig
from agent.llm_client import LLMClient, LLMOutputRetry
from agent.llm_usage import (
    CALLER_MERGED_DECIDER,
    CALLER_USAGE_KEYS,
    LLMUsageAccumulator,
    collect_llm_usage,
    current_accumulator,
    record_message,
    totals_of,
    usage_delta,
    usage_key_for,
)
from agent.tracer import TraceLogger


def _usage_message(input_tokens: int, output_tokens: int, cache_read: int = 0) -> Message:
    return Message(
        id="msg_1",
        content=[TextBlock(type="text", text="ok")],
        model="sensenova-6.8-flash-lite",
        role="assistant",
        stop_reason="end_turn",
        stop_sequence=None,
        type="message",
        usage=Usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read,
        ),
    )


def _fake(input_tokens: int, output_tokens: int, cache_read: int = 0):
    """轻量替身：只需要 .usage 的三个计数字段时用它，省去构造完整 Message。"""
    return types.SimpleNamespace(
        usage=types.SimpleNamespace(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read,
        )
    )


# ---------- 归因键 ----------

def test_all_real_callers_have_a_registered_usage_key():
    """全部真实调用方必须都在表里，否则用量会静默落进 other。

    caller_name 的字面量分散在 planner / action_selector / browser_tools /
    verifier / decider 五个文件里；谁改了措辞而忘了同步这张表，这条会红。
    消融实验的主要因变量就是 token，合并臂一旦落进 other，整组对比就废了。
    """
    assert set(CALLER_USAGE_KEYS) == {
        "WebPlanner", "ActionSelector", "browser_extract", "LLM Judge", CALLER_MERGED_DECIDER,
    }
    assert set(CALLER_USAGE_KEYS.values()) == {
        "planner", "selector", "extractor", "judge", "merged_decider",
    }


def test_unregistered_caller_falls_into_other_instead_of_vanishing(caplog):
    with caplog.at_level("WARNING"):
        assert usage_key_for("SomeNewCaller") == "other"
    assert "未登记" in caplog.text


# ---------- 累加器 ----------

def test_accumulator_sums_per_caller_and_counts_calls():
    acc = LLMUsageAccumulator()
    acc.add_message("WebPlanner", _fake(500, 40))
    acc.add_message("WebPlanner", _fake(700, 50))
    acc.add_message("ActionSelector", _fake(620, 25, cache_read=100))

    snapshot = acc.snapshot()
    assert snapshot["planner"] == {
        "calls": 2, "input_tokens": 1200, "output_tokens": 90, "cache_read_input_tokens": 0,
    }
    assert snapshot["selector"]["cache_read_input_tokens"] == 100
    assert acc.totals() == {
        "calls": 3, "input_tokens": 1820, "output_tokens": 115, "cache_read_input_tokens": 100,
    }


def test_snapshot_is_a_copy_so_callers_cannot_corrupt_the_accumulator():
    """tracer 会拿快照做差分并留存，它必须是拷贝而不是内部字典的别名。"""
    acc = LLMUsageAccumulator()
    acc.add_message("WebPlanner", _fake(10, 1))
    snapshot = acc.snapshot()
    snapshot["planner"]["input_tokens"] = 999999
    assert acc.snapshot()["planner"]["input_tokens"] == 10


def test_response_without_usage_counts_the_call_but_invents_no_tokens(caplog):
    """没有 usage 的响应记调用次数、不虚构 token——0 和"没测"必须能区分。"""
    acc = LLMUsageAccumulator()
    with caplog.at_level("WARNING"):
        acc.add_message("WebPlanner", types.SimpleNamespace())
    assert acc.snapshot()["planner"] == {
        "calls": 1, "input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
    }
    assert "未携带 usage" in caplog.text


def test_bool_valued_token_field_is_not_counted_as_one():
    """isinstance(True, int) 为真；不挡住的话一个写错类型的字段会变成 1 个 token。"""
    acc = LLMUsageAccumulator()
    acc.add_message("WebPlanner", types.SimpleNamespace(
        usage=types.SimpleNamespace(input_tokens=True, output_tokens=5, cache_read_input_tokens=None)
    ))
    counts = acc.snapshot()["planner"]
    assert (counts["input_tokens"], counts["output_tokens"], counts["cache_read_input_tokens"]) == (0, 5, 0)


# ---------- 差分 ----------

def test_usage_delta_returns_only_what_changed():
    previous = {"planner": {"calls": 1, "input_tokens": 500, "output_tokens": 40}}
    current = {
        "planner": {"calls": 2, "input_tokens": 1200, "output_tokens": 90},
        "selector": {"calls": 1, "input_tokens": 620, "output_tokens": 25},
    }
    assert usage_delta(current, previous) == {
        "planner": {"calls": 1, "input_tokens": 700, "output_tokens": 50},
        "selector": {"calls": 1, "input_tokens": 620, "output_tokens": 25},
    }


def test_usage_delta_drops_callers_with_no_change():
    """没动过的调用方整个不出现，否则每一步都拖着几个空桶。"""
    same = {"planner": {"calls": 1, "input_tokens": 500, "output_tokens": 40}}
    assert usage_delta(same, same) == {}


# ---------- 采集区间 ----------

def test_recording_outside_any_region_is_a_no_op():
    assert current_accumulator() is None
    record_message("WebPlanner", _fake(100, 10))  # 不应抛异常


def test_two_regions_do_not_leak_into_each_other():
    """agent 成本与评测开销靠"两个不重叠的区间"在源头分开，这条守住那个前提。"""
    with collect_llm_usage() as first:
        record_message("WebPlanner", _fake(500, 40))
    with collect_llm_usage() as second:
        record_message("LLM Judge", _fake(300, 20))

    assert set(first.snapshot()) == {"planner"}
    assert set(second.snapshot()) == {"judge"}
    assert current_accumulator() is None


def test_inner_region_shadows_outer_and_restores_it_on_exit():
    with collect_llm_usage() as outer:
        record_message("WebPlanner", _fake(100, 10))
        with collect_llm_usage() as inner:
            record_message("LLM Judge", _fake(200, 20))
        assert current_accumulator() is outer
        record_message("WebPlanner", _fake(100, 10))

    assert outer.totals()["input_tokens"] == 200
    assert inner.totals()["input_tokens"] == 200
    assert set(inner.snapshot()) == {"judge"}


# ---------- LLMClient 接入 ----------

@pytest.fixture(autouse=True)
def _reset_shared_client(monkeypatch):
    import agent.llm_client as llm_client_module

    llm_client_module._shared_anthropic_client = None
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    yield
    llm_client_module._shared_anthropic_client = None


@pytest.fixture
def mock_client():
    client = AsyncMock()
    with patch("anthropic.AsyncAnthropic", return_value=client):
        yield client


def _first_text(message: Message) -> str:
    block = message.content[0]
    assert isinstance(block, TextBlock)
    return block.text


async def test_client_records_usage_on_success(mock_client):
    mock_client.messages.create = AsyncMock(return_value=_usage_message(60, 2))
    with collect_llm_usage() as acc:
        await LLMClient(AgentConfig()).call_with_retry(
            caller_name="WebPlanner", parse_response=_first_text,
            model="m", max_tokens=10, messages=[],
        )
    assert acc.snapshot()["planner"] == {
        "calls": 1, "input_tokens": 60, "output_tokens": 2, "cache_read_input_tokens": 0,
    }


async def test_client_counts_attempts_whose_output_was_rejected(mock_client):
    """HTTP 200 但输出不可用而被重试掉的那次同样烧了 token，必须计入。

    漏掉它，"靠多重试换成功率"的方案在成本上就会显得比实际便宜——而
    llm_error 那类基础设施故障恰恰是"连续 3 次拿到空 content"，不是理论情况。
    """
    mock_client.messages.create = AsyncMock(
        side_effect=[_usage_message(800, 0), _usage_message(830, 30)]
    )
    rejected_once = {"done": False}

    def parse(message: Message) -> str:
        if not rejected_once["done"]:
            rejected_once["done"] = True
            raise LLMOutputRetry("空输出")
        return _first_text(message)

    with collect_llm_usage() as acc, patch("asyncio.sleep", new=AsyncMock()):
        await LLMClient(AgentConfig(llm_retry=3)).call_with_retry(
            caller_name="ActionSelector", parse_response=parse,
            model="m", max_tokens=10, messages=[],
        )

    assert acc.snapshot()["selector"] == {
        "calls": 2, "input_tokens": 1630, "output_tokens": 30, "cache_read_input_tokens": 0,
    }


async def test_failed_http_request_contributes_nothing(mock_client):
    """429 / 5xx 拿不到响应体，也就没有 usage 可计——不存在"算不算"的选择。"""
    request = httpx.Request("POST", "https://example.invalid/v1/messages")
    mock_client.messages.create = AsyncMock(
        side_effect=[
            anthropic.APIConnectionError(message="boom", request=request),
            _usage_message(60, 2),
        ]
    )
    with collect_llm_usage() as acc, patch("asyncio.sleep", new=AsyncMock()):
        await LLMClient(AgentConfig(llm_retry=3)).call_with_retry(
            caller_name="WebPlanner", parse_response=_first_text,
            model="m", max_tokens=10, messages=[],
        )
    assert acc.snapshot()["planner"]["calls"] == 1


# ---------- TraceLogger 接入 ----------

_OBS = {
    "url": "http://localhost:8080/x.html", "title": "t",
    "visible_text_summary": "text", "interactive_elements": [], "screenshot_path": "",
}
_ACTION = {"action": "click", "selector": "css=#a", "reason": "r", "text": None}
_RESULT = {"success": True, "page_changed": True, "output": None, "error_msg": None}


def _trace_rows(tracer: TraceLogger) -> list[dict]:
    with open(tracer.trace_path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def test_trace_attributes_usage_per_step_and_sums_back_to_the_run_total():
    """逐步差分之和必须恒等于整轮合计——这是归因没有漏账的机械证明。"""
    with collect_llm_usage() as acc:
        tracer = TraceLogger(tempfile.mkdtemp())
        record_message("WebPlanner", _fake(500, 40))
        record_message("ActionSelector", _fake(620, 25))
        tracer.record(0, _OBS, "plan", _ACTION, _RESULT)
        record_message("WebPlanner", _fake(700, 50))
        record_message("browser_extract", _fake(900, 120))
        tracer.record(1, _OBS, "plan", _ACTION, _RESULT)

    rows = _trace_rows(tracer)
    assert set(rows[0]["llm_usage"]) == {"planner", "selector"}
    assert set(rows[1]["llm_usage"]) == {"planner", "extractor"}

    merged: dict[str, dict[str, int]] = {}
    for row in rows:
        for caller, counts in row["llm_usage"].items():
            bucket = merged.setdefault(caller, {})
            for key, value in counts.items():
                bucket[key] = bucket.get(key, 0) + value
    assert totals_of(merged) == totals_of(acc.snapshot())


def test_trace_usage_is_null_when_nothing_is_collecting():
    """不在采集区间内时是 null（没测），不是 0（测了、花了 0）。"""
    tracer = TraceLogger(tempfile.mkdtemp())
    tracer.record(0, _OBS, "plan", _ACTION, _RESULT)
    assert _trace_rows(tracer)[0]["llm_usage"] is None
