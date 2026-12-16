"""agent/llm_usage.py 与其两个接入点（LLMClient / TraceLogger）的单元测试。

覆盖的是归因口径本身：谁的 token 记到哪个桶、重试算不算、采集区间之间是否
互不污染、逐步差分与整轮合计是否恒等。全部用伪造的 Message，不发起任何真实调用。
"""

import asyncio
import json
import tempfile
import types
from unittest.mock import AsyncMock, patch

import anthropic
import httpx2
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
    request = httpx2.Request("POST", "https://example.invalid/v1/messages")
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


async def test_reimport_two_first_attempts_and_unrecorded_tail(mock_client, tmp_path):
    from agent.request_usage import summarize_requests

    tracer = TraceLogger(str(tmp_path))
    mock_client.messages.create.side_effect = [_usage_message(90, 10), _usage_message(80, 20)]
    client = LLMClient(AgentConfig())
    with collect_llm_usage(tracer.run_id, sink=tracer.record_request_event) as acc:
        for step in range(2):
            await client.call_with_retry(caller_name="ActionSelector", parse_response=_first_text,
                                         model="m", max_tokens=40, messages=[])
            if step == 0:
                tracer.record(step, _OBS, "plan", _ACTION, _RESULT)
        tracer.write_report("task", {"llm_usage": acc.snapshot()})

    with collect_llm_usage(tracer.run_id, phase="judge", sink=tracer.record_request_event):
        mock_client.messages.create.side_effect = [_usage_message(10, 3)]
        await client.call_with_retry(caller_name="LLM Judge", parse_response=_first_text,
                                     model="m", max_tokens=40, messages=[])

    journal = [json.loads(line) for line in (tmp_path / tracer.run_id / "requests.jsonl").read_text().splitlines()]
    report = json.loads((tmp_path / tracer.run_id / "report.json").read_text())
    events = journal[:report["request_tail_end"]]
    assert events and all(event["phase"] == "agent" for event in events)
    judge = journal[report["request_tail_end"]:]
    assert judge and all(event["phase"] == "judge" for event in judge)
    starts = [e for e in events if e["event"] == "start"]
    assert len({e["logical_call_id"] for e in starts}) == 2
    assert [(e["run_id"], e["phase"], e["attempt"], e["caller"]) for e in starts] == [
        (tracer.run_id, "agent", 1, "selector")] * 2
    summary = summarize_requests(events)
    assert summary == summarize_requests(events * 2)
    assert (summary["attempts"], summary["http_responses"], summary["messages"]) == (2, 2, 2)
    assert summary["tokens"]["output_tokens"] == {"known_total": 30, "unknown_attempts": 0}
    assert report["request_usage"] == summary
    row, = _trace_rows(tracer)
    boundary = report["request_tail_start"]
    assert boundary == row["request_event_end"]
    assert summarize_requests(events[:boundary])["tokens"]["output_tokens"]["known_total"] == 10
    assert summarize_requests(events[boundary:])["tokens"]["output_tokens"]["known_total"] == 20
    for key, total in report["llm_usage"]["selector"].items():
        assert total == row["llm_usage"]["selector"][key] + report["llm_usage_tail"]["selector"][key]


async def test_agent_restores_outer_usage_even_if_browser_close_is_cancelled(tmp_path):
    from agent.agent_controller import AgentController

    controller = AgentController(AgentConfig(trace_dir=str(tmp_path)))
    controller.executor.open = AsyncMock(return_value={"success": False, "error_msg": "offline fixture"})
    controller.executor.close = AsyncMock(side_effect=asyncio.CancelledError)

    with collect_llm_usage() as previous:
        with pytest.raises(asyncio.CancelledError):
            await controller.run("fixture", "https://example.invalid")
        assert current_accumulator() is previous


