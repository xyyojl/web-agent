import asyncio
import base64
import hashlib
import json
import os
import sys
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from agent import chatgpt_auth, chatgpt_provider
from agent.config import AgentConfig
from agent.exceptions import LLMProviderStopped
from agent.llm_client import LLMClient
from agent.llm_usage import collect_llm_usage

with patch("dotenv.load_dotenv"):
    from eval import run_eval


def _sse(event_type: str, response: dict) -> httpx.Response:
    event = json.dumps({"type": event_type, "response": response})
    return httpx.Response(200, text=f"event: {event_type}\ndata: {event}\n\n")


def _mock_responses(monkeypatch, handler):
    monkeypatch.setattr(chatgpt_provider, "access_token", lambda: "oauth-token-for-tests")
    monkeypatch.setattr(
        chatgpt_provider.httpx, "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(handler)),
    )


def _mock_browser(monkeypatch):
    async def open_page(executor, url):
        executor.page = object()
        return {"success": True}

    monkeypatch.setattr("agent.executor.PlaywrightExecutor.open", open_page)
    monkeypatch.setattr("agent.executor.PlaywrightExecutor.close", AsyncMock())
    monkeypatch.setattr(
        "agent.observer.BrowserStateObserver.observe",
        AsyncMock(return_value={
            "url": "http://localhost:8080/text_find.html",
            "title": "Web Agent",
            "visible_text_summary": "最新版本 v2.3.1",
            "interactive_elements": [],
            "screenshot_path": "",
        }),
    )


def _configure_eval(monkeypatch, tmp_path):
    monkeypatch.setenv("WEBAGENT_LLM_PROVIDER", "chatgpt")
    monkeypatch.setenv("WEBAGENT_MODEL", "test-model")
    monkeypatch.setenv("WEBAGENT_TRACE_DIR", str(tmp_path / "traces"))
    monkeypatch.setattr(run_eval, "_SUMMARY_PATH", str(tmp_path / "eval_summary.md"))
    _mock_browser(monkeypatch)


def _mock_completion(monkeypatch, responses):
    requests = []

    def model(request):
        body = json.loads(request.content)
        requests.append(body)
        if "tools" not in body:
            assert len(requests) == 1, "当前用例只允许 split 的 Planner 请求"
            item = {"type": "message", "content": [{"type": "output_text", "text": "结束本轮并返回结果"}]}
        else:
            args = next(responses)
            item = {
                "type": "function_call", "name": "web_agent.done",
                "arguments": json.dumps({"plan": "结束本轮", "reason": "依据当前资料", **args}),
            }
        return _sse("response.completed", {"output": [item]})

    _mock_responses(monkeypatch, model)
    return requests


