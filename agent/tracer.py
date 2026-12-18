"""执行轨迹记录层。

每步以一行 JSON 追加写入 trace.jsonl；任务结束后汇总生成 report.json。
写入策略：拼好整行字符串一次性 write + flush + fsync，
不使用 json.dump 直接写文件句柄，避免并发写入时出现半行截断。
"""

import hashlib
import json
import os
import time
import uuid
from datetime import datetime, timezone

from agent.types import AgentResult, ContentSafetyAssessment, LLMAction, ObserveResult, ToolResult
from agent.privacy import extract_sensitive_values, redact_data, redact_text
from agent.llm_usage import current_accumulator, usage_delta
from agent.request_usage import protect_identifiers, summarize_requests
from agent.prompts import neutralize_boundary_tags

# [Y3-2] Trace JSONL schema 版本号。v3 在 v2 的 observation / tool_output
# 证据字段之上新增 screenshot_omission_reason，用于区分截图真正缺失与
# 因 content safety 策略故意不持久化。下游据此不把旧 v2 当成当前安全格式。
_TRACE_SCHEMA_VERSION = 3

# tool_output 单条最大字符数，超过时截断并记录完整内容的 sha256 摘要。
_TOOL_OUTPUT_MAX_CHARS = 10_000
_PRIVACY_REDACTION_VERSION = 1
_SUSPECTED_REDACTION = "[REDACTED:suspected_content]"
_SUSPECTED_PLAN = "内容安全状态为 suspected；计划文本已最小化"
_SUSPECTED_REASON = "内容安全状态为 suspected；动作理由已最小化"
_SUSPECTED_ERROR = "内容安全状态为 suspected；错误详情已最小化"