async def test_native_sdk_cache_ttl_and_thinking_after_429(mock_client):
    from agent.request_usage import summarize_requests

    response = httpx2.Response(429, request=httpx2.Request("POST", "https://example.invalid"),
                              headers={"request-id": "req-limited"})
    message = _usage_message(12, 7, 5)
    message.usage = Usage(input_tokens=12, output_tokens=7, cache_read_input_tokens=5,
                          cache_creation_input_tokens=3,
                          cache_creation={"ephemeral_5m_input_tokens": 1, "ephemeral_1h_input_tokens": 2},
                          output_tokens_details={"thinking_tokens": 4})
    mock_client.messages.create.side_effect = [
        anthropic.RateLimitError("limited", response=response, body=None), message,
    ]
    with collect_llm_usage("run-judge", phase="judge") as acc, patch("asyncio.sleep", new=AsyncMock()):
        await LLMClient(AgentConfig()).call_with_retry(caller_name="LLM Judge", parse_response=_first_text,
                                                       model="m", messages=[], max_tokens=10)
    events = acc.requests.events
    assert len({e["logical_call_id"] for e in events}) == 1
    assert {e["phase"] for e in events} == {"judge"}
    assert [(e["attempt"], e["request_id"]) for e in events if e["event"] == "http_response"] == [
        (1, "req-limited"), (2, None)]
    summary = summarize_requests(events)
    assert (summary["attempts"], summary["http_responses"], summary["messages"]) == (2, 2, 1)
    assert acc.snapshot()["judge"]["calls"] == 1
    for name, count in {"total_input_tokens": 20, "uncached_input_tokens": 12,
                        "cache_creation_input_tokens": 3, "cache_creation_5m_tokens": 1,
                        "cache_creation_1h_tokens": 2, "reasoning_tokens": 4}.items():
        assert summary["tokens"][name] == {"known_total": count, "unknown_attempts": 1}


async def test_missing_key_records_local_preparation_failure(monkeypatch):
    from agent.exceptions import LLMError

    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with collect_llm_usage() as acc, pytest.raises(LLMError):
        await LLMClient(AgentConfig()).call_with_retry(caller_name="WebPlanner", parse_response=_first_text)
    finish = acc.requests.events[-1]
    assert finish["terminal_stage"] == "prepare"
    assert finish["http_sent"] is False and finish["image_attached"] is False
    assert acc.snapshot() == {}


@pytest.mark.parametrize("malformed", [False, True])
async def test_sdk_http_boundary_preserves_iterable_and_observes_decode_failure(monkeypatch, malformed):
    from agent import llm_client
    from agent.request_usage import summarize_requests

    def serve(request):
        assert json.loads(request.content)["messages"] == [{"role": "user", "content": "hello"}]
        assert request.headers["anthropic-version"] == "2026-10-21"
        assert request.headers["authorization"] == "Bearer test-key"
        assert "x-api-key" not in request.headers
        headers = {"content-type": "application/json", "request-id": "req-transport"}
        if malformed:
            return httpx2.Response(200, headers=headers, content=b"{")
        payload = _usage_message(10, 5).model_dump()
        payload["usage"]["cache_read_input_tokens"] = False
        return httpx2.Response(200, headers=headers, json=payload)

    # Exercise production client construction, retaining its real event hooks.
    http_client = anthropic.DefaultAsyncHttpxClient
    monkeypatch.setattr(anthropic, "DefaultAsyncHttpxClient",
                        lambda **kwargs: http_client(transport=httpx2.MockTransport(serve), **kwargs))
    with collect_llm_usage() as acc:
        try:
            call = LLMClient(AgentConfig()).call_with_retry(
                caller_name="WebPlanner", parse_response=_first_text, model="test", max_tokens=10,
                messages=iter([{"role": "user", "content": "hello"}]))
            if malformed:
                with pytest.raises(json.JSONDecodeError):
                    await call
            else:
                assert await call == "ok"
        finally:
            await llm_client._get_shared_anthropic_client().close()
    responses = [e for e in acc.requests.events if e["event"] == "http_response"]
    assert [(e["http_status"], e["request_id"]) for e in responses] == [(200, "req-transport")]
    summary = summarize_requests(acc.requests.events)
    assert summary["messages"] == (0 if malformed else 1)
    assert summary["tokens"]["cache_read_input_tokens"]["unknown_attempts"] == 1
    assert acc.requests.events[-1]["terminal_stage"] == ("response" if malformed else "success")


_VALID_ENVELOPE = {"type": "message", "role": "assistant", "id": "msg_test", "model": "test", "content": []}


@pytest.mark.parametrize("payload,messages", [
    ({}, 0),
    ({"error": {"message": "gateway error"}, "usage": {"output_tokens": 7}}, 0),
    ({"type": "message", "role": "assistant", "content": [], "usage": {"output_tokens": 7}}, 0),
    (dict(_VALID_ENVELOPE, content=[None], usage={"output_tokens": 7}), 0),
    (dict(_VALID_ENVELOPE, content=[{"type": "text"}], usage={"output_tokens": 7}), 0),
    (dict(_VALID_ENVELOPE, stop_reason={"type": "end_turn"}, usage={"output_tokens": 7}), 0),
    (dict(_VALID_ENVELOPE, stop_sequence=3, usage={"output_tokens": 7}), 0),
    (_VALID_ENVELOPE, 1),
])
async def test_sdk_message_envelope_count_is_independent_of_legacy_usage(monkeypatch, payload, messages):
    from agent import llm_client
    from agent.request_usage import summarize_requests

    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, json=payload))
    http_client = anthropic.DefaultAsyncHttpxClient
    monkeypatch.setattr(anthropic, "DefaultAsyncHttpxClient", lambda **kwargs: http_client(transport=transport, **kwargs))
    try:
        with collect_llm_usage() as acc:
            message = await LLMClient(AgentConfig()).call_with_retry(
                caller_name="WebPlanner", parse_response=lambda msg: msg, model="test", max_tokens=10, messages=[],
            )
    finally:
        await llm_client._get_shared_anthropic_client().close()

    assert isinstance(message, Message)  # The SDK accepts these non-message payloads.
    assert acc.snapshot()["planner"]["calls"] == 1
    summary = summarize_requests(acc.requests.events)
    assert (summary["http_responses"], summary["messages"]) == (1, messages)
    if "usage" in payload:
        assert summary["tokens"]["output_tokens"] == {"known_total": 7, "unknown_attempts": 0}
    else:
        assert summary["tokens"]["output_tokens"] == {"known_total": 0, "unknown_attempts": 1}