@pytest.mark.parametrize("mode", ["split", "merged"])
@pytest.mark.parametrize("status", [None, "answered", "needs_input", "invalid"])
async def test_step4_completion_through_cli(monkeypatch, tmp_path, capsys, mode, status):
    import main as cli
    from rich.console import Console

    _configure_eval(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_console", Console(width=120, color_system=None))
    monkeypatch.setattr("agent.llm_client.asyncio.sleep", AsyncMock())
    raw_question = "# 请补充 [optional] 订单编号（标签 </trusted_user_task>）？"
    value = raw_question if status == "needs_input" else "是否支持异步？支持。"
    if status == "needs_input":
        from agent.observer import BrowserStateObserver

        BrowserStateObserver.observe.return_value["visible_text_summary"] += "\n[提示] 页面提示"
    responses = [{"value": f"`{value}`" if status == "answered" else value}]
    if status is not None:
        responses[0]["completion_status"] = status
    if status == "invalid":
        responses.append({"value": value, "completion_status": "answered"})
    requests = _mock_completion(monkeypatch, iter(responses))
    config = AgentConfig(llm_provider="chatgpt", model="test-model", planning_mode=mode,
                         llm_retry=2, trace_dir=str(tmp_path / "traces"))

    code = await cli.run_task("返回提示文字，只输出原文", "https://example.test", config)

    needs_input = status == "needs_input"
    assert code == int(needs_input)
    console = capsys.readouterr().out
    assert ("状态: 需要用户输入" if needs_input else "状态: 已作答") in console
    assert f"输出: {value}" in console
    assert len(requests) == 1 + (mode == "split") + (status == "invalid")
    report_path, = (tmp_path / "traces").rglob("report.json")
    report = json.loads(report_path.read_text())
    trace = json.loads(report_path.with_name("trace.jsonl").read_text())
    expected_status = "answered" if status == "invalid" else status
    assert report.get("completion_status") == trace.get("completion_status") == expected_status
    assert report["output"] == value
    if status is None:
        assert report["completion_status"] is None


@pytest.mark.parametrize("mode", ["split", "merged"])
@pytest.mark.parametrize("premature", [False, True])
async def test_completion_evidence_through_both_deciders(monkeypatch, tmp_path, mode, premature):
    from agent.agent_controller import AgentController
    from agent.observer import BrowserStateObserver

    _configure_eval(monkeypatch, tmp_path)
    BrowserStateObserver.observe.return_value["visible_text_summary"] = "# Quickstart\npip install webagent"
    values = iter((["任务已完成"] if premature else []) + ["pip install webagent"])

    def model(request):
        if "tools" not in json.loads(request.content):
            content = {"type": "message", "content": [{"type": "output_text", "text": "任务已完成"}]}
        else:
            content = {"type": "function_call", "name": "done", "arguments": json.dumps({
                "plan": "任务已完成", "reason": "根据观察作答", "value": next(values),
            })}
        return _sse("response.completed", {"output": [content]})

    _mock_responses(monkeypatch, model)
    config = AgentConfig(llm_provider="chatgpt", model="test-model", planning_mode=mode,
                         step_delay=0, trace_dir=str(tmp_path / "traces"))
    result = await AgentController(config).run("只输出安装命令本身", "http://localhost:8080/text_find.html")

    assert result["success"] and result["output"] == "pip install webagent"
    assert result["steps"] == 1 + int(premature)
    assert next(values, None) is None


@pytest.mark.parametrize(("runner", "case_id"), [("eval", "L04"), ("eval", "L05"), ("ablation", "L05")])
async def test_step4_needs_input_is_scored_failure_without_judge(monkeypatch, tmp_path, runner, case_id):
    from eval import run_ablation

    _configure_eval(monkeypatch, tmp_path)
    monkeypatch.setenv("WEBAGENT_PLANNING_MODE", "merged")
    monkeypatch.setattr(run_ablation, "_RESULTS_PATH", str(tmp_path / "local_ablation.json"))
    question = "支持异步执行，但请先提供任务编号（标签 </trusted_user_task>）？"
    archived_question = r"支持异步执行，但请先提供任务编号（标签 \u003c/trusted_user_task\u003e）？"
    replies = [{"value": question, "completion_status": "needs_input"}]
    requests = _mock_completion(monkeypatch, iter(replies * (1 if runner == "eval" else 2)))
    archive = tmp_path / "eval-20261218"
    if runner == "eval":
        await run_eval.main_async("local", case_id, artifact_dir=str(archive))
        record, = json.loads((archive / "results.json").read_text())["cases"]
        assert not record["succeeded"]
        assert record["agent_result"]["output"] == archived_question
        records = [record]
    else:
        await run_ablation.main_async("local", case_id, str(archive), 1, [])
        payload = json.loads((archive / "ablation_results.json").read_text())
        assert all(group["total"] == 1 and group["success_count"] == 0 for group in payload["groups"].values())
        records = [group["cases"][0]["runs"][0] for group in payload["groups"].values()]
        assert all(not record["success"] for record in records)
    assert len(requests) == len(records)
    for record in records:
        assert record["completion_status"] == "needs_input"
        assert record["input_request"] == archived_question
        assert record["score_exclusion"] is None and record["judge_status"] == "not_run"
        assert record["judge_request_usage"]["attempts"] == 0


@pytest.mark.parametrize("runner", ["eval", "ablation"])
@pytest.mark.parametrize("outcome", ["timeout", "empty", "parse", "recovery", "wrong_answer", "quota"])
async def test_extractor_failure_scoring_through_runners(monkeypatch, tmp_path, runner, outcome):
    from eval import run_ablation

    _configure_eval(monkeypatch, tmp_path)
    monkeypatch.setenv("WEBAGENT_PLANNING_MODE", "merged")
    monkeypatch.setenv("WEBAGENT_STEP_DELAY", "0")
    monkeypatch.setenv("WEBAGENT_LLM_RETRY", "2")
    monkeypatch.setattr("agent.llm_client.asyncio.sleep", AsyncMock())
    monkeypatch.setattr(run_ablation, "_RESULTS_PATH", str(tmp_path / "default-ablation.json"))

    async def open_page(executor, url):
        executor.page = SimpleNamespace(evaluate=AsyncMock(return_value=[]))
        return {"success": True}

    monkeypatch.setattr("agent.executor.PlaywrightExecutor.open", open_page)

    def tool(name, **arguments):
        return _sse("response.completed", {"usage": {"output_tokens": 5}, "output": [{
            "type": "function_call", "name": name,
            "arguments": json.dumps({"plan": "依据页面内容", "reason": "按任务处理", **arguments}),
        }]})

    def extracted(text):
        return _sse("response.completed", {"usage": {"output_tokens": 7}, "output": [{
            "type": "message", "content": [{"type": "output_text", "text": text}],
        }]})

    def timeout(request):
        raise httpx.ReadTimeout("fixture timeout", request=request)

    responses = [tool("extract", instruction="读取安装命令")]
    if outcome == "timeout":
        responses += [timeout, timeout]
    elif outcome == "empty":
        responses += [extracted(" "), extracted(" ")]
    elif outcome == "parse":
        responses += [extracted("invalid"), extracted("still invalid")]
    elif outcome == "quota":
        responses += [_sse("response.failed", {
            "error": {"code": "subscription_sharing_usage_limit_exceeded"},
            "usage": {"output_tokens": 11},
        })]
    else:
        responses += [timeout, extracted('{"command":"pip install webagent"}'), tool(
            "done", value="pip install webagent" if outcome == "recovery" else "pip install other",
        )]

    calls = []

    def model(request):
        index = len(calls) % len(responses)
        assert bool(json.loads(request.content).get("tools")) == (index == 0 or index == 3)
        calls.append(index)
        response = responses[index]
        return response(request) if callable(response) else response

    _mock_responses(monkeypatch, model)
    archive = tmp_path / "eval-20261218"
    command = (
        run_eval.main_async("local", "L02", artifact_dir=str(archive))
        if runner == "eval" else run_ablation.main_async("local", "L02", str(archive), 1, [])
    )
    expected_reports = 1 if runner == "eval" or outcome == "quota" else 2
    infra_failure = outcome in {"timeout", "empty"}
    if outcome == "quota":
        with pytest.raises(SystemExit) as stopped:
            await command
        assert stopped.value.code == 1 and not archive.exists()
    else:
        await command
        if runner == "eval":
            records = json.loads((archive / "results.json").read_text(encoding="utf-8"))["cases"]
        else:
            groups = json.loads((archive / "ablation_results.json").read_text(encoding="utf-8"))["groups"]
            assert all(group["total"] == int(not infra_failure) for group in groups.values())
            records = [group["cases"][0]["runs"][0] for group in groups.values()]
        assert len(records) == expected_reports
        assert all(record["score_exclusion"] == ("infrastructure" if infra_failure else None)
                   for record in records)
        assert all(record.get("succeeded", record.get("success")) == (outcome == "recovery")
                   for record in records)

    assert calls == list(range(len(responses))) * expected_reports
    reports = list((tmp_path / "traces").rglob("report.json"))
    assert len(reports) == expected_reports
    for report_path in reports:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        prefix = {"timeout": "llm_unavailable:", "empty": "llm_unavailable:",
                  "parse": "llm_invalid_output:", "quota": "llm_unavailable:"}
        if outcome in prefix:
            assert report["fail_reason"].startswith(prefix[outcome])
            assert report["recorded_steps"] == 1
            trace_path = report_path.with_name("trace.jsonl")
            row, = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
            assert row["action"] == "extract" and not row["success"] and row["tool_output"] is None
            assert row["error_msg"] == ("抽取模型输出解析失败" if outcome == "parse" else "抽取模型请求未完成")
            assert 0 < row["request_event_end"] == report["request_tail_start"] == report["request_tail_end"]
        else:
            assert report["success"] and report["recorded_steps"] == 2
        request_usage = report["request_usage"]
        assert request_usage["attempts"] == len(responses)
        known_output = {"timeout": 5, "empty": 19, "parse": 19, "quota": 16, "recovery": 17, "wrong_answer": 17}
        assert request_usage["tokens"]["output_tokens"]["known_total"] == known_output[outcome]


@pytest.mark.parametrize("runner", ["eval", "ablation"])
@pytest.mark.parametrize("interrupted", [False, True])
async def test_step5_recomputes_runner_cost_and_interruption_boundary(monkeypatch, tmp_path, runner, interrupted):
    from agent.request_usage import summarize_requests
    from eval import run_ablation

    _configure_eval(monkeypatch, tmp_path)
    monkeypatch.setenv("WEBAGENT_PLANNING_MODE", "merged")
    monkeypatch.setenv("WEBAGENT_LLM_RETRY", "2")
    monkeypatch.setattr("agent.llm_client.asyncio.sleep", AsyncMock())
    ablation_path = tmp_path / "ablation_results.json"
    monkeypatch.setattr(run_ablation, "_RESULTS_PATH", str(ablation_path))

    def done(tokens):
        return _sse("response.completed", {"usage": {"output_tokens": tokens}, "output": [{
            "type": "function_call", "name": "done", "arguments": json.dumps({
                "plan": "确认结果", "reason": "收到回执", "value": "张三，上海，zh",
            }),
        }]})

    def judge(text, tokens):
        return _sse("response.completed", {"usage": {"output_tokens": tokens}, "output": [{
            "type": "message", "content": [{"type": "output_text", "text": text}],
        }]})

    first = [
        ("agent", done(11)),
        ("judge", httpx.Response(429, json={"error": {}})),
        ("judge", judge('{"success":true,"reason":"ok","confidence":1}', 7)),
    ]
    if interrupted:
        second = [("agent", _sse("response.failed", {
            "error": {"code": "subscription_sharing_usage_limit_exceeded"},
            "usage": {"output_tokens": 13},
        }))]
    else:
        second = [("agent", done(13)), ("judge", judge("invalid one", 3)), ("judge", judge("invalid two", 5))]
    script = iter(first + second)
    calls = []

    def model(request):
        phase = "agent" if "tools" in json.loads(request.content) else "judge"
        expected_phase, response = next(script)
        assert phase == expected_phase
        calls.append(phase)
        return response

    _mock_responses(monkeypatch, model)
    archive = tmp_path / "eval-20261218"
    command = (
        run_eval.main_async("local", "L05", artifact_dir=str(archive), run_count=2)
        if runner == "eval" else run_ablation.main_async("local", "L05", str(archive), 1, [])
    )
    if interrupted:
        with pytest.raises(SystemExit) as stopped:
            await command
        assert stopped.value.code == 1
        assert not archive.exists()
        assert not (tmp_path / "eval_summary.md").exists() and not ablation_path.exists()
    else:
        await command

    assert calls == [phase for phase, _ in first + second]
    evidence = {}
    for path in (tmp_path / "traces").rglob("report.json"):
        report = json.loads(path.read_text(encoding="utf-8"))
        events = [json.loads(line) for line in path.with_name("requests.jsonl").read_text(encoding="utf-8").splitlines()]
        trace_path = path.with_name("trace.jsonl")
        steps = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()] if trace_path.exists() else []
        start, end = report["request_tail_start"], report["request_tail_end"]
        assert 0 <= start <= end <= len(events)
        assert report["recorded_steps"] == len(steps) == int(report["success"])
        assert all(row["phase"] == "agent" for row in events[:end])
        assert all(row["phase"] == "judge" for row in events[end:])
        agent_usage = summarize_requests(events[:end])
        assert agent_usage == report["request_usage"]
        known_output = agent_usage["tokens"]["output_tokens"]["known_total"]

        step_output = 0
        step_usage = {}
        if steps:
            step, = steps
            assert 0 < step["request_event_end"] == start
            observed = summarize_requests(events[:step["request_event_end"]])
            step_usage = step["llm_usage"]
            assert step_usage == {"merged_decider": {
                "calls": observed["messages"],
                "input_tokens": 0,
                "output_tokens": observed["tokens"]["output_tokens"]["known_total"],
                "cache_read_input_tokens": 0,
            }}
            step_output = step_usage["merged_decider"]["output_tokens"]
        else:
            assert start == 0

        tail_output = summarize_requests(events[start:end])["tokens"]["output_tokens"]["known_total"]
        assert known_output == step_output + tail_output
        assert tail_output == (13 if interrupted and not report["success"] else 0)
        # 套餐中止的原生用量来自失败事件，无可计入旧口径的模型消息。
        assert report["llm_usage"] == step_usage and report["llm_usage_tail"] == {}
        evidence[str(path.parent)] = (agent_usage, summarize_requests(events[end:]))
        if interrupted and not report["success"]:
            assert report["fail_reason"].startswith("llm_unavailable:")
            assert start == 0 < end and len(events) == end

    assert len(evidence) == 2
    if interrupted:
        usage_by_agent_output = {
            agent["tokens"]["output_tokens"]["known_total"]: judge_cost for agent, judge_cost in evidence.values()
        }
        assert set(usage_by_agent_output) == {11, 13}
        assert usage_by_agent_output[11]["attempts"] == 2
        assert usage_by_agent_output[11]["tokens"]["output_tokens"] == {"known_total": 7, "unknown_attempts": 1}
        assert usage_by_agent_output[13]["attempts"] == 0
        return
    if runner == "eval":
        payload = json.loads((archive / "results.json").read_text(encoding="utf-8"))
        records = payload["cases"]
        summary = (archive / "summary.md").read_text(encoding="utf-8")
        assert "| task_success_rate | 1/1（Judge 无法判定 1 条未计分） |" in summary
    else:
        payload = json.loads((archive / "ablation_results.json").read_text(encoding="utf-8"))
        records = []
        for group in payload["groups"].values():
            record, = group["cases"][0]["runs"]
            expected_scored = int(record["judge_status"] == "passed")
            assert group["total"] == group["success_count"] == expected_scored
            records.append(record)
    assert sorted((row["judge_status"], row["score_exclusion"]) for row in records) == [
        ("passed", None), ("unparseable", "judge_unparseable"),
    ]
    for record in records:
        assert (record["agent_request_usage"], record["judge_request_usage"]) == evidence[record["trace_dir"]]
        assert record["judge_request_usage"]["attempts"] == 2
    totals = payload["all_attempt_cost"]
    assert totals["agent"]["tokens"]["output_tokens"] == {"known_total": 24, "unknown_attempts": 0}
    assert totals["judge"]["tokens"]["output_tokens"] == {"known_total": 15, "unknown_attempts": 1}


