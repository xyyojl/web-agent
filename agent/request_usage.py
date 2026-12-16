"""Provider-native observations for a retry attempt. Events contain metadata only."""

import asyncio
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
import hmac
import json
import logging
import re
import time
import uuid

import httpx
import httpx2

from agent.privacy import redact_text

logger = logging.getLogger(__name__)

TOKEN_FIELDS = (
    "total_input_tokens", "uncached_input_tokens", "cache_read_input_tokens",
    "cache_creation_input_tokens", "cache_creation_5m_tokens", "cache_creation_1h_tokens",
    "output_tokens", "reasoning_tokens", "image_tokens",
)
KEY_FIELDS = ("run_id", "phase", "logical_call_id", "attempt")
_PROVIDER_ID_FIELDS = ("request_id", "response_id", "returned_model")
_FINGERPRINT = re.compile(r"hmac-sha256:[0-9a-f]{64}")
_active_attempt: ContextVar["RequestAttempt | None"] = ContextVar("request_attempt", default=None)


def _field(obj, key):
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _count(obj, key):
    value = _field(obj, key)
    return value if type(value) is int and value >= 0 else None


def _identifier(value):
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,256}", value):
        return value
    return None


def protect_identifiers(event, *, fingerprint_key=None, sensitive_values=None):
    """Fingerprint new identifiers and only export fingerprints from disk."""
    safe = dict(event)
    for field in _PROVIDER_ID_FIELDS:
        value = safe.get(field)
        if value is None:
            continue
        if fingerprint_key is None:
            if not _FINGERPRINT.fullmatch(value):
                safe[field] = None
        elif redact_text(value, sensitive_values) != value:
            safe[field] = None
        else:
            digest = hmac.digest(fingerprint_key, value.encode("ascii"), "sha256")
            safe[field] = f"hmac-sha256:{digest.hex()}"
    return safe


def native_tokens(provider, usage):
    """Null denotes absent or invalid; totals and their components overlap."""
    counts = dict.fromkeys(TOKEN_FIELDS)
    counts["output_tokens"] = _count(usage, "output_tokens")
    details = _field(usage, "output_tokens_details")
    if provider == "chatgpt":
        total = _count(usage, "input_tokens")
        cached = _count(_field(usage, "input_tokens_details"), "cached_tokens")
        counts.update(total_input_tokens=total, cache_read_input_tokens=cached,
                      image_tokens=_count(_field(usage, "input_tokens_details"), "image_tokens"),
                      reasoning_tokens=_count(details, "reasoning_tokens"))
        if total is not None and cached is not None and total >= cached:
            counts["uncached_input_tokens"] = total - cached
    else:
        ordinary = _count(usage, "input_tokens")
        read = _count(usage, "cache_read_input_tokens")
        write = _count(usage, "cache_creation_input_tokens")
        ttl = _field(usage, "cache_creation")
        counts.update(uncached_input_tokens=ordinary, cache_read_input_tokens=read,
                      cache_creation_input_tokens=write,
                      cache_creation_5m_tokens=_count(ttl, "ephemeral_5m_input_tokens"),
                      cache_creation_1h_tokens=_count(ttl, "ephemeral_1h_input_tokens"),
                      reasoning_tokens=_count(details, "thinking_tokens"))
        if ordinary is not None and read is not None and write is not None:
            counts["total_input_tokens"] = ordinary + read + write
    return counts


def _content_has_image(content):
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") in ("image", "input_image"):
            return True
        if block.get("type") == "tool_result" and _content_has_image(block.get("content")):
            return True
    return False


async def observe_prepared_request(request: httpx.Request | httpx2.Request):
    """Inspect only the serialized body; SDK input iterators must remain untouched."""
    observation = current_attempt()
    if observation is None:
        return
    with observation.exclude_metering_time():
        observation.stage = "request"
        # A 307/308 redirect can reuse the byte stream without exposing Request.content.
        if request.stream is observation.last_stream:
            return
        observation.last_stream = request.stream
        try:
            content = request.content
            if not content:
                observation.image = False
                return
            body = json.loads(content)
        except (ValueError, httpx.RequestNotRead, httpx2.RequestNotRead, RecursionError):
            observation.image = None
            return
        messages = body.get("messages", body.get("input")) if isinstance(body, dict) else None
        observation.image = any(
            _content_has_image(msg.get("content")) for msg in messages if isinstance(msg, dict)
        ) if isinstance(messages, list) else None