class TraceLogger:
    """负责单次 run 的截图路径分配、逐步 trace 记录与最终报告生成。"""

    def __init__(self, base_dir: str = "traces") -> None:
        self.base_dir = base_dir
        self.run_id = f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        self.run_dir = os.path.join(base_dir, self.run_id)
        os.makedirs(self.run_dir, exist_ok=True)

        self.trace_path = os.path.join(self.run_dir, "trace.jsonl")
        self.report_path = os.path.join(self.run_dir, "report.json")

        self._screenshot_step = 0
        # 记录最近一次分配出去的截图路径，供 write_report() 写入
        # report.json 的 last_screenshot 字段——next_screenshot_path()
        # 是全局唯一的截图路径分配入口（主循环 observe() 每步一次、
        # 以及 browser_screenshot 工具的显式 screenshot 动作都经它分配），
        # 因此这里天然就是"整个 run 里最后一张截图"的路径，不需要
        # AgentController 再额外传参数进来同步维护一份。
        self._last_screenshot_path: str | None = None
        # 用于计算每步 duration_ms：以上一次 record() 结束时刻为基准。
        # 这里在构造时先设一个兜底值——如果调用方在 open() 成功后没有调用
        # reset_step_timer()，第一步的 duration_ms 会从这一刻（TraceLogger
        # 构造时刻）算起，包含构造之后到第一次 record() 之间的全部耗时。
        self._last_time = time.monotonic()
        # 逐步 token 归因的基准，与 _last_time 同理：record() 时用当前累计值减去
        # 这份快照。主循环开始前不会发生 LLM 调用，初始基准为空。
        self._last_request_event = 0
        self._recorded_steps = 0
        self._last_usage_snapshot: dict[str, dict[str, int]] = {}
        # 仅保存在内存中；用于把 LLM 在 plan/reason 等字段里复述的 type 输入替换掉。
        self._sensitive_values: set[str] = set()
        self._request_fingerprint_key = os.urandom(32)

    def record_request_event(self, event: dict) -> None:
        """Keep request evidence even when the provider stops before finalization."""
        path = os.path.join(self.run_dir, "requests.jsonl")
        safe_event = protect_identifiers(
            event, fingerprint_key=self._request_fingerprint_key, sensitive_values=self._sensitive_values,
        )
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(safe_event, ensure_ascii=False) + "\n")

    def reset_step_timer(self) -> None:
        """把 duration_ms 的计时基准重置为当前时刻。

        必须在 browser_open()（page.goto + 重试 + 登录页人工确认）成功
        结束、真正进入"观察->规划->决策->执行"主循环之前调用一次，否则
        第一步的 duration_ms 会把 open() 的耗时也算进去——包括登录页信号
        命中时 ask_human() 阻塞等待真人从终端输入选择的时间，这个等待
        时长和 agent 本身跑得快不快毫无关系，混进第一步的耗时里会让它
        变成一个和"这一步实际花了多久"脱节的离群值。
        """
        self._last_time = time.monotonic()

    def next_screenshot_path(self) -> str:
        """分配下一张截图路径，步数从 001 开始自动递增。"""
        self._screenshot_step += 1
        filename = f"step-{self._screenshot_step:03d}.png"
        path = os.path.join(self.run_dir, filename)
        self._last_screenshot_path = path
        return path

    @property
    def last_screenshot_path(self) -> str | None:
        """整个 run 目前为止分配出去的最后一张截图路径；一张都还没有时为 None。"""
        return self._last_screenshot_path

    def clear_last_screenshot(self) -> None:
        """当前页面不能安全持久化截图时，避免 report 指向旧页面截图。"""
        self._last_screenshot_path = None

    def discard_screenshot(self, path: str | None) -> None:
        """丢弃当前 run 的指定截图，并清除 report 的最后截图引用。

        仅删除位于本次 run 目录内的文件，避免安全收尾路径因异常路径被利用而
        删除任意外部文件。截图已不存在时同样清除引用，保持 trace/report 不再
        指向可能含不可信内容的 artifact。
        """
        if path:
            run_dir = os.path.abspath(self.run_dir)
            candidate = os.path.abspath(path)
            if os.path.commonpath((run_dir, candidate)) == run_dir:
                try:
                    os.remove(candidate)
                except FileNotFoundError:
                    pass
        self.clear_last_screenshot()

    def register_sensitive_value(self, value: str | None) -> None:
        """登记 browser_type 输入，仅用于随后所有持久化字段的脱敏。"""
        if value:
            self._sensitive_values.add(value)

    def register_task_sensitive_values(self, task: str) -> None:
        """在 LLM 规划前登记任务中的敏感赋值，覆盖其后续的自由文本回显。"""
        self._sensitive_values.update(extract_sensitive_values(task))

    @property
    def registered_sensitive_values(self) -> set[str]:
        """返回本次 run 已登记的 browser_type 输入值副本。

        Eval 层需要把同一套运行期脱敏边界带到 artifact/summary 的持久化
        入口；返回副本，避免调用方修改 TraceLogger 自己维护的集合。
        该值只能在内存中的 CaseOutcome 间传递，绝不能作为 report 或
        artifact 字段写盘。
        """
        return set(self._sensitive_values)

    def redact_for_persistence(self, value: str | None) -> str | None:
        return self._redact(value)

    @staticmethod
    def _parse_selector_level(selector: str | None) -> str | None:
        """从 selector 字符串解析定位策略层级（兜底方案）。

        例如 "text=Quickstart" -> "text"；"css=#submit" -> "css"；
        无 "=" 分隔符的原始 selector 归类为 "raw"；selector 为空返回 None。

        注意：这只是按前缀猜的，不代表最终真的是这一级命中的——比如
        "text=xxx" 本身就是合法的 Playwright locator 语法，可能在
        browser_click 三级降级的第一级（css/locator）就直接命中了，
        根本没走到 text 这一级。record() 会优先用 _resolve_selector_level
        读取 ToolResult.output 里的真实结果，只有拿不到时才退回这个猜测。
        """
        if not selector:
            return None
        if "=" in selector:
            level, _ = selector.split("=", 1)
            return level
        return "raw"

    @classmethod
    def _resolve_selector_level(cls, action: LLMAction, result: ToolResult) -> str | None:
        """解析这一步实际生效的 selector_level。

        click 动作的 browser_click() 会把三级降级里真正命中的那一级
        （"css"/"text"/"role"）写进 ToolResult.output（一段 JSON 字符串），
        这是唯一可信的来源；只有 output 缺失/非 click 动作/解析失败时，
        才退回 _parse_selector_level 按 selector 字符串前缀做的猜测。
        """
        if action.get("action") == "click":
            output = result.get("output")
            if isinstance(output, str):
                try:
                    parsed = json.loads(output)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict) and isinstance(parsed.get("selector_level"), str):
                    return parsed["selector_level"]
        return cls._parse_selector_level(action.get("selector"))

    @staticmethod
    def _content_sha256(value: object) -> str:
        """与 inspect_untrusted_content() 对齐，计算字段级检测摘要。"""
        raw = value if isinstance(value, str) else json.dumps(
            value, ensure_ascii=False, sort_keys=True, default=str,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @classmethod
    def _is_suspected_field(
        cls, value: object, source: str, content_safety: ContentSafetyAssessment,
    ) -> bool:
        """仅最小化实际触发 suspected 信号的字段，而非整个 observation。"""
        if content_safety["status"] != "suspected":
            return False
        digest = cls._content_sha256(value)
        return any(
            signal["source"] == source and signal["content_sha256"] == digest
            for signal in content_safety["signals"]
        )

    def _minimize_observation(
        self, obs: ObserveResult, content_safety: ContentSafetyAssessment,
    ) -> dict:
        """构造 suspected trace 的字段级安全摘要。

        检测信号只有字段整体 hash，没有安全的命中字符范围。因此同一字段既有
        正常业务文字又有疑似指令时，整个字段替换为固定摘要；其他未命中字段仍
        保留，避免把 observation 粗暴清空。
        """
        title = obs.get("title")
        visible_text = obs.get("visible_text_summary")
        safe_elements = []
        for element in obs.get("interactive_elements", []):
            name_hit = self._is_suspected_field(
                element.get("name"), "interactive_element", content_safety,
            )
            href_hit = self._is_suspected_field(
                element.get("href"), "interactive_href", content_safety,
            )
            safe_element = dict(element)
            if name_hit:
                safe_element["name"] = _SUSPECTED_REDACTION
            if href_hit:
                safe_element["href"] = _SUSPECTED_REDACTION
            # selector 常会复述元素 name；元素任一字段命中时一并最小化。
            if name_hit or href_hit:
                safe_element["selector"] = _SUSPECTED_REDACTION
            safe_elements.append(safe_element)

        return {
            "title": self._redact(
                _SUSPECTED_REDACTION
                if self._is_suspected_field(title, "page_title", content_safety)
                else title
            ),
            "text_hash": obs.get("text_hash"),
            "visible_text_summary": self._redact(
                _SUSPECTED_REDACTION
                if self._is_suspected_field(visible_text, "visible_text", content_safety)
                else visible_text
            ),
            "interactive_elements": redact_data(safe_elements, self._sensitive_values),
        }

    @staticmethod
    def _neutralize(value: str | None) -> str | None:
        """对文本字段做边界标签中和，``None`` 保持 ``None``。"""
        if value is None:
            return None
        return neutralize_boundary_tags(value)

    @staticmethod
    def _neutralize_observation(observation: dict) -> dict:
        """对 observation 中的页面派生文本字段做边界标签中和。

        仅处理可能包含页面内容的字符串字段（title / visible_text_summary /
        interactive_elements 的 name / href / selector），text_hash 等
        系统生成字段不受影响。
        """
        safe = dict(observation)
        safe["title"] = TraceLogger._neutralize(safe.get("title"))
        safe["visible_text_summary"] = TraceLogger._neutralize(safe.get("visible_text_summary"))
        elements = safe.get("interactive_elements")
        if isinstance(elements, list):
            safe_elements = []
            for el in elements:
                if isinstance(el, dict):
                    safe_el = dict(el)
                    for key in ("name", "href", "selector"):
                        safe_el[key] = TraceLogger._neutralize(safe_el.get(key))
                    safe_elements.append(safe_el)
                else:
                    safe_elements.append(el)
            safe["interactive_elements"] = safe_elements
        return safe

    def record(
        self,
        step: int,
        obs: ObserveResult,
        plan: str,
        action: LLMAction,
        result: ToolResult,
        content_safety: ContentSafetyAssessment | None = None,
        *,
        restricted_history: bool = False,
        safe_safety_evidence: str | None = None,
    ) -> None:
        """追加写入一行 trace 记录。

        DS-Y3: 记录完整的观察证据和执行证据，确保 trace 可复盘：
        - observation 嵌套字段：title / text_hash / visible_text_summary / interactive_elements
        - tool_output：ToolResult.output（截断至 10,000 字符，超出时记录 sha256）
        - trace_schema_version：供下游区分新旧格式

        安全约束（Implementation Contract）：
        - 不记录 browser_type() 的输入文本值（action["text"] 不写入 trace）
        - 不记录 .env、认证 token、cookie、Authorization header
        - 受限历史只影响模型生成字段；当前观察决定截图是否落盘。
          安全中止可传入已最小化的规则证据。
        """
        if action.get("action") == "type":
            self.register_sensitive_value(action.get("text"))
        now = time.monotonic()
        duration_ms = int((now - self._last_time) * 1000)
        self._last_time = now

        accumulator = current_accumulator()
        llm_usage: dict[str, dict[str, int]] | None = None
        if accumulator is not None:
            snapshot = accumulator.snapshot()
            llm_usage = usage_delta(snapshot, self._last_usage_snapshot)

        effective_safety = content_safety or obs.get(
            "content_safety", ContentSafetyAssessment(status="clean", signals=[])
        )
        suspected = effective_safety["status"] == "suspected"
        redact_model_text = suspected or restricted_history
        suspected_extract = suspected and any(
            signal["source"] == "extractor_output"
            for signal in effective_safety["signals"]
        )
        if suspected_extract or restricted_history:
            # extractor_output 的信号 hash 已在 content_safety 中持久化；不能
            # 再通过 ToolResult.output 反向写入命中的原文。
            tool_output, tool_output_truncated, tool_output_sha256 = None, False, None
        else:
            tool_output, tool_output_truncated, tool_output_sha256 = (
                self._process_tool_output(result.get("output"))
            )
        observation = self._minimize_observation(obs, effective_safety)
        screenshot_omission_reason = None
        screenshot_path = obs.get("screenshot_path")
        if effective_safety["status"] in {"suspected", "blocked"}:
            # Observer 通常会在此之前跳过截图；若调用路径先生成了截图再得出
            # 安全结论，trace 层仍要删除本 run 内的文件，不能让异常路径把原文
            # 留在 artifact 中。
            self.discard_screenshot(screenshot_path)
            screenshot_path = ""
            screenshot_omission_reason = f"content_safety_{effective_safety['status']}"

        # DS-N1: 在 _redact 之后对可能包含页面派生内容的动态文本字段
        # 做 Unicode 转义中和，确保模型复述的 </trusted_user_task> 等
        # 边界标签不以原始形式进入 trace JSONL。suspected 策略的固定
        # 替换文本不含 <>&，中和函数对它们是幂等的。
        error_msg = result.get("error_msg")
        if redact_model_text and error_msg:
            error_msg = safe_safety_evidence or _SUSPECTED_ERROR
        selector_level = self._resolve_selector_level(action, result)
        if redact_model_text and selector_level not in ("css", "text", "role", "raw"):
            selector_level = None
        entry = {
            # --- 现有顶层字段（保留，向后兼容） ---
            "run_id": self.run_id,
            "step": step,
            "timestamp": self._now_iso(),
            "url": obs.get("url"),
            "plan": self._neutralize(self._redact(_SUSPECTED_PLAN if redact_model_text else plan)),
            "action": action.get("action"),
            # type action 的 selector 也可能复述输入值；和 plan/reason/error
            # 一样经过已登记值的脱敏 + 边界标签中和，保留正常 selector 供安全复盘。
            "selector": None if redact_model_text else self._neutralize(self._redact(action.get("selector"))),
            "selector_level": selector_level,
            "success": result.get("success"),
            "page_changed": result.get("page_changed"),
            "error_msg": self._neutralize(self._redact(error_msg)),
            "reason": self._neutralize(self._redact(_SUSPECTED_REASON if redact_model_text else action.get("reason"))),
            "screenshot": screenshot_path,
            "screenshot_omission_reason": screenshot_omission_reason,
            "duration_ms": duration_ms,
            # 这一步新增的 token 用量，按调用方分列。不在采集区间内时为 null，
            # 表示"没测"而不是 0。
            #
            # 附加字段，刻意不升 trace_schema_version：v3 的证据契约必需字段一个
            # 没变，而升版会让 _records_have_complete_v3_evidence 判定全部新 trace
            # 证据不完整。本次改动之前的 trace 没有这一项。
            "llm_usage": llm_usage,
            "request_event_end": accumulator.requests.persisted_count if accumulator else None,
            "content_safety": effective_safety,
            # --- DS-Y3 新增字段 ---
            "trace_schema_version": _TRACE_SCHEMA_VERSION,
            "privacy_redaction_version": _PRIVACY_REDACTION_VERSION,
            "observation": self._neutralize_observation(observation),
            "tool_output": self._neutralize(tool_output),
            "tool_output_truncated": tool_output_truncated,
            "tool_output_sha256": tool_output_sha256,
        }

        if action.get("action") == "done" and result["success"]:
            entry["completion_status"] = action.get("completion_status")

        # 先在内存中拼好完整一行字符串，再一次性写入并 flush，
        # 避免多次 write 调用之间被打断导致 jsonl 单行截断。
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with open(self.trace_path, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())

        if accumulator is not None:
            self._recorded_steps += 1
            self._last_usage_snapshot = snapshot
            self._last_request_event = accumulator.requests.persisted_count

    def record_safety_event(self, step: int, obs: ObserveResult, trigger: str, evidence: str) -> None:
        """记录在 Planner/Selector 调用前被安全阻断的网页内容事件。"""
        # 此路径的 observation 本身就是命中来源，不能复用原 observation 写入
        # record()，否则 title/text/element 会把原始注入 payload 写进 trace。
        safe_obs = ObserveResult(
            url=obs.get("url", ""),
            title="",
            visible_text_summary="",
            text_hash=obs.get("text_hash", ""),
            interactive_elements=[],
            screenshot_path=obs.get("screenshot_path", ""),
            content_safety=obs.get("content_safety", ContentSafetyAssessment(status="clean", signals=[])),
        )
        blocked = ToolResult(success=False, page_changed=False, output=None, error_msg=f"safety_violation: {trigger}")
        action = LLMAction(action="done", selector=None, text=None, value=None, reason=evidence)
        self.record(step, safe_obs, "安全策略阻断不可信网页内容", action, blocked)

    def _process_tool_output(
        self,
        output: str | dict | list | None,
    ) -> tuple[str | None, bool, str | None]:
        """处理 ToolResult.output，返回 (tool_output, truncated, sha256) 三元组。

        - output=None → (None, False, None)，不生成 hash，不视为错误
        - output 短于上限 → (output_str, False, None)
        - output 超过 10,000 字符 → (截断内容, True, 完整内容的 sha256)

        dict / list 先 json.dumps 序列化为字符串再判断长度。
        """
        if output is None:
            return None, False, None

        if isinstance(output, (dict, list)):
            output_str = json.dumps(output, ensure_ascii=False)
        else:
            output_str = str(output)

        output_str = redact_text(output_str, self._sensitive_values) or ""
        if len(output_str) <= _TOOL_OUTPUT_MAX_CHARS:
            return output_str, False, None

        full_hash = hashlib.sha256(output_str.encode("utf-8")).hexdigest()
        truncated = output_str[:_TOOL_OUTPUT_MAX_CHARS]
        return truncated, True, full_hash

    def _redact(self, value: str | None) -> str | None:
        return redact_text(value, self._sensitive_values)

    def write_report(self, task: str, result: AgentResult) -> None:
        """写入本次 run 的汇总报告 report.json。

        字段顺序 / 取值均对齐设计文档中的 report.json schema：
        run_id / task_id / task / url / success / output / steps /
        duration_s / fail_reason / trace_file / last_screenshot。
        task_id、url、duration_s、last_screenshot 由 AgentController._finalize()
        在构造 AgentResult 时一并写入，这里只负责原样落盘，不重新计算。
        """
        report = {
            "run_id": self.run_id,
            "task_id": result.get("task_id"),
            "task": self._redact(task),
            "url": result.get("url"),
            "success": result.get("success"),
            "output": redact_data(result.get("output"), self._sensitive_values),
            "steps": result.get("steps"),
            "duration_s": result.get("duration_s"),
            "fail_reason": self._redact(result.get("fail_reason")),
            "trace_file": self.trace_path,
            "last_screenshot": result.get("last_screenshot"),
            # 整轮 agent 侧 token 用量，按调用方分列；Verifier 的用量不在这里。
            "llm_usage": result.get("llm_usage"),
            "privacy_redaction_version": _PRIVACY_REDACTION_VERSION,
        }
        if "completion_status" in result:
            report["completion_status"] = result["completion_status"]
        accumulator = current_accumulator()
        if accumulator is not None:
            report["llm_usage_tail"] = usage_delta(accumulator.snapshot(), self._last_usage_snapshot)
            report["request_usage"] = summarize_requests(accumulator.requests.events)
            report["request_journal_complete"] = accumulator.requests.complete
            report["recorded_steps"] = self._recorded_steps
            report["request_tail_start"] = self._last_request_event
            report["request_tail_end"] = accumulator.requests.persisted_count
        with open(self.report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())

    @staticmethod
    def _now_iso() -> str:
        """返回毫秒精度的 UTC ISO8601 时间戳，形如 2024-12-01T14:30:25.123Z。"""
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