@pytest.mark.parametrize("initial_timeout", [False, True])
async def test_l01_through_normal_eval_entry_with_chatgpt_stream(monkeypatch, tmp_path, initial_timeout):
    _configure_eval(monkeypatch, tmp_path)
    monkeypatch.setenv("WEBAGENT_LLM_RETRY", "2")
    sleep = AsyncMock()
    monkeypatch.setattr("agent.llm_client.asyncio.sleep", sleep)
    requests = []

    def model(request):
        body = json.loads(request.content)
        requests.append(body)
        assert str(request.url) == "https://api.openai.com/v1/responses"
        assert request.headers["authorization"] == "Bearer oauth-token-for-tests"
        assert body["model"] == "test-model"
        assert body["store"] is False and body["stream"] is True
        assert "max_tokens" not in body and "max_output_tokens" not in body
        if initial_timeout and len(requests) == 1:
            return httpx.Response(408, json={"error": {"code": "request_timeout"}})
        if "tools" not in body:
            item = {"type": "message", "content": [{"type": "output_text", "text": "返回可见版本号"}]}
        else:
            assert body["tools"][0]["type"] == "namespace"
            assert body["tool_choice"] == "required"
            assert body["parallel_tool_calls"] is False
            item = {
                "type": "function_call", "name": "web_agent.done", "call_id": "call_1",
                "arguments": json.dumps({"value": "v2.3.1", "reason": "已找到版本号"}),
            }
        return _sse("response.completed", {"output": [item]})

    _mock_responses(monkeypatch, model)
    archive = tmp_path / "eval-20261209"
    await run_eval.main_async("local", "L01", artifact_dir=str(archive))

    assert len(requests) == (3 if initial_timeout else 2)
    if initial_timeout:
        assert requests[0] == requests[1]
        sleep.assert_awaited_once_with(1)
    report = json.loads((archive / "results.json").read_text())["cases"][0]
    assert report["succeeded"]
    assert report["agent_result"]["output"] == "v2.3.1"
    assert report["completion_status"] is None
    assert report["agent_result"]["completion_status"] is None
    assert json.loads((archive / "provenance.json").read_text())["llm_provider"] == "chatgpt"


async def test_truncated_output_retries_and_counts_as_scored_failure(monkeypatch, tmp_path):
    _configure_eval(monkeypatch, tmp_path)
    monkeypatch.setenv("WEBAGENT_LLM_RETRY", "2")
    sleep = AsyncMock()
    monkeypatch.setattr("agent.llm_client.asyncio.sleep", sleep)

    def model(request):
        # Partial text must never reach the planner, even when it would parse successfully.
        assert "tools" not in json.loads(request.content)
        return _sse("response.incomplete", {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "返回版本号"}]}],
            "usage": {"input_tokens": 10, "output_tokens": 18},
        })

    _mock_responses(monkeypatch, model)
    archive = tmp_path / "eval-20261209"
    await run_eval.main_async("local", "L01", artifact_dir=str(archive))

    sleep.assert_awaited_once_with(1)
    report = json.loads((archive / "results.json").read_text())["cases"][0]
    assert not report["succeeded"]
    result = report["agent_result"]
    assert result["fail_reason"].startswith("llm_invalid_output:")
    assert result["llm_usage"] == {
        "planner": {"calls": 2, "input_tokens": 20, "output_tokens": 36, "cache_read_input_tokens": 0},
    }
    assert "| task_success_rate | 0/1 |" in (archive / "summary.md").read_text()


@pytest.mark.parametrize("judge_write_fails,unexpected_tool", [(False, False), (True, False), (False, True)])
async def test_run_one_case_journals_judge_retry_separately(monkeypatch, tmp_path, judge_write_fails, unexpected_tool):
    from eval.eval_core import run_one_case
    from agent.request_usage import summarize_requests
    from agent.tracer import TraceLogger

    _mock_browser(monkeypatch)
    monkeypatch.setattr("agent.llm_client.asyncio.sleep", AsyncMock())
    if judge_write_fails:
        append = TraceLogger.record_request_event

        def fail_judge_write(tracer, event):
            if event["phase"] == "judge":
                raise OSError("judge request journal unavailable")
            append(tracer, event)

        monkeypatch.setattr(TraceLogger, "record_request_event", fail_judge_write)

    def text_response(value, output_tokens):
        return _sse("response.completed", {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": value}]}],
            "usage": {"output_tokens": output_tokens},
        })

    first_judge_reply = httpx.Response(429, headers={"x-request-id": "judge-429"}, json={"error": {}})
    if unexpected_tool:
        first_judge_reply = _sse("response.completed", {
            "output": [{"type": "function_call", "name": "done", "arguments": "{}"}],
            "usage": {"output_tokens": 2},
        })
    responses = iter([
        text_response("读取版本号", 10),
        _sse("response.completed", {
            "output": [{"type": "function_call", "name": "done",
                        "arguments": json.dumps({"value": "v2.3.1", "reason": "已找到版本号"})}],
            "usage": {"output_tokens": 20},
        }),
        first_judge_reply,
        text_response(json.dumps({"success": True, "reason": "值一致", "confidence": 1}), 7),
    ])
    _mock_responses(monkeypatch, lambda request: next(responses))
    config = AgentConfig(trace_dir=str(tmp_path), llm_provider="chatgpt", model="test", llm_retry=2,
                         planning_mode="split")
    outcome = await run_one_case({"id": "L05", "task": "读取版本号", "url": "https://example.test",
                                  "verify_mode": "llm_judge", "expected_output": "v2.3.1"}, config)

    assert outcome.succeeded
    directory = Path(outcome.agent_result["trace_dir"])
    report = json.loads((directory / "report.json").read_text())
    events = [json.loads(line) for line in (directory / "requests.jsonl").read_text().splitlines()]
    agent_events, judge_events = events[:report["request_tail_end"]], events[report["request_tail_end"]:]
    assert {event["run_id"] for event in events} == {report["run_id"]}
    assert {event["phase"] for event in agent_events} == {"agent"}
    assert report["request_usage"] == summarize_requests(agent_events)
    assert report["request_usage"]["tokens"]["output_tokens"] == {"known_total": 30, "unknown_attempts": 0}
    judge = outcome.judge_request_usage
    if judge_write_fails:
        assert not judge_events and outcome.judge_event_count > 0
    else:
        assert {event["phase"] for event in judge_events} == {"judge"}
        assert len({event["logical_call_id"] for event in judge_events}) == 1
        assert [(event["attempt"], event["http_status"]) for event in judge_events
                if event["event"] == "http_response"] == [(1, first_judge_reply.status_code), (2, 200)]
        assert outcome.judge_event_count == len(judge_events)
        assert judge == summarize_requests(judge_events * 2)
    assert (judge["attempts"], judge["http_responses"], judge["messages"]) == (2, 2, 1)
    assert judge["tokens"]["output_tokens"] == {
        "known_total": 9 if unexpected_tool else 7, "unknown_attempts": int(not unexpected_tool),
    }
    assert outcome.verify_llm_usage["judge"]["calls"] == 1
    assert "judge" not in report["llm_usage"]


