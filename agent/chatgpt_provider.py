"""ChatGPT plan Responses API transport and adapter for the existing LLM parsers."""

import asyncio
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
from anthropic.types import Message, StopReason, TextBlock, ToolUseBlock, Usage

from agent.chatgpt_auth import API_ROOT, USAGE_URL, access_token
from agent.config import DEFAULT_ANTHROPIC_MODEL
from agent.exceptions import LLMProviderStopped
from agent.llm_client import LLMOutputRetry, LLMProviderDecodeError, LLMProviderRequestError
from agent.request_usage import current_attempt, observe_prepared_request

_TOOL_NAMESPACE = "web_agent"


def _content(role: str, blocks: str | list[dict]) -> str | list[dict]:
    if isinstance(blocks, str):
        return blocks
    items = []
    for block in blocks:
        if block["type"] == "text":
            items.append({
                "type": "output_text" if role == "assistant" else "input_text",
                "text": block["text"],
            })
        elif block["type"] == "image" and role == "user" and block["source"]["type"] == "base64":
            image = block["source"]
            items.append({
                "type": "input_image", "detail": "auto",
                "image_url": f"data:{image['media_type']};base64,{image['data']}",
            })
        else:
            raise LLMProviderStopped("ChatGPT Provider 收到了不支持的消息内容")
    return items


def _request_body(request: dict) -> dict:
    model = request["model"]
    if not model.strip() or model == DEFAULT_ANTHROPIC_MODEL:
        raise LLMProviderStopped(
            "请先用 uv run python -m agent.chatgpt_auth models 查询模型，再设置 WEBAGENT_MODEL"
        )
    messages = [
        {"role": message["role"], "content": _content(message["role"], message["content"])}
        for message in request["messages"]
    ]
    body = {"model": model, "input": messages, "store": False, "stream": True}
    if instructions := request.get("system"):
        body["instructions"] = instructions
    if tools := request.get("tools"):
        body["tools"] = [{
            "type": "namespace",
            "name": _TOOL_NAMESPACE,
            "description": "Browser actions executed locally by Web Agent.",
            "tools": [
                {
                    "type": "function",
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["input_schema"],
                    "strict": False,
                }
                for tool in tools
            ],
        }]
        body["tool_choice"] = "required" if request.get("tool_choice") == {"type": "any"} else "auto"
        body["parallel_tool_calls"] = False
    # This plan route does not accept max_output_tokens or sampling overrides.
    return body


async def _events(lines: AsyncIterator[str], *, strict_event_shapes: bool) -> AsyncIterator[dict | None]:
    data: list[str] = []
    async for line in lines:
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
        elif not line and data:
            payload = "\n".join(data)
            data.clear()
            if payload == "[DONE]":
                return
            try:
                event = json.loads(payload)
            except (ValueError, RecursionError):
                if not strict_event_shapes:
                    raise LLMProviderDecodeError("ChatGPT 返回了无效的事件流") from None
                event = None
            if isinstance(event, dict):
                yield event
            elif strict_event_shapes:
                yield None


def _response_error(status: int | None, payload: object) -> None:
    error = payload.get("error", payload) if isinstance(payload, dict) else {}
    code = error.get("code") if isinstance(error, dict) else None
    if code == "subscription_sharing_usage_limit_exceeded":
        raise LLMProviderStopped(
            f"ChatGPT 套餐额度已达到限制。用量和额度设置：{USAGE_URL}",
            reason="quota_exhausted",
        )
    if code == "subscription_sharing_usage_unavailable":
        raise LLMProviderRequestError("暂时无法查询 ChatGPT 套餐用量")
    if status == 408:
        raise LLMProviderRequestError("ChatGPT 请求超时（HTTP 408）")
    if status is not None and status >= 500:
        raise LLMProviderRequestError(f"ChatGPT 服务暂不可用（HTTP {status}）")
    if status == 429:
        raise LLMProviderRequestError("ChatGPT 请求频率受限", rate_limited=True)
    if status in (401, 403):
        raise LLMProviderStopped(
            f"ChatGPT 套餐授权不可用（HTTP {status}）。请检查授权或重新运行 chatgpt_auth login"
        )
    # Error messages may echo inputs. Keep only a short, well-formed machine code.
    detail = code if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,100}", code) else None
    if (status is not None and 400 <= status < 500) or code in (
        "subscription_sharing_user_not_eligible", "subscription_sharing_unsupported_capability",
        "subscription_sharing_route_not_supported", "invalid_request_error",
    ):
        raise LLMProviderStopped(f"ChatGPT 拒绝此请求，请核对模型与套餐支持范围（{detail or status}）")
    raise LLMProviderRequestError(f"ChatGPT 请求未完成（{detail or status or 'stream_error'}）")