class RequestAttempt:
    def __init__(self, ledger, logical_id, attempt, caller, provider):
        self.ledger = ledger
        self.key = dict(run_id=ledger.run_id, phase=ledger.phase,
                        logical_call_id=logical_id, attempt=attempt)
        self.provider = provider
        self.started = time.monotonic()
        self.stage = "prepare"
        self.image = None
        self.response_index = 0
        self.snapshot_index = 0
        self.last_stream = None
        self.sdk_response: httpx2.Response | None = None
        self.transport_deadline: asyncio.Timeout | None = None
        self.emit("start", caller=caller, provider=provider)

    def emit(self, event, **metadata):
        self.ledger.append(dict(self.key, event=event, **metadata))

    @contextmanager
    def exclude_metering_time(self):
        """Keep synchronous measurement and persistence outside the transport budget."""
        deadline = self.transport_deadline
        when = deadline.when() if deadline is not None and not deadline.expired() else None
        if when is None:
            yield
            return
        started = time.monotonic()
        try:
            yield
        finally:
            deadline.reschedule(when + (time.monotonic() - started))

    def transport_failed(self, error):
        if self.stage == "request" and isinstance(
            error, (
                httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError,
                httpx.ProxyError, httpx.UnsupportedProtocol,
                httpx2.PoolTimeout, httpx2.ConnectTimeout, httpx2.ConnectError,
                httpx2.ProxyError, httpx2.UnsupportedProtocol,
            )
        ):
            self.stage = "connect"

    def response(self, status=None, request_id=None):
        self.stage = "response"
        self.response_index += 1
        self.emit("http_response", response_index=self.response_index, http_sent=True, http_response=True, http_status=status,
                  request_id=_identifier(request_id), image_attached=self.image)

    def error_metadata(self, payload, header_id):
        if not isinstance(payload, dict):
            return
        response = payload.get("response")
        sources = (payload, payload.get("error"), response, _field(response, "error"))
        previous_snapshot = self.snapshot_index
        for source in sources:
            if not isinstance(source, dict):
                continue
            request_id = _identifier(source.get("request_id"))
            if request_id and not _identifier(header_id):
                self.emit("identity", request_id=request_id)
                header_id = request_id
            if source.get("usage") is not None:
                self.native(source)
            else:
                self.identify(source)
        if self.snapshot_index == previous_snapshot:
            self.native({})

    def identify(self, response):
        identity = {
            "response_id": _identifier(_field(response, "id")),
            "returned_model": _identifier(_field(response, "model")),
        }
        known = {key: value for key, value in identity.items() if value is not None}
        if known:
            self.emit("identity", **known)

    def native(self, response, *, terminal=True):
        self.identify(response)
        usage = _field(response, "usage")
        self.snapshot_index += 1
        self.emit("native_response", terminal=terminal, snapshot_index=self.snapshot_index, usage_present=usage is not None,
                  tokens=native_tokens(self.provider, usage))

    def read_sdk_response(self):
        """Use the body already read by the SDK, before any numeric coercion."""
        response = self.sdk_response
        self.sdk_response = None
        if response is None:
            return
        try:
            payload = response.json()
        except (ValueError, httpx2.ResponseNotRead, RecursionError):
            return
        if isinstance(payload, dict):
            if response.is_success:
                self.native(payload)
            else:
                self.error_metadata(payload, response.headers.get("request-id"))

    def finish(self, success):
        unsent = not self.response_index and self.stage in ("prepare", "connect")
        self.emit("finish", image_prepared=self.image, terminal_stage="success" if success else self.stage,
                  duration_ms=round((time.monotonic() - self.started) * 1000),
                  **({"http_sent": False, "image_attached": False} if unsent else {}))


class RequestLedger:
    def __init__(self, run_id=None, phase="agent", sink: Callable | None = None):
        self.run_id = run_id or uuid.uuid4().hex
        self.phase = phase
        self.sink = sink
        self.events = []
        self._write_failed = False
        self.persisted_count = 0

    def append(self, event):
        self.events.append(event)
        if self.sink is None or self._write_failed:
            return
        try:
            self.sink(event)
            self.persisted_count += 1
        except Exception:
            # Keep the persisted prefix and keep measuring in memory without
            # changing the provider result or triggering another paid request.
            self._write_failed = True
            logger.warning("请求日志写入失败，本阶段后续事件仅保留在内存中")

    @property
    def complete(self):
        return not self._write_failed and self.persisted_count == len(self.events)