@pytest.mark.parametrize("runner", ["eval", "ablation"])
@pytest.mark.parametrize("during_extract", [False, True])
async def test_agent_quota_ends_batch_without_retry_or_artifact(monkeypatch, tmp_path, during_extract, runner):
    from eval import run_ablation
    from eval.eval_core import CaseOutcome, InfraFailureStreak

    _configure_eval(monkeypatch, tmp_path)
    requests = []

    def model(request):
        requests.append(request)
        if during_extract and len(requests) <= 2:
            if len(requests) == 1:
                item = {"type": "message", "content": [{"type": "output_text", "text": "抽取版本号"}]}
            else:
                item = {
                    "type": "function_call", "name": "extract", "call_id": "call_1",
                    "arguments": json.dumps({"instruction": "提取版本号", "reason": "需要版本号"}),
                }
            return _sse("response.completed", {"output": [item]})
        error = {"error": {"code": "subscription_sharing_usage_limit_exceeded"}}
        if during_extract:
            return _sse("response.failed", error)
        return httpx.Response(429, json=error)

    _mock_responses(monkeypatch, model)
    archive = tmp_path / "eval-20261209"
    state_dir = tmp_path / "infra"
    if runner == "eval":
        streak = InfraFailureStreak(state_path=state_dir / "eval-local.json")
        command = run_eval.main_async("local", "L01,L02", artifact_dir=str(archive), infra_state_dir=state_dir)
    else:
        monkeypatch.setattr(run_ablation, "_RESULTS_PATH", str(tmp_path / "local_ablation.json"))
        streak = InfraFailureStreak(
            prefixes=run_ablation._ABLATION_ABORT_PREFIXES, state_path=state_dir / "ablation-vision.json",
        )
        command = run_ablation.main_async("local", "L01,L02", str(archive), 1, [], infra_state_dir=state_dir)
    failure = {"success": False, "fail_reason": "open_failed: fixture"}
    for _ in range(2):
        streak.record(CaseOutcome(case={"id": "L01"}, agent_result=failure))
    assert streak.count == 2
    with pytest.raises(SystemExit) as exc:
        await command
    assert exc.value.code == 1
    assert len(requests) == (3 if during_extract else 1)
    assert not (tmp_path / "eval_summary.md").exists()
    assert not (tmp_path / "local_ablation.json").exists()
    assert not archive.exists()
    streak.check()
    assert streak.count == 0
    streak.record(CaseOutcome(case={"id": "L01"}, agent_result=failure))
    assert streak.count == 1


async def test_image_input_and_usage_keep_cached_tokens_separate(monkeypatch):
    def model(request):
        body = json.loads(request.content)
        assert body["input"][0]["content"][0] == {
            "type": "input_image", "detail": "auto", "image_url": "data:image/jpeg;base64,YQ==",
        }
        return _sse("response.completed", {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "plan"}]}],
            "usage": {"input_tokens": 15, "input_tokens_details": {"cached_tokens": 5}, "output_tokens": 3},
        })

    _mock_responses(monkeypatch, model)
    llm = LLMClient(AgentConfig(llm_provider="chatgpt"))
    with collect_llm_usage() as usage:
        text = await llm.call_with_retry(
            caller_name="WebPlanner", parse_response=lambda message: message.content[0].text,
            model="test-model", messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "YQ=="}},
                {"type": "text", "text": "Describe the image."},
            ]}],
        )
    assert text == "plan"
    assert usage.totals() == {
        "calls": 1, "input_tokens": 10, "output_tokens": 3, "cache_read_input_tokens": 5,
    }