async def _observe_chatgpt_response(response: httpx.Response) -> None:
    observation = current_attempt()
    if observation:
        with observation.exclude_metering_time():
            observation.response(response.status_code, response.headers.get("x-request-id"))


def _valid_completed_output(output: object) -> bool:
    if not isinstance(output, list):
        return False
    for item in output:
        if not isinstance(item, dict) or item.get("type") not in ("message", "reasoning"):
            return False
        if item["type"] == "message":
            content = item.get("content")
            if not isinstance(content, list):
                return False
            for block in content:
                if not isinstance(block, dict) or block.get("type") not in ("output_text", "refusal"):
                    return False
                if block["type"] == "output_text" and not isinstance(block.get("text"), str):
                    return False
    return True


@dataclass
class _ResponseReadState:
    malformed: bool = False


async def _read_response(
    stream: httpx.Response, model: str, state: _ResponseReadState, *, strict_event_shapes: bool,
) -> Message:
    observation = current_attempt()
    if not stream.is_success:
        await stream.aread()
        try:
            problem = stream.json()
        except (ValueError, RecursionError):
            problem = None
        if observation:
            with observation.exclude_metering_time():
                observation.error_metadata(problem, stream.headers.get("x-request-id"))
        _response_error(stream.status_code, problem)
    async for event in _events(stream.aiter_lines(), strict_event_shapes=strict_event_shapes):
        if event is None:
            state.malformed = True
            continue
        event_type = event.get("type")
        response = event.get("response")
        failed = event_type in ("response.failed", "error")
        terminal = event_type in ("response.completed", "response.incomplete")
        if observation:
            with observation.exclude_metering_time():
                if failed:
                    observation.error_metadata(event, stream.headers.get("x-request-id"))
                else:
                    has_event_usage = strict_event_shapes and event.get("usage") is not None
                    if has_event_usage:
                        # The ledger folds snapshots by attempt and field. A known nested
                        # counter takes precedence over the same field at event level.
                        observation.native(event, terminal=terminal)
                    if isinstance(response, dict):
                        if response.get("usage") is not None or (terminal and not has_event_usage):
                            observation.native(response, terminal=terminal)
                        else:
                            observation.identify(response)
        if failed:
            if not strict_event_shapes:
                _response_error(None, event.get("response", event))
            for payload in (response, event):
                if isinstance(payload, dict):
                    error = payload.get("error", payload)
                    if isinstance(error, dict) and any(
                        isinstance(error.get(key), str) and error[key].strip() for key in ("code", "message")
                    ):
                        _response_error(None, payload)
            state.malformed = True
            continue
        # Keep reading after a bad Judge event so terminal usage and quota stops survive.
        if strict_event_shapes and (not isinstance(event_type, str) or not event_type.strip()):
            state.malformed = True
            continue
        stop_reason: StopReason | None = None
        if event_type == "response.completed":
            if not isinstance(response, dict):
                state.malformed = strict_event_shapes
                continue
            if strict_event_shapes and not _valid_completed_output(response.get("output")):
                state.malformed = True
                continue
        elif event_type == "response.incomplete":
            details = response.get("incomplete_details") if isinstance(response, dict) else None
            reason = details.get("reason") if isinstance(details, dict) else None
            if strict_event_shapes and (not isinstance(reason, str) or not reason):
                state.malformed = True
                continue
            if reason == "content_filter":
                stop_reason = "refusal"
            elif reason == "max_output_tokens":
                stop_reason = "max_tokens"
            elif state.malformed:
                break
            else:
                raise LLMProviderRequestError("ChatGPT 未完成模型输出")
        else:
            continue
        try:
            message = _message(response, model, stop_reason)
        except (KeyError, AttributeError, TypeError, ValueError):
            if not strict_event_shapes:
                if observation:
                    observation.stage = "convert"
                raise LLMOutputRetry("ChatGPT 返回的结果结构无效") from None
            state.malformed = True
            continue
        if state.malformed:
            break
        if observation:
            observation.stage = "convert"
        return message
    if state.malformed:
        raise LLMProviderDecodeError("ChatGPT 返回了无效的事件流")
    raise LLMProviderRequestError("ChatGPT 事件流提前结束，未收到完成事件")