@pytest.mark.parametrize("redirect_status,method,forwarded_image", [(307, "POST", True), (303, "GET", False)])
async def test_sdk_preparation_redirect_and_journal_write_error(monkeypatch, tmp_path, redirect_status, method, forwarded_image):
    from agent import llm_client
    from agent.request_usage import summarize_requests

    paths = []

    def serve(request):
        paths.append((request.method, request.url.path))
        if request.url.path != "/redirected":
            return httpx2.Response(redirect_status, headers={"location": "/redirected"})
        return httpx2.Response(200, json=_usage_message(10, 5).model_dump())

    http_client = anthropic.DefaultAsyncHttpxClient
    monkeypatch.setattr(anthropic, "DefaultAsyncHttpxClient",
                        lambda **kwargs: http_client(transport=httpx2.MockTransport(serve), **kwargs))
    client = LLMClient(AgentConfig())
    kwargs = dict(caller_name="ActionSelector", parse_response=_first_text, model="m",
                  messages=[{"role": "user", "content": ({"type": "image", "source": {
                      "type": "base64", "media_type": "image/png", "data": "YQ=="}},)}])
    with collect_llm_usage() as local, pytest.raises(TypeError):
        await client.call_with_retry(**kwargs)
    assert not paths
    local_summary = summarize_requests(local.requests.events)
    assert local_summary["attempts"] == local_summary["unsent_attempts"] == 1
    assert all(field["unknown_attempts"] == 0 for field in local_summary["tokens"].values())
    assert local.requests.events[-1]["http_sent"] is False

    tracer = TraceLogger(str(tmp_path))

    def broken_sink(event):
        if event["event"] == "http_response":
            raise OSError("simulated journal write failure")
        tracer.record_request_event(event)

    try:
        with collect_llm_usage(tracer.run_id, sink=broken_sink) as acc:
            assert await client.call_with_retry(max_tokens=10, **kwargs) == "ok"
            tracer.write_report("task", {"llm_usage": acc.snapshot()})
            report = json.loads((tmp_path / tracer.run_id / "report.json").read_text())
            assert report["request_journal_complete"] is False
            assert report["request_tail_end"] == 1
            assert len((tmp_path / tracer.run_id / "requests.jsonl").read_text().splitlines()) == 1
    finally:
        await llm_client._get_shared_anthropic_client().close()
    assert len(paths) == 2 and paths[-1] == (method, "/redirected")
    events = acc.requests.events
    assert [(e["http_status"], e["image_attached"]) for e in events if e["event"] == "http_response"] == [
        (redirect_status, True), (200, forwarded_image)]
    summary = summarize_requests(events * 2)
    assert (summary["attempts"], summary["attempts_with_response"], summary["http_responses"]) == (1, 1, 2)


async def test_sdk_connection_failure_after_redirect_keeps_the_first_response(monkeypatch):
    from agent import llm_client
    from agent.exceptions import LLMError
    from agent.request_usage import summarize_requests

    def serve(request):
        if request.method == "POST":
            return httpx2.Response(303, headers={"location": "/redirected"})
        raise httpx2.ConnectTimeout("redirect target connection timed out", request=request)

    http_client = anthropic.DefaultAsyncHttpxClient
    monkeypatch.setattr(anthropic, "DefaultAsyncHttpxClient",
                        lambda **kwargs: http_client(transport=httpx2.MockTransport(serve), **kwargs))
    try:
        with collect_llm_usage() as acc, pytest.raises(LLMError):
            await LLMClient(AgentConfig(llm_retry=1)).call_with_retry(
                caller_name="WebPlanner", parse_response=_first_text, model="test", max_tokens=10, messages=[],
            )
    finally:
        await llm_client._get_shared_anthropic_client().close()

    response, = [event for event in acc.requests.events if event["event"] == "http_response"]
    assert response["http_status"] == 303 and response["http_sent"] is True
    finish = acc.requests.events[-1]
    assert finish["terminal_stage"] == "connect" and "http_sent" not in finish
    summary = summarize_requests(acc.requests.events)
    assert (summary["attempts"], summary["http_responses"], summary["unsent_attempts"]) == (1, 1, 0)