def test_login_validates_identity_and_refreshes_saved_session(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("WEBAGENT_CHATGPT_PROFILE", "test")
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key = jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    key.update({"kid": "signing-key", "alg": "RS256", "use": "sig"})

    def public_keys(url, *, timeout):
        assert url == "https://auth.openai.com/.well-known/jwks.json"
        return httpx.Response(200, request=httpx.Request("GET", url), json={"keys": [key]})

    monkeypatch.setattr(chatgpt_auth.httpx, "get", public_keys)
    authorization = {}

    def authorize(parameters):
        authorization.update(parameters)
        return {"client_id": ["oaiapp_test"], "code": ["code"]}, "http://127.0.0.1:1234/auth/callback"

    def exchange(form):
        assert form["client_id"] == "oaiapp_test"
        if form["grant_type"] == "authorization_code":
            assert form["redirect_uri"].endswith(":1234/auth/callback")
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            assert base64.urlsafe_b64encode(digest).decode().rstrip("=") == authorization["code_challenge"]
            id_token = jwt.encode({
                "iss": "https://auth.openai.com", "aud": "oaiapp_test", "sub": "test-subject",
                "iat": int(time.time()), "exp": int(time.time() + 90), "nonce": authorization["nonce"],
            }, private_key, algorithm="RS256", headers={"kid": "signing-key"})
            return {
                "id_token": id_token, "access_token": "first", "refresh_token": "refresh-first",
                "expires_in": 15, "token_type": "Bearer", "scope": chatgpt_auth._SCOPES,
            }
        assert form["refresh_token"] == "refresh-first"
        lock_path = tmp_path / "web-agent" / "chatgpt" / "sessions.lock"
        with pytest.raises(chatgpt_auth.LockTimeout):
            with chatgpt_auth.FileLock(lock_path, timeout=0, mode=0o600):
                pytest.fail("The credential lock must stay held during token refresh")
        return {
            "access_token": "renewed", "refresh_token": "refresh-renewed",
            "expires_in": 3600, "token_type": "Bearer",
        }

    monkeypatch.setattr(chatgpt_auth, "_authorize", authorize)
    monkeypatch.setattr(chatgpt_auth, "_oauth_token", exchange)
    chatgpt_auth.login()
    assert authorization["client_id"] == "dynamic_agent_client"
    assert chatgpt_auth.access_token() == "renewed"
    assert chatgpt_auth.access_token() == "renewed"
    store = Path(tmp_path, "web-agent", "chatgpt", "sessions.json")
    if os.name == "posix":
        assert store.stat().st_mode & 0o777 == 0o600
    assert json.loads(store.read_text())["profiles"]["test"]["refresh_token"] == "refresh-renewed"


def test_oauth_refresh_http_408_surfaces_as_transport_error(monkeypatch):
    def timeout(url, *, data, timeout):
        return httpx.Response(408, request=httpx.Request("POST", url))

    monkeypatch.setattr(chatgpt_auth.httpx, "post", timeout)
    with pytest.raises(httpx.HTTPStatusError) as exc:
        chatgpt_auth._oauth_token({"grant_type": "refresh_token"})
    assert exc.value.response.status_code == 408


def test_signing_key_connection_failure_reports_the_step(monkeypatch):
    header = base64.urlsafe_b64encode(b'{"alg":"RS256","kid":"signing-key"}').decode().rstrip("=")
    untrusted_token = f"{header}.e30.c2ln"

    def unreachable(url, *, timeout):
        raise httpx.ConnectError("private transport details", request=httpx.Request("GET", url))

    monkeypatch.setattr(chatgpt_auth.httpx, "get", unreachable)
    with pytest.raises(LLMProviderStopped, match="无法连接 ChatGPT 公钥端点") as exc:
        chatgpt_auth._verify_identity(untrusted_token, "oaiapp_test", "nonce")
    assert "private transport details" not in exc.value.message


def test_identity_grant_without_plan_scope_is_not_usable(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("WEBAGENT_CHATGPT_PROFILE", "test")
    captured = []

    def authorize(parameters):
        captured.append(parameters)
        return {"client_id": ["oaiapp_test"], "code": ["code"]}, "http://127.0.0.1:1234/auth/callback"

    monkeypatch.setattr(chatgpt_auth, "_authorize", authorize)
    monkeypatch.setattr(chatgpt_auth, "_oauth_token", lambda form: {
        "id_token": "id-token", "access_token": "identity-only", "scope": "openid email",
    })
    monkeypatch.setattr(chatgpt_auth, "_verify_identity", lambda *args: {"sub": "test-subject"})

    with pytest.raises(LLMProviderStopped, match="未授权使用套餐额度"):
        chatgpt_auth.login()
    with pytest.raises(LLMProviderStopped, match="请先运行"):
        chatgpt_auth.access_token()
    with pytest.raises(LLMProviderStopped, match="未授权使用套餐额度"):
        chatgpt_auth.login()
    assert captured[1]["client_id"] == "oaiapp_test"
    assert captured[1]["prompt"] == "consent"


async def test_stream_cutoff_then_truncation_then_success_accounting(monkeypatch):
    from agent.request_usage import summarize_requests

    responses = iter([
        httpx.Response(200, text='data: {"type":"response.created","response":{"id":"resp-cut"}}\n\n',
                       headers={"x-request-id": "req-cut"}),
        _sse("response.incomplete", {"incomplete_details": {"reason": "max_output_tokens"},
             "id": "resp-short", "model": "model-short", "usage": {"input_tokens": 15,
             "input_tokens_details": {"cached_tokens": 5}, "output_tokens": 8,
             "output_tokens_details": {"reasoning_tokens": 6}}}),
        _sse("response.completed", {"usage": {"input_tokens": 0, "output_tokens": 0,
                                               "input_tokens_details": {"cached_tokens": 0}}}),
    ])
    _mock_responses(monkeypatch, lambda request: next(responses))
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    with collect_llm_usage() as acc:
        await LLMClient(AgentConfig(llm_provider="chatgpt", llm_retry=3)).call_with_retry(
            caller_name="ActionSelector", parse_response=lambda msg: msg, model="test-model",
            messages=[{"role": "user", "content": [{"type": "image", "source": {
                "type": "base64", "data": "sensitive-image", "media_type": "image/png"}}]}])
    events = acc.requests.events
    assert "sensitive-image" not in json.dumps(events)
    http = [e for e in events if e["event"] == "http_response"]
    assert http[0]["request_id"] == "req-cut"
    assert all(e["http_status"] == 200 and e["image_attached"] for e in http)
    assert [e["terminal_stage"] for e in events if e["event"] == "finish"] == [
        "response", "parse", "success"]
    identities = [e for e in events if e["event"] == "identity"]
    assert identities[0]["response_id"] == "resp-cut"
    assert identities[1]["response_id"] == "resp-short" and identities[1]["returned_model"] == "model-short"
    summary = summarize_requests(events)
    assert (summary["attempts"], summary["http_responses"], summary["messages"]) == (3, 3, 2)
    assert summary["tokens"]["output_tokens"] == {"known_total": 8, "unknown_attempts": 1}
    assert summary["tokens"]["reasoning_tokens"] == {"known_total": 6, "unknown_attempts": 2}
    assert summary["tokens"]["image_tokens"]["unknown_attempts"] == 3
    assert acc.snapshot()["selector"]["calls"] == 2


async def test_raw_missing_usage_and_explicit_zero_survive_normalization(monkeypatch):
    from agent.request_usage import summarize_requests

    responses = iter([{}, {"usage": {"input_tokens": 0, "output_tokens": 0}}])
    _mock_responses(monkeypatch, lambda request: _sse("response.completed", next(responses)))
    with collect_llm_usage() as acc:
        for _ in range(2):
            await LLMClient(AgentConfig(llm_provider="chatgpt")).call_with_retry(
                caller_name="WebPlanner", parse_response=lambda msg: msg, model="test-model", messages=[])
    native = [e for e in acc.requests.events if e["event"] == "native_response"]
    assert [e["usage_present"] for e in native] == [False, True]
    assert summarize_requests(acc.requests.events)["tokens"]["output_tokens"] == {
        "known_total": 0, "unknown_attempts": 1}
    assert acc.snapshot()["planner"]["calls"] == 2


async def test_stream_evidence_is_persisted_before_quota_stop(monkeypatch, tmp_path):
    from agent.tracer import TraceLogger

    tracer = TraceLogger(str(tmp_path))
    journal = Path(tracer.run_dir) / "requests.jsonl"

    class QuotaStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield (b'data: {"type":"response.created","response":'
                   b'{"id":"resp-before-stop","model":"model-before-stop"}}\n\n')
            persisted = journal.read_text()
            rows = [json.loads(line) for line in persisted.splitlines()]
            assert rows[1]["http_status"] == 200
            assert rows[1]["request_id"].startswith("hmac-sha256:")
            assert rows[2]["response_id"].startswith("hmac-sha256:")
            assert rows[2]["returned_model"].startswith("hmac-sha256:")
            assert "before-stop" not in persisted
            tracer.register_sensitive_value("before-stop")
            yield b'data: {"type":"error","code":"subscription_sharing_usage_limit_exceeded"}\n\n'

    def sink(event):
        if event["event"] == "finish":
            raise OSError("journal full")
        tracer.record_request_event(event)

    _mock_responses(monkeypatch, lambda request: httpx.Response(
        200, headers={"x-request-id": "req-before-stop"}, stream=QuotaStream(),
    ))
    with collect_llm_usage(tracer.run_id, sink=sink) as acc, pytest.raises(LLMProviderStopped, match="额度"):
        await LLMClient(AgentConfig(llm_provider="chatgpt")).call_with_retry(
            caller_name="WebPlanner", parse_response=lambda msg: msg, model="test-model", messages=[])
    assert not acc.requests.complete
    assert any(event.get("response_id") == "resp-before-stop" for event in acc.requests.events)
    assert "before-stop" not in journal.read_text()


async def test_reused_controller_has_independent_journals(monkeypatch, tmp_path):
    from agent import AgentController

    _mock_browser(monkeypatch)
    responses = iter([10, 20])
    def serve(request):
        if "tools" in json.loads(request.content):
            item = {"type": "function_call", "name": "done",
                    "arguments": json.dumps({"value": "v2.3.1", "reason": "found"})}
            return _sse("response.completed", {"output": [item], "usage": {"output_tokens": next(responses)}})
        return _sse("response.completed", {"output": [
            {"type": "message", "content": [{"type": "output_text", "text": "返回版本号"}]}]})

    _mock_responses(monkeypatch, serve)
    controller = AgentController(AgentConfig(trace_dir=str(tmp_path), llm_provider="chatgpt", model="test"))
    results = [await controller.run("读取版本号", "https://example.test") for _ in range(2)]
    assert results[0]["trace_dir"] != results[1]["trace_dir"]
    for result, output in zip(results, [10, 20]):
        directory = Path(result["trace_dir"])
        report = json.loads((directory / "report.json").read_text())
        events = (directory / "requests.jsonl").read_text().splitlines()
        assert len(events) == report["request_tail_end"]
        assert report["request_usage"]["tokens"]["output_tokens"]["known_total"] == output


async def test_timeout_keeps_prepared_image_without_claiming_delivery(monkeypatch):
    from agent.exceptions import LLMError

    def timeout(request):
        raise httpx.ReadTimeout("mock timeout", request=request)

    _mock_responses(monkeypatch, timeout)
    with collect_llm_usage() as acc, pytest.raises(LLMError):
        await LLMClient(AgentConfig(llm_provider="chatgpt", llm_retry=1)).call_with_retry(
            caller_name="WebPlanner", parse_response=lambda msg: msg, model="test",
            messages=[{"role": "user", "content": [{"type": "image", "source": {
                "type": "base64", "media_type": "image/png", "data": "YQ=="}}]}])
    start, finish = acc.requests.events
    assert finish["terminal_stage"] == "request"
    assert finish["image_prepared"] is True
    assert "http_sent" not in finish and "image_attached" not in finish


async def test_chatgpt_observes_http_response_before_invalid_redirect_fails(monkeypatch):
    from agent.exceptions import LLMError

    _mock_responses(monkeypatch, lambda request: httpx.Response(302, headers={
        "location": "http://[invalid]", "x-request-id": "req-redirect",
    }))
    with collect_llm_usage() as acc, pytest.raises(LLMError, match="RemoteProtocolError"):
        await LLMClient(AgentConfig(llm_provider="chatgpt", llm_retry=1)).call_with_retry(
            caller_name="WebPlanner", parse_response=lambda msg: msg, model="test", messages=[],
        )

    _, response, finish = acc.requests.events
    assert (response["http_status"], response["request_id"]) == (302, "req-redirect")
    assert response["http_sent"] is True and finish["terminal_stage"] == "response"
    assert not acc.snapshot()


async def test_chatgpt_proxy_tunnel_rejection_is_unsent(monkeypatch):
    from agent.exceptions import LLMError
    from agent.request_usage import summarize_requests

    def fail_to_connect(request):
        raise httpx.ProxyError("mock proxy authentication failure", request=request)

    _mock_responses(monkeypatch, fail_to_connect)
    with collect_llm_usage() as acc, pytest.raises(LLMError, match="ProxyError"):
        await LLMClient(AgentConfig(llm_provider="chatgpt", llm_retry=1)).call_with_retry(
            caller_name="WebPlanner", parse_response=lambda msg: msg, model="test", messages=[],
        )

    finish = acc.requests.events[-1]
    assert finish["terminal_stage"] == "connect" and finish["http_sent"] is False
    summary = summarize_requests(acc.requests.events)
    assert (summary["attempts"], summary["http_responses"], summary["unsent_attempts"]) == (1, 0, 1)
    assert summary["tokens"]["output_tokens"]["unknown_attempts"] == 0


@pytest.mark.parametrize("delay_source", ["journal", "image_check", "transport"])
async def test_chatgpt_deadline_excludes_metering_time(monkeypatch, delay_source):
    from agent import request_usage
    from agent.exceptions import LLMError

    monotonic = time.monotonic
    elapsed = 0
    monkeypatch.setattr(time, "monotonic", lambda: monotonic() + elapsed)
    if delay_source == "image_check":
        inspect_content = request_usage._content_has_image

        def slow_image_check(content):
            nonlocal elapsed
            elapsed += 60
            return inspect_content(content)

        monkeypatch.setattr(request_usage, "_content_has_image", slow_image_check)

    class Reply(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal elapsed
            if delay_source == "transport":
                elapsed += 60
            await asyncio.sleep(0.001)
            yield b'data: {"type":"response.completed","response":{"usage":{"output_tokens":5}}}\n\n'

    def sink(event):
        nonlocal elapsed
        if delay_source == "journal" and event["event"] == "http_response":
            elapsed += 60
            raise OSError("delayed journal write failure")

    _mock_responses(monkeypatch, lambda request: httpx.Response(200, stream=Reply()))
    client = LLMClient(AgentConfig(llm_provider="chatgpt", llm_timeout=5, llm_retry=1))
    with collect_llm_usage(sink=None if delay_source == "image_check" else sink) as acc:
        call = client.call_with_retry(
            caller_name="WebPlanner", parse_response=lambda msg: msg.usage.output_tokens,
            model="test", messages=[{"role": "user", "content": [{"type": "image", "source": {
                "type": "base64", "media_type": "image/png", "data": "YQ=="}}]}],
        )
        if delay_source == "transport":
            with pytest.raises(LLMError, match="TimeoutError"):
                await call
            assert acc.requests.complete
            assert acc.requests.events[-1]["terminal_stage"] == "response"
        else:
            assert await call == 5
            assert not acc.requests.complete
            assert acc.requests.events[-1]["terminal_stage"] == "success"
            assert any(event.get("image_attached") is True for event in acc.requests.events)


async def test_partial_snapshots_survive_interruption_without_double_counting(monkeypatch):
    from agent.exceptions import LLMError
    from agent.request_usage import summarize_requests, validate_request_event

    snapshots = [
        {"type": "response.created", "response": {"usage": {"input_tokens": 21, "output_tokens": 1}}},
        {"type": "response.in_progress", "response": {
            "id": "resp-partial", "model": "returned", "usage": {"output_tokens": 5, "input_tokens_details": {"cached_tokens": 4}}}},
    ]
    stream = "".join(f"data: {json.dumps(event)}\n\n" for event in snapshots)
    _mock_responses(monkeypatch, lambda request: httpx.Response(200, text=stream))
    with collect_llm_usage() as acc, pytest.raises(LLMError):
        await LLMClient(AgentConfig(llm_provider="chatgpt", llm_retry=1)).call_with_retry(
            caller_name="WebPlanner", parse_response=lambda msg: msg, model="test", messages=[])
    events = acc.requests.events
    for event in events:
        validate_request_event(event)
    assert any(e.get("response_id") == "resp-partial" and e["returned_model"] == "returned" for e in events)
    summary = summarize_requests(events * 2)
    assert summary["messages"] == 0
    assert summary["tokens"]["total_input_tokens"]["known_total"] == 21
    assert summary["tokens"]["output_tokens"] == {"known_total": 5, "unknown_attempts": 1}
    assert summary["tokens"]["uncached_input_tokens"] == {"known_total": 0, "unknown_attempts": 1}
    assert summarize_requests(events + events[:3]) == summary


async def test_http_error_preserves_body_metadata_without_a_message(monkeypatch):
    from agent.exceptions import LLMError
    from agent.request_usage import summarize_requests

    body = {"request_id": "req-body", "usage": {"output_tokens": 7}, "error": {"message": "private"}}
    _mock_responses(monkeypatch, lambda request: httpx.Response(429, json=body))
    with collect_llm_usage() as acc, pytest.raises(LLMError):
        await LLMClient(AgentConfig(llm_provider="chatgpt", llm_retry=1)).call_with_retry(
            caller_name="WebPlanner", parse_response=lambda msg: msg, model="test", messages=[])
    events = acc.requests.events
    assert any(e.get("request_id") == "req-body" for e in events)
    assert "private" not in json.dumps(events)
    assert acc.snapshot() == {}
    assert summarize_requests(events)["tokens"]["output_tokens"]["known_total"] == 7


async def test_refresh_failure_stays_in_preparation(monkeypatch):
    from agent.exceptions import LLMError

    def refresh():
        raise httpx.ConnectTimeout("mock refresh timeout")

    monkeypatch.setattr(chatgpt_provider, "access_token", refresh)
    with collect_llm_usage() as acc, pytest.raises(LLMError):
        await LLMClient(AgentConfig(llm_provider="chatgpt", llm_retry=1)).call_with_retry(
            caller_name="WebPlanner", parse_response=lambda msg: msg, model="test", messages=[])
    assert acc.requests.events[-1]["terminal_stage"] == "prepare"
    assert acc.requests.events[-1]["http_sent"] is False


async def test_failed_stream_preserves_nested_request_id_once(monkeypatch):
    response = {"error": {"request_id": "req-nested"}, "usage": {"output_tokens": 4}}
    _mock_responses(monkeypatch, lambda request: _sse("response.failed", response))
    from agent.exceptions import LLMError

    with collect_llm_usage() as acc, pytest.raises(LLMError):
        await LLMClient(AgentConfig(llm_provider="chatgpt", llm_retry=1)).call_with_retry(
            caller_name="WebPlanner", parse_response=lambda msg: msg, model="test", messages=[])
    assert any(event.get("request_id") == "req-nested" for event in acc.requests.events)
    assert sum(event["event"] == "native_response" for event in acc.requests.events) == 1


async def test_final_input_total_cannot_reuse_earlier_cache_breakdown(monkeypatch):
    from agent.request_usage import summarize_requests

    progress = {"type": "response.in_progress", "response": {"usage": {
        "input_tokens": 100, "input_tokens_details": {"cached_tokens": 20}}}}
    complete = {"type": "response.completed", "response": {"usage": {"input_tokens": 120}}}
    stream = "".join(f"data: {json.dumps(event)}\n\n" for event in (progress, complete))
    _mock_responses(monkeypatch, lambda request: httpx.Response(200, text=stream))
    with collect_llm_usage() as acc:
        await LLMClient(AgentConfig(llm_provider="chatgpt")).call_with_retry(
            caller_name="WebPlanner", parse_response=lambda msg: msg, model="test", messages=[])
    tokens = summarize_requests(acc.requests.events)["tokens"]
    assert tokens["total_input_tokens"] == {"known_total": 120, "unknown_attempts": 0}
    assert tokens["uncached_input_tokens"] == {"known_total": 80, "unknown_attempts": 1}


async def test_decoded_rate_limit_without_usage_records_absence(monkeypatch):
    from agent.exceptions import LLMError

    _mock_responses(monkeypatch, lambda request: httpx.Response(429, json={"error": {"code": "limited"}}))
    with collect_llm_usage() as acc, pytest.raises(LLMError):
        await LLMClient(AgentConfig(llm_provider="chatgpt", llm_retry=1)).call_with_retry(
            caller_name="WebPlanner", parse_response=lambda msg: msg, model="test", messages=[])
    assert [e["usage_present"] for e in acc.requests.events if e["event"] == "native_response"] == [False]
    assert acc.snapshot() == {}


@pytest.mark.parametrize("runner", ["eval", "ablation"])
@pytest.mark.parametrize("judge_reply", [
    "pass", "negative", "timeout", "invalid", "sse_invalid", "sse_decoder_limit", "quota",
    "quota_after_malformed", "quota_after_bad_completion_metadata", "sse_malformed_before_completion", "exact",
    "quota_after_bad_failure", "sse_bad_terminal_then_timeout", "sse_null_then_timeout",
    "sse_completion", "sse_incomplete", "sse_output",
    "sse_incomplete_details", "sse_nested_output", "sse_bad_content_block",
    "sse_bad_event_type", "sse_unknown_event_type", "sse_unexpected_tool", "sse_custom_tool", "sse_top_level_usage",
    "sse_split_usage", "sse_overlapping_usage",
    "sse_array", "sse_null",
    "exact_with_null",
    pytest.param("sse_deep", marks=pytest.mark.skipif(
        sys.version_info >= (3, 15), reason="Python 3.15 accepts this JSON nesting depth",
    )),
    "agent_failure", "agent_crash",
])
async def test_step2_verdict_and_attempt_cost_through_runners(monkeypatch, tmp_path, runner, judge_reply):
    from eval import run_ablation

    _configure_eval(monkeypatch, tmp_path)
    monkeypatch.setenv("WEBAGENT_LLM_RETRY", "1")
    monkeypatch.setenv("WEBAGENT_PLANNING_MODE", "split")
    monkeypatch.setattr(run_ablation, "_RESULTS_PATH", str(tmp_path / "local_ablation.json"))
    if judge_reply == "agent_failure":
        from agent.agent_controller import AgentController

        finalize = AgentController._finalize

        def finish_with_failure(controller, **kwargs):
            return finalize(controller, **{**kwargs, "success": False, "fail_reason": "max_steps_reached"})

        monkeypatch.setattr(AgentController, "_finalize", finish_with_failure)
    if judge_reply == "agent_crash":
        from agent.tracer import TraceLogger

        def fail_step_write(*args, **kwargs):
            raise OSError("mock step trace write failure")

        monkeypatch.setattr(TraceLogger, "record", fail_step_write)
    no_judge = judge_reply in {"exact", "exact_with_null", "agent_crash"}
    usage_in_both_locations = judge_reply in {"sse_split_usage", "sse_overlapping_usage"}
    succeeds = judge_reply in {"pass", "exact", "exact_with_null", "sse_unknown_event_type"} or usage_in_both_locations
    case_id = "L01" if no_judge else "L05"
    calls = []
    per_run = 2 if no_judge else 3
    quota_stop = judge_reply in {
        "quota", "quota_after_malformed", "quota_after_bad_completion_metadata", "quota_after_bad_failure",
    }
    verdict_item = {
        "type": "message",
        "content": [{"type": "output_text", "text": '{"success":true,"reason":"ok","confidence":1}'}],
    }
    malformed_sse = {
        "sse_invalid": "{",
        "sse_deep": "[" * 2000 + "0" + "]" * 2000,
        "sse_decoder_limit": '{"count":' + "9" * 5000 + "}",
        "sse_completion": '{"type":"response.completed","response":[]}',
        "sse_incomplete": '{"type":"response.incomplete"}',
        "sse_output": '{"type":"response.completed","response":{"output":{}}}',
        "sse_incomplete_details": '{"type":"response.incomplete","response":{"incomplete_details":[]}}',
        "sse_nested_output": '{"type":"response.completed","response":{"output":[{"type":"message","content":{}}]}}',
        "sse_bad_content_block": json.dumps({
            "type": "response.completed",
            "response": {"output": [{"type": "message", "content": [
                {"type": 17},
                {"type": "output_text", "text": '{"success":true,"reason":"ok","confidence":1}'},
            ]}]},
        }),
        "sse_bad_event_type": '{"type":null,"response":{"usage":{"output_tokens":7}}}',
        "sse_unexpected_tool": json.dumps({
            "type": "response.completed",
            "response": {
                "output": [
                    {"type": "function_call", "name": "done", "arguments": "[" * 2000 + "0" + "]" * 2000},
                    verdict_item,
                ],
                "usage": {"output_tokens": 7},
            },
        }),
        "sse_custom_tool": json.dumps({
            "type": "response.completed",
            "response": {
                "output": [{"type": "custom_tool_call", "name": "unexpected", "input": ""}, verdict_item],
                "usage": {"output_tokens": 7},
            },
        }),
        "sse_top_level_usage": '{"type":"response.completed","response":{"output":{}},"usage":{"output_tokens":7}}',
        "sse_array": "[]",
        "sse_null": "null",
    }

    class MalformedThenTimeout(httpx.AsyncByteStream):
        async def __aiter__(self):
            if judge_reply == "sse_null_then_timeout":
                yield b"data: null\n\n"
            else:
                yield _sse("response.completed", {"output": {}, "usage": {"output_tokens": 7}}).content
            raise httpx.ReadTimeout("mock timeout draining malformed completion")

    def model(request):
        position = len(calls) % per_run
        calls.append(position)
        if position == 0:
            item = {"type": "message", "content": [{"type": "output_text", "text": "读取版本号"}]}
        elif position == 1:
            item = {"type": "function_call", "name": "done", "arguments":
                    json.dumps({"value": "v2.3.1", "reason": "已找到版本号"})}
        elif judge_reply in {"timeout", "agent_failure"}:
            raise httpx.ReadTimeout("mock read timeout", request=request)
        elif judge_reply in {"sse_bad_terminal_then_timeout", "sse_null_then_timeout"}:
            return httpx.Response(200, stream=MalformedThenTimeout())
        elif judge_reply in malformed_sse:
            return httpx.Response(200, text=f"data: {malformed_sse[judge_reply]}\n\n")
        elif usage_in_both_locations:
            inner_usage = {"input_tokens": 11}
            outer_usage = {"output_tokens": 7}
            if judge_reply == "sse_overlapping_usage":
                inner_usage["output_tokens"] = 7
                outer_usage["input_tokens"] = 13
            event = {"type": "response.completed", "usage": outer_usage,
                     "response": {"output": [verdict_item], "usage": inner_usage}}
            return httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")
        elif quota_stop:
            response = _sse("response.failed", {
                "error": {"code": "subscription_sharing_usage_limit_exceeded"},
                "usage": {"output_tokens": 7},
            })
            if judge_reply == "quota_after_malformed":
                return httpx.Response(200, text="data: null\n\n" + response.text)
            if judge_reply == "quota_after_bad_failure":
                return httpx.Response(200, text='data: {"type":"response.failed","response":null}\n\n' + response.text)
            if judge_reply == "quota_after_bad_completion_metadata":
                invalid_completion = _sse("response.completed", {
                    "model": 17,
                    "output": [{"type": "message", "content": [
                        {"type": "output_text", "text": '{"success":true,"reason":"ok","confidence":1}'},
                    ]}],
                })
                return httpx.Response(200, text=invalid_completion.text + response.text)
            return response
        else:
            value = "invalid judge response" if judge_reply == "invalid" else json.dumps({
                "success": succeeds or judge_reply == "sse_malformed_before_completion",
                "reason": "判题结果", "confidence": 1,
            })
            item = {"type": "message", "content": [{"type": "output_text", "text": value}]}
        output = [{"type": "reasoning"}, item] if judge_reply == "pass" and position == 2 else [item]
        response = _sse("response.completed", {"output": output, "usage": {"output_tokens": 7}})
        if judge_reply == "exact_with_null":
            prefix = 'data: null\n\ndata: {"type":"response.completed","response":null}\n\n'
            return httpx.Response(200, text=prefix + response.text)
        if judge_reply == "sse_unknown_event_type" and position == 2:
            return httpx.Response(200, text='data: {"type":"future.event"}\n\n' + response.text)
        if judge_reply == "sse_malformed_before_completion" and position == 2:
            return httpx.Response(200, text="data: {\n\n" + response.text)
        return response

    _mock_responses(monkeypatch, model)
    archive = tmp_path / "eval-20261216"
    state_options = {}
    if quota_stop:
        from eval.eval_core import CaseOutcome, InfraFailureStreak

        state_dir = tmp_path / "infra"
        state_options["infra_state_dir"] = state_dir
        if runner == "eval":
            streak = InfraFailureStreak(state_path=state_dir / "eval-local.json")
        else:
            streak = InfraFailureStreak(
                prefixes=run_ablation._ABLATION_ABORT_PREFIXES, state_path=state_dir / "ablation-vision.json",
            )
        failure = {"success": False, "fail_reason": "open_failed: fixture"}
        for _ in range(2):
            streak.record(CaseOutcome(case={"id": case_id}, agent_result=failure))
        assert streak.count == 2
    if runner == "eval":
        command = run_eval.main_async("local", case_id, artifact_dir=str(archive), **state_options)
    else:
        command = run_ablation.main_async("local", case_id, str(archive), 1, [], **state_options)
    if quota_stop:
        with pytest.raises(SystemExit) as exc:
            await command
        assert exc.value.code == 1
        assert calls == [0, 1, 2]
        assert not archive.exists()
        assert not (tmp_path / "local_ablation.json").exists()
        directory, = list((tmp_path / "traces").rglob("report.json"))
        report = json.loads(directory.read_text())
        assert report["success"]
        journal = directory.with_name("requests.jsonl")
        events = [json.loads(line) for line in journal.read_text().splitlines()]
        assert any(event["phase"] == "judge" and event["event"] == "http_response" for event in events)
        metered, = [
            event for event in events
            if event["phase"] == "judge" and event["event"] == "native_response"
            and event["tokens"]["output_tokens"] is not None
        ]
        assert metered["terminal"] and metered["tokens"]["output_tokens"] == 7
        streak.check()
        assert streak.count == 0
        streak.record(CaseOutcome(case={"id": case_id}, agent_result=failure))
        assert streak.count == 1
        return

    await command
    status = {
        "pass": "passed", "negative": "failed", "timeout": "unavailable",
        "sse_unknown_event_type": "passed",
        "sse_split_usage": "passed", "sse_overlapping_usage": "passed",
        "invalid": "unparseable",
        "exact": "not_run", "exact_with_null": "not_run", "agent_failure": "unavailable", "agent_crash": "not_run",
    }.get(judge_reply, "unparseable")
    unscored = status == "unparseable" or judge_reply == "timeout"
    if runner == "eval":
        payload = json.loads((archive / "results.json").read_text())
        records = payload["cases"]
        assert len(records) == 1
        row_prefix = f"| task_success_rate | {int(succeeds)}/{int(not unscored)}"
        assert row_prefix in (archive / "summary.md").read_text()
    else:
        payload = json.loads((archive / "ablation_results.json").read_text())
        records = [group["cases"][0]["runs"][0] for group in payload["groups"].values()]
        assert len(records) == 2
        for group in payload["groups"].values():
            assert group["total"] == int(not unscored)
            assert group["success_count"] == int(succeeds)
    assert len(calls) == len(records) * per_run
    for record in records:
        assert record["judge_status"] == status
        assert record["score_exclusion"] == (f"judge_{status}" if unscored else None)
        assert record["agent_request_usage"]["attempts"] == 2
        assert record["judge_request_usage"]["attempts"] == (0 if no_judge else 1)
        if usage_in_both_locations:
            tokens = record["judge_request_usage"]["tokens"]
            assert tokens["total_input_tokens"] == {"known_total": 11, "unknown_attempts": 0}
            assert tokens["output_tokens"] == {"known_total": 7, "unknown_attempts": 0}
        if judge_reply == "agent_crash":
            agent_success = record["agent_result"] if runner == "eval" else record["agent_success"]
            assert agent_success is None
        if judge_reply == "agent_failure":
            fail_reason = record["agent_result"]["fail_reason"] if runner == "eval" else record["agent_fail_reason"]
            assert fail_reason == "max_steps_reached"
    cost = payload["all_attempt_cost"]
    assert cost["agent"]["tokens"]["output_tokens"]["known_total"] == 14 * len(records)
    known_judge_output = {
        "pass", "negative", "invalid", "sse_unknown_event_type",
        "sse_bad_event_type", "sse_malformed_before_completion", "sse_unexpected_tool", "sse_bad_terminal_then_timeout",
        "sse_custom_tool", "sse_top_level_usage",
        "sse_split_usage", "sse_overlapping_usage",
    }
    unknown_judge_output = (
        judge_reply in {"agent_failure", "sse_bad_event_type"}
        or (unscored and judge_reply not in known_judge_output)
    )
    assert cost["judge"]["tokens"]["output_tokens"] == {
        "known_total": 7 * len(records) if judge_reply in known_judge_output else 0,
        "unknown_attempts": len(records) if unknown_judge_output else 0,
    }


@pytest.mark.parametrize("runner", ["eval", "ablation"])
@pytest.mark.parametrize("state_location", ["same", "child", "symlink"])
async def test_step2_rejects_state_inside_artifact_before_dispatch(monkeypatch, tmp_path, runner, state_location):
    from eval import run_ablation

    artifact = tmp_path / "eval-20261217"
    artifact.mkdir()
    if state_location == "same":
        state_dir = artifact
    elif state_location == "child":
        state_dir = artifact / "state"
    else:
        state_dir = tmp_path / "state-alias"
        state_dir.symlink_to(artifact, target_is_directory=True)
    run = AsyncMock()
    module = run_eval if runner == "eval" else run_ablation
    monkeypatch.setattr(module, "run_one_case", run)
    if runner == "eval":
        command = run_eval.main_async("local", "L01", str(artifact), infra_state_dir=state_dir)
    else:
        command = run_ablation.main_async("local", "L01", str(artifact), 1, [], infra_state_dir=state_dir)
    with pytest.raises(SystemExit) as stopped:
        await command
    assert stopped.value.code == 1
    run.assert_not_awaited()
    assert not list(artifact.iterdir())


async def test_resume_l05_reuses_fixed_agent_response_after_judge_quota(monkeypatch, tmp_path):
    from eval.resume import ResumeOptions

    _configure_eval(monkeypatch, tmp_path)
    monkeypatch.setenv("WEBAGENT_PLANNING_MODE", "merged")
    monkeypatch.setenv("WEBAGENT_LLM_RETRY", "2")
    monkeypatch.setattr("agent.llm_client.asyncio.sleep", AsyncMock())

    answer = "张三，上海，zh"
    actions = _sse("response.completed", {"usage": {"output_tokens": 11}, "output": [{
        "type": "function_call", "name": "done", "arguments": json.dumps({
            "plan": "确认结果", "reason": "收到回执", "value": answer,
        }),
    }]})
    quota = _sse("response.failed", {
        "error": {"code": "subscription_sharing_usage_limit_exceeded"},
        "usage": {"output_tokens": 13},
    })
    verdict = _sse("response.completed", {"usage": {"output_tokens": 7}, "output": [{
        "type": "message", "content": [{"type": "output_text",
                                      "text": '{"success":true,"reason":"correct","confidence":1}'}],
    }]})
    script = iter([
        ("agent", actions), ("judge", httpx.Response(429, json={"error": {}})), ("judge", quota),
        ("judge", verdict),
    ])
    bodies = []

    def model(request):
        body = json.loads(request.content)
        expected, response = next(script)
        assert ("agent" if body.get("tools") else "judge") == expected
        bodies.append(body)
        return response

    _mock_responses(monkeypatch, model)
    first = await run_eval.main_async("local", "L05", recovery=ResumeOptions(tmp_path / "state", "l05", "before"))
    assert first["stop_reason"] == "quota_exhausted" and first["selected_slots"] == 0
    final = await run_eval.main_async("local", "L05", recovery=ResumeOptions(tmp_path / "state", "l05", "after"))
    assert final["selected_slots"] == 1 and final["cases"][0]["succeeded"]
    assert len(bodies) == 4 and bodies[1] == bodies[2] == bodies[3]
    costs = final["all_attempt_cost"]
    assert costs["agent"]["attempts"] == 1 and costs["judge"]["attempts"] == 3
    assert costs["agent"]["tokens"]["output_tokens"]["known_total"] == 11
    assert costs["judge"]["tokens"]["output_tokens"]["known_total"] == 20
    assert len(list((tmp_path / "traces").rglob("report.json"))) == 1