def summarize_requests(events: Iterable[dict]) -> dict:
    """Fold lifecycle observations by identity. Re-importing a journal is idempotent."""
    attempts = {}
    responses = set()
    for event in events:
        key = tuple(event[name] for name in KEY_FIELDS)
        row = attempts.setdefault(key, {})
        # Snapshots for one attempt are cumulative. Missing fields in a later
        # snapshot cannot erase counters already received before a stream cut.
        if event["event"] == "native_response":
            tokens = row.setdefault("tokens", {})
            versions = row.setdefault("versions", {})
            for name, value in event["tokens"].items():
                if value is not None and event["snapshot_index"] > versions.get(name, 0):
                    tokens[name] = value
                    versions[name] = event["snapshot_index"]
                    row.setdefault("confirmed", {})[name] = event["terminal"]
        else:
            row.update(event)
        if event["event"] == "http_response":
            responses.add((*key, event["response_index"]))
    counts = {name: {"known_total": 0, "unknown_attempts": 0} for name in TOKEN_FIELDS}
    for row in attempts.values():
        if row.get("http_sent") is False:
            continue
        tokens = row.get("tokens", {})
        confirmed = row.get("confirmed", {})
        # Only native_tokens derives uncached input. Counters from different
        # snapshots may describe different totals, even for the same attempt.
        for name, bucket in counts.items():
            value = tokens.get(name)
            if value is None or not confirmed.get(name):
                bucket["unknown_attempts"] += 1
            if value is not None:
                bucket["known_total"] += value
    return {
        "attempts": len(attempts),
        "unsent_attempts": sum(row.get("http_sent") is False for row in attempts.values()),
        "http_responses": len(responses),
        "attempts_with_response": sum(row.get("http_response") is True for row in attempts.values()),
        "messages": sum(row.get("message_received") is True for row in attempts.values()),
        "tokens": counts,
    }


def current_attempt():
    return _active_attempt.get()


@contextmanager
def measure_attempt(ledger, logical_id, attempt, caller, provider):
    observation = RequestAttempt(ledger, logical_id, attempt, caller, provider) if ledger else None
    token = _active_attempt.set(observation)
    success = False
    try:
        yield observation
        success = True
    finally:
        _active_attempt.reset(token)
        if observation:
            observation.finish(success)


_EVENT_FIELDS = {
    "start": {"caller", "provider"},
    "http_response": {"response_index", "http_sent", "http_response", "http_status", "request_id", "image_attached"},
    "identity": {"response_id", "request_id", "returned_model"},
    "native_response": {"terminal", "snapshot_index", "usage_present", "tokens"},
    "message": {"message_received"},
    "finish": {"image_prepared", "terminal_stage", "duration_ms", "http_sent", "image_attached"},
}


def validate_request_event(event: dict) -> None:
    """Reject malformed or non-allowlisted journal metadata before export."""
    kind = event["event"]
    fields = set(event) - set(KEY_FIELDS) - {"event"}
    allowed = _EVENT_FIELDS[kind]
    if not fields <= allowed or (kind not in ("identity", "finish") and fields != allowed):
        raise ValueError("unexpected event fields")
    if not _identifier(event["run_id"]) or event["phase"] not in ("agent", "judge"):
        raise ValueError("invalid run")
    if not re.fullmatch("[0-9a-f]{32}", event["logical_call_id"]) or not _count(event, "attempt"):
        raise ValueError("invalid attempt")
    for key in fields & {"response_id", "request_id", "returned_model"}:
        value = event[key]
        if value is not None and (
            not isinstance(value, str) or not _identifier(value.replace("[REDACTED:browser_type_input]", "x"))
        ):
            raise ValueError("invalid identifier")
    for key in fields & {"image_attached", "image_prepared"}:
        if event[key] is not None and type(event[key]) is not bool:
            raise ValueError("invalid image flag")
    if kind == "start":
        if event["provider"] not in ("anthropic", "chatgpt") or event["caller"] not in (
            "planner", "selector", "extractor", "judge", "merged_decider", "other",
        ):
            raise ValueError("invalid caller")
    elif kind == "http_response":
        if not _count(event, "response_index") or event["http_sent"] is not True or event["http_response"] is not True:
            raise ValueError("invalid response")
        if event["http_status"] is not None and _count(event, "http_status") is None:
            raise ValueError("invalid HTTP status")
    elif kind == "native_response":
        if type(event["terminal"]) is not bool or not _count(event, "snapshot_index"):
            raise ValueError("invalid snapshot")
        tokens = event["tokens"]
        if not isinstance(tokens, dict) or set(tokens) != set(TOKEN_FIELDS) or type(event["usage_present"]) is not bool:
            raise ValueError("invalid usage")
        if any(value is not None and _count(tokens, name) is None for name, value in tokens.items()):
            raise ValueError("invalid counter")
    elif kind == "message" and event["message_received"] is not True:
        raise ValueError("invalid message")
    elif kind == "finish":
        if event["terminal_stage"] not in ("prepare", "connect", "request", "response", "convert", "parse", "success"):
            raise ValueError("invalid stage")
        if _count(event, "duration_ms") is None or event.get("http_sent", False) is not False:
            raise ValueError("invalid finish")


def validate_complete_attempts(events: Iterable[dict]) -> None:
    """Require a full lifecycle in the original journal of a completed run."""
    finished = {}
    for event in events:
        key = tuple(event[field] for field in KEY_FIELDS)
        kind = event["event"]
        if kind == "start":
            if key in finished:
                raise ValueError("duplicate attempt start")
            finished[key] = False
        elif key not in finished or finished[key]:
            raise ValueError("request event outside its attempt")
        elif kind == "finish":
            finished[key] = True
    if not all(finished.values()):
        raise ValueError("unfinished request attempt")
