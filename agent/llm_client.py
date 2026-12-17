"""共享的 LLM Provider 调度与重试策略。

WebPlanner / ActionSelector / Verifier（llm_judge 模式）/ browser_tools
（browser_extract）过去各自实现了几乎一致的一段代码（客户端懒加载 +
429 固定等待 + 其余错误指数退避 + 耗尽后包装成 LLMError），大约
50~60 行 × 4 处。这段重试策略本身就是项目里声明过的统一策略
（见各调用方文档），不是"看起来像但各管各的"，所以值得收敛成一份：
一旦要调整重试次数、等待时间、日志格式，改一处即可，不会再出现
"抄了四份、改漏了一份"的情况——browser_tools.py 那份副本此前就已经
悄悄丢了 429 特殊处理和指数退避，这次顺带修好。

四处真正不同的只有"这次 LLM 返回算不算可用、怎么从 Message 里解析出
业务需要的结果"，这部分通过 parse_response 回调留在各调用方自己的
文件里，不塞进这个通用模块。
"""

import asyncio
import logging
import os
import uuid
from functools import partial
from typing import Callable, TypeVar, cast

import anthropic
import httpx2
from anthropic.types import Message, Usage

from agent.config import AgentConfig
from agent.exceptions import LLMError, LLMProviderStopped
from agent.llm_usage import current_accumulator, record_message, usage_key_for
from agent.request_usage import current_attempt, measure_attempt, observe_prepared_request

logger = logging.getLogger(__name__)

T = TypeVar("T")

# 进程级单例：所有 LLMClient 实例共享同一个底层连接池。四个调用方
# 用的是同一个 ANTHROPIC_API_KEY、同一个 base_url，没有理由各建一份
# 连接池——这一点和"要不要共用重试策略"是两件独立的事，所以拆成
# 模块级函数单独维护，不和 LLMClient 实例的生命周期绑在一起。
_shared_anthropic_client: anthropic.AsyncAnthropic | None = None


class _MessageEnvelope(Message):
    """Validate the SDK envelope independently of the provider's usage metadata."""

    usage: Usage | None = None


def _is_claude_model_message(message: Message) -> bool:
    # The SDK can construct loose models from malformed JSON without validation.
    try:
        fields = message.model_dump(exclude={"usage"}, warnings=False)
        envelope = _MessageEnvelope.model_validate(fields, strict=True)
    except (ValueError, TypeError, RecursionError):
        return False
    return bool(envelope.id and envelope.model)


async def _observe_anthropic_response(response: httpx2.Response) -> None:
    """Record headers before body reads and SDK decoding can fail."""
    observation = current_attempt()
    if observation is not None:
        observation.sdk_response = response
        observation.response(response.status_code, response.headers.get("request-id"))


def _get_shared_anthropic_client() -> anthropic.AsyncAnthropic:
    global _shared_anthropic_client
    if _shared_anthropic_client is None:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise LLMError("未配置 ANTHROPIC_API_KEY，无法调用 LLM", stage="request")
        # max_retries=0：重试只保留 call_with_retry 这一层。SDK 默认重试 2 次，
        # 两层叠加会让一次逻辑调用最坏发出 9 个 HTTP 请求，而 SDK 那层对
        # llm_usage 的 calls 计数和本模块的日志都不可见。
        _shared_anthropic_client = anthropic.AsyncAnthropic(
            max_retries=0, http_client=anthropic.DefaultAsyncHttpxClient(
                event_hooks={"request": [observe_prepared_request], "response": [_observe_anthropic_response]},
            ),
        )
    assert _shared_anthropic_client is not None  # 帮助静态类型检查器收窄为非 Optional
    return _shared_anthropic_client


class LLMOutputRetry(Exception):
    """调用方在 parse_response 里判定"这次输出不可用"时抛出，触发下一次重试。

    和网络层的 anthropic.APIError 走同一套指数退避逻辑——对
    LLMClient.call_with_retry() 来说，"HTTP 请求失败"和"HTTP 成功但
    模型输出内容有问题（空文本/JSON 解析失败/字段缺失等）"是同一类
    "这次尝试不算数，再试一次"事件，不需要调用方自己写 sleep/continue。
    """