def _function_call(item: dict) -> ToolUseBlock:
    try:
        arguments = json.loads(item.get("arguments", ""))
    except (TypeError, ValueError):
        arguments = None
    # Every local action requires a reason, so an empty object fails existing validation.
    if not isinstance(arguments, dict):
        arguments = {}
    name = item.get("name", "").removeprefix(f"{_TOOL_NAMESPACE}.")
    if item.get("namespace") not in (None, _TOOL_NAMESPACE):
        name = ""
    return ToolUseBlock(
        type="tool_use", id=item.get("call_id") or "call", name=name, input=arguments,
    )


def _message(response: dict, model: str, stop_reason: StopReason | None) -> Message:
    content = []
    # A terminal incomplete event retains usage but cannot supply text or tool calls.
    output = response.get("output", []) if stop_reason is None else []
    for item in output:
        if item["type"] == "function_call":
            content.append(_function_call(item))
        elif item["type"] == "message":
            for block in item.get("content", []):
                if block["type"] == "output_text":
                    content.append(TextBlock(type="text", text=block["text"]))
                elif block["type"] == "refusal":
                    stop_reason = "refusal"
    usage = response.get("usage") or {}
    cached = (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)
    return Message(
        type="message", id=response.get("id") or "response", role="assistant",
        model=response.get("model") or model, content=content,
        stop_reason=stop_reason,
        usage=Usage(
            input_tokens=max(0, usage.get("input_tokens", 0) - cached),
            output_tokens=usage.get("output_tokens", 0),
            cache_read_input_tokens=cached,
        ),
    )


class ChatGPTProvider:
    async def create_message(
        self, *, timeout: float, strict_event_shapes: bool = False, **request: object,
    ) -> Message:
        observation = current_attempt()
        body = _request_body(request)
        state = _ResponseReadState()
        try:
            token = await asyncio.to_thread(access_token)
            async with asyncio.timeout(timeout) as deadline:
                if observation:
                    observation.transport_deadline = deadline
                async with httpx.AsyncClient(
                    timeout=timeout,
                    event_hooks={"request": [observe_prepared_request], "response": [_observe_chatgpt_response]},
                ) as client:
                    async with client.stream(
                        "POST", f"{API_ROOT}/responses", json=body,
                        headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"},
                    ) as stream:
                        return await _read_response(
                            stream, body["model"], state, strict_event_shapes=strict_event_shapes,
                        )
        except (httpx.HTTPError, TimeoutError) as exc:
            if observation:
                observation.transport_failed(exc)
            if state.malformed:
                raise LLMProviderDecodeError("ChatGPT 返回了无效的事件流") from None
            raise LLMProviderRequestError(f"ChatGPT 连接失败（{type(exc).__name__}）") from None
        finally:
            if observation:
                observation.transport_deadline = None
