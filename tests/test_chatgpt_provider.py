import asyncio
import base64
import hashlib
import json
import os
import time
from functools import partial
from pathlib import Path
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


@pytest.mark.parametrize("judge_write_fails", [False, True])
async def test_run_one_case_journals_judge_retry_separately(monkeypatch, tmp_path, judge_write_fails):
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

    responses = iter([
        text_response("读取版本号", 10),
        _sse("response.completed", {
            "output": [{"type": "function_call", "name": "done",
                        "arguments": json.dumps({"value": "v2.3.1", "reason": "已找到版本号"})}],
            "usage": {"output_tokens": 20},
        }),
        httpx.Response(429, headers={"x-request-id": "judge-429"}, json={"error": {}}),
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
                if event["event"] == "http_response"] == [(1, 429), (2, 200)]
        assert outcome.judge_event_count == len(judge_events)
        assert judge == summarize_requests(judge_events * 2)
    assert (judge["attempts"], judge["http_responses"], judge["messages"]) == (2, 2, 1)
    assert judge["tokens"]["output_tokens"] == {"known_total": 7, "unknown_attempts": 1}
    assert outcome.verify_llm_usage["judge"]["calls"] == 1
    assert "judge" not in report["llm_usage"]


@pytest.mark.parametrize("during_extract", [False, True])
async def test_quota_error_ends_eval_without_retry_or_artifact(monkeypatch, tmp_path, during_extract):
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
    with pytest.raises(SystemExit) as exc:
        await run_eval.main_async("local", "L01,L02", artifact_dir=str(archive))
    assert exc.value.code == 1
    assert len(requests) == (3 if during_extract else 1)
    assert not (tmp_path / "eval_summary.md").exists()
    assert not archive.exists()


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
