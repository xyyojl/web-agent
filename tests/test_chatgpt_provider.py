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