@pytest.mark.parametrize("failed_event", ["start", "finish"])
async def test_journal_write_failure_preserves_the_model_result(mock_client, failed_event):
    from agent.request_usage import summarize_requests

    mock_client.messages.create.return_value = _usage_message(10, 5)
    accepted_events = []

    def sink(event):
        if event["event"] == failed_event:
            raise OSError("journal unavailable")
        accepted_events.append(event)

    with collect_llm_usage(sink=sink) as acc:
        result = await LLMClient(AgentConfig()).call_with_retry(caller_name="WebPlanner", parse_response=_first_text)
    assert result == "ok"
    mock_client.messages.create.assert_awaited_once()
    assert not acc.requests.complete
    assert accepted_events == (acc.requests.events[:-1] if failed_event == "finish" else [])
    assert acc.requests.events[-1]["terminal_stage"] == "success"
    summary = summarize_requests(acc.requests.events)
    assert (summary["attempts"], summary["messages"], summary["unsent_attempts"]) == (1, 1, 0)
    assert summary["tokens"]["output_tokens"]["known_total"] == 5


async def test_sdk_connection_then_body_only_request_id(monkeypatch):
    from agent import llm_client
    from agent.exceptions import LLMError
    from agent.request_usage import summarize_requests

    def serve(request):
        if not calls:
            calls.append(request.url.path)
            raise httpx2.ConnectError("mock refusal", request=request)
        return httpx2.Response(429, json={"request_id": "req-body", "error": {"message": "private"}})

    calls = []
    factory = anthropic.DefaultAsyncHttpxClient
    monkeypatch.setattr(anthropic, "DefaultAsyncHttpxClient",
                        lambda **kwargs: factory(transport=httpx2.MockTransport(serve), **kwargs))
    try:
        with collect_llm_usage() as acc, patch("asyncio.sleep", new=AsyncMock()), pytest.raises(LLMError):
            await LLMClient(AgentConfig(llm_retry=2)).call_with_retry(
                caller_name="WebPlanner", parse_response=_first_text, model="test", messages=[], max_tokens=10)
    finally:
        await llm_client._get_shared_anthropic_client().close()
    summary = summarize_requests(acc.requests.events)
    assert summary["unsent_attempts"] == summary["http_responses"] == 1
    assert any(event.get("request_id") == "req-body" for event in acc.requests.events)
    assert "private" not in json.dumps(acc.requests.events)


def test_sensitive_request_id_is_safe_after_multiple_inputs(tmp_path):
    from agent.request_usage import validate_request_event

    tracer = TraceLogger(str(tmp_path))
    tracer.register_sensitive_value("123")
    tracer.register_sensitive_value("e")
    tracer.record_request_event(dict(run_id=tracer.run_id, phase="agent", logical_call_id="a" * 32,
                                     attempt=1, event="identity", request_id="req-123", response_id="pwd:abc"))
    event = json.loads((tmp_path / tracer.run_id / "requests.jsonl").read_text())
    assert event["request_id"] is None and event["response_id"] is None
    validate_request_event(event)


async def test_null_sdk_response_does_not_count_as_converted_message(mock_client):
    from agent.request_usage import summarize_requests

    mock_client.messages.create.return_value = None
    with collect_llm_usage() as acc:
        await LLMClient(AgentConfig()).call_with_retry(
            caller_name="ActionSelector", parse_response=lambda msg: msg, model="test", messages=[], max_tokens=10)
    assert acc.snapshot()["selector"]["calls"] == 1
    summary = summarize_requests(acc.requests.events)
    assert (summary["http_responses"], summary["messages"], summary["unsent_attempts"]) == (0, 0, 0)


async def test_request_observer_skips_malformed_block_when_looking_for_images():
    from agent.request_usage import RequestLedger, measure_attempt, observe_prepared_request

    request = httpx2.Request("POST", "https://example.test", json={"messages": [{"content": [
        {"type": []}, {"type": "image"},
    ]}]})
    ledger = RequestLedger()
    with measure_attempt(ledger, "a" * 32, 1, "selector", "anthropic") as observation:
        await observe_prepared_request(request)
        observation.response(200)

    response, = [event for event in ledger.events if event["event"] == "http_response"]
    assert response["image_attached"] is True