class LLMEmptyResponse(LLMOutputRetry):
    """服务端返回了 200，但响应里没有可用内容（空 content / 没有 tool_use block）。

    与 LLMOutputRetry 共用重试路径，**归因不同**：这是端点没给出东西，不是模型
    给了非法内容。评测口径据此区分「没测成」与「模型给不出合法动作」（见
    eval/eval_core.py 的 _INFRA_ERROR_PREFIXES）。2026-09-08 那次全量跑批里 3 条
    重试耗尽的失败全部是这一类，却因为都走 LLMOutputRetry 而被判成了输出非法。
    """


class LLMProviderRequestError(Exception):
    """可重试的 Provider 请求错误，消息可写入评测日志。"""

    def __init__(self, message: str, *, rate_limited: bool = False) -> None:
        super().__init__(message)
        self.rate_limited = rate_limited


class LLMProviderDecodeError(LLMProviderRequestError):
    """A malformed response received after establishing a connection."""


class LLMClient:
    """封装"客户端懒加载 + 统一重试策略"，供各推理/决策/校验层复用。

    429 速率限制固定等待 config.rate_limit_delay 秒；其余 API 错误
    以及 parse_response 抛出的 LLMOutputRetry 按指数退避（2 ** attempt
    秒）重试；两者都在 config.llm_retry 次内耗尽后统一包装成
    LLMError 抛出，调用方按需自行捕获（比如 Verifier 会把它转成
    VerifyResult(success=False, ...)，而不是让异常继续往上抛）。
    """

    def __init__(self, config: AgentConfig) -> None:
        if config.llm_provider not in ("anthropic", "chatgpt"):
            raise LLMProviderStopped("WEBAGENT_LLM_PROVIDER 必须为 anthropic 或 chatgpt")
        self._config = config

    async def call_with_retry(
        self,
        *,
        caller_name: str,
        parse_response: Callable[[Message], T],
        retry_malformed_response: bool = False,
        **create_kwargs: object,
    ) -> T:
        """调用配置中的 Provider，返回 parse_response 解析后的结果。

        caller_name：日志前缀（如 "WebPlanner"/"ActionSelector"），方便从日志里
            分辨是谁在重试，不影响重试逻辑本身；同时经
            agent.llm_usage.CALLER_USAGE_KEYS 映射成 token 用量的归因键。
            新增调用方时必须在那张表里登记，否则用量会落进 "other"。
        create_kwargs：使用现有 Messages API 的请求格式
            （model/system/messages/tools/tool_choice/max_tokens 等）；
        ChatGPT Provider 会将适用的字段转换为 Responses API 请求。
            timeout 统一取 self._config.llm_timeout，调用方不需要重复传。
        retry_malformed_response：允许调用方通过输出重试路径处理 SDK 响应体的解码错误。
        """
        provider = self._config.llm_provider
        accumulator = current_accumulator()
        ledger = accumulator.requests if accumulator else None
        logical_id = uuid.uuid4().hex
        caller = usage_key_for(caller_name) if ledger else None
        max_attempts = max(1, self._config.llm_retry)
        last_exc: Exception | None = None

        for attempt in range(max_attempts):
            will_retry = attempt + 1 < max_attempts

            try:
                with measure_attempt(ledger, logical_id, attempt + 1, caller, provider) as observation:
                    assert "stream" not in create_kwargs, (
                        "LLMClient.call_with_retry() 不支持流式响应（stream=True）"
                    )
                    if provider == "chatgpt":
                        from agent.chatgpt_provider import ChatGPTProvider

                        create_message = partial(
                            ChatGPTProvider().create_message, strict_event_shapes=retry_malformed_response,
                        )
                    elif retry_malformed_response:
                        create_message = _get_shared_anthropic_client().messages.with_raw_response.create
                    else:
                        create_message = _get_shared_anthropic_client().messages.create
                    try:
                        raw_message = await create_message(
                            timeout=self._config.llm_timeout, **create_kwargs
                        )
                        if provider == "anthropic" and retry_malformed_response:
                            try:
                                raw_message = await raw_message.parse()
                            except (ValueError, RecursionError) as exc:
                                raise LLMOutputRetry("模型响应体无法解析为 JSON") from exc
                    except anthropic.APIConnectionError as exc:
                        if observation:
                            observation.transport_failed(exc.__cause__)
                        raise
                    except anthropic.APIStatusError as exc:
                        if observation and observation.stage != "response":
                            observation.response(exc.status_code, exc.response.headers.get("request-id"))
                        raise
                    except LLMProviderDecodeError as exc:
                        if not retry_malformed_response:
                            raise
                        raise LLMOutputRetry(str(exc)) from exc
                    finally:
                        if observation and provider == "anthropic":
                            observation.read_sdk_response()
                    message = cast(Message, raw_message)
                    valid_message = isinstance(message, Message) and (
                        provider == "chatgpt" or (
                            (observation is not None or retry_malformed_response) and _is_claude_model_message(message)
                        )
                    )
                    if observation:
                        if (provider == "anthropic" and not observation.response_index
                                and isinstance(message, Message)):
                            observation.response(request_id=getattr(message, "_request_id", None))
                            observation.native(message)
                        if valid_message:
                            observation.emit("message", message_received=True)
                        observation.stage = "parse"
                    # 位置必须在 parse_response 之前：输出不可用而被 LLMOutputRetry
                    # 重试掉的调用同样消耗了 token，移到后面会漏记它们。
                    record_message(caller_name, message)
                    if retry_malformed_response and not valid_message:
                        raise LLMOutputRetry("模型响应的消息结构无效")
                    if self._config.llm_provider == "chatgpt":
                        if message.stop_reason == "refusal":
                            raise LLMOutputRetry("ChatGPT 模型拒绝生成本次结果")
                        if message.stop_reason == "max_tokens":
                            raise LLMOutputRetry("ChatGPT 模型输出达到 token 上限，结果被截断")
                    return parse_response(message)
            except (anthropic.APIError, LLMProviderRequestError) as exc:
                last_exc = exc
                rate_limited = isinstance(exc, anthropic.RateLimitError) or (
                    isinstance(exc, LLMProviderRequestError) and exc.rate_limited
                )
                wait_secs = self._config.rate_limit_delay if rate_limited else 2**attempt
                logger.warning(
                    "%s LLM 调用失败（第 %d/%d 次尝试）: %s%s",
                    caller_name, attempt + 1, max_attempts, exc,
                    f"，即将等待 {wait_secs}s 后重试" if will_retry else "，已达重试上限",
                )
                if will_retry:
                    await asyncio.sleep(wait_secs)
            except LLMOutputRetry as exc:
                last_exc = exc
                logger.warning(
                    "%s %s（第 %d/%d 次尝试）: %s%s",
                    caller_name,
                    "服务端未返回可用内容" if isinstance(exc, LLMEmptyResponse) else "输出不可用",
                    attempt + 1, max_attempts, exc,
                    "，即将重试" if will_retry else "，已达重试上限",
                )
                if will_retry:
                    await asyncio.sleep(2**attempt)

        last_exc_desc = last_exc.message if isinstance(last_exc, LLMError) else str(last_exc)
        logger.error(
            "%s LLM 请求连续失败 %d 次，放弃重试: %s",
            caller_name, max_attempts, last_exc_desc,
        )
        # stage 区分"服务端没给出可用响应"与"响应拿到了但内容不可用"：前者是环境
        # 故障，后者是模型输出质量，评测口径对两者的处置不同（见 eval_core 的
        # _INFRA_ERROR_PREFIXES）。空响应虽然也从 parse_response 抛出，但归因在
        # 服务端，因此按 LLMEmptyResponse 单独判别，不能只看是不是 LLMOutputRetry。
        invalid_output = isinstance(last_exc, LLMOutputRetry) and not isinstance(
            last_exc, LLMEmptyResponse
        )
        raise LLMError(
            f"{caller_name} LLM 请求连续失败 {max_attempts} 次: {last_exc_desc}",
            stage="parse" if invalid_output else "request",
            retry_count=max_attempts,
        )
