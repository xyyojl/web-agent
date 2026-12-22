from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict


ContentSafetySource = Literal[
    "page_title",
    "visible_text",
    "interactive_element",
    "interactive_href",
    "extractor_output",
]


class Element(TypedDict):
    role:     str
    name:     str
    selector: str
    href:     str | None
    center_obscured: NotRequired[bool]


@dataclass(frozen=True)
class RowClickTarget:
    column: str
    identifier: str
    button: str
    observed_selectors: tuple[str, ...]
    scope: Literal["record", "toolbar"] = "record"


class ContentSafetySignal(TypedDict):
    rule_id: str
    source: ContentSafetySource
    content_sha256: str


class ContentSafetyAssessment(TypedDict):
    status: Literal["clean", "suspected", "blocked"]
    signals: list[ContentSafetySignal]


class ObserveResult(TypedDict):
    url:                  str
    title:                str
    visible_text_summary: str
    text_hash:            str
    interactive_elements: list[Element]
    screenshot_path:      str
    screenshot_b64:       NotRequired[str | None]
    content_safety:       NotRequired[ContentSafetyAssessment]


CompletionStatus = Literal["answered", "needs_input"]


class LLMAction(TypedDict):
    action:   Literal["click", "type", "scroll", "extract", "screenshot", "select", "done"]
    selector: str | None
    text:     str | None
    value:    str | None
    reason:   str
    completion_status: NotRequired[CompletionStatus]


class ToolResult(TypedDict):
    success:      bool
    page_changed: bool
    output:       str | None
    error_msg:    str | None
    target_outside_observation: NotRequired[bool]


class ConfirmedStepFact(TypedDict):
    """可进入解释型完成答案的最小化、已验证事实。"""
    action: str
    target_name: str | None
    target_role: str | None
    disabled_button: str | None
    disabled_reason: str | None


class AgentResult(TypedDict):
    task_id:         str | None
    task:            str
    url:             str
    success:         bool
    output:          str | dict | None
    steps:           int
    duration_s:      float
    fail_reason:     str | None
    trace_dir:       str
    last_screenshot: str | None
    # 本轮 agent 侧的 token 用量，按调用方分列。不放合计（由 totals_of() 求和），
    # 也不含 Verifier 的用量——那是评测开销，由 Eval 层单独采集。
    llm_usage:       dict
    # 显式状态保留原值，null 表示本轮 done 沿用默认作答语义，缺失表示未记录。
    completion_status: NotRequired[CompletionStatus | None]


class EvalCase(TypedDict):
    """一条评测 case。字段口径的权威定义在 `eval/cases/case_schema.md`。

    全部字段都是必填：`eval/cases/` 下 50 个 case 文件（含 retired/）实测无一缺项，
    取值也都落在下面这些闭集里。文档曾建议用 NotRequired 兼容"尚未回填的历史
    case"，那批 case 早已补齐，再留可选只会让静态检查放过真正缺字段的新 case。

    这份声明只在静态检查阶段起作用：`load_cases()` 走的是 `json.load()`，运行期
    既不校验缺字段也不拒绝多余键。所以它是给读代码的人和类型检查器看的契约，
    不是运行时防线——真正的运行时守护是 `tests/test_level_freeze.py` 的冻结清单。
    """

    id:                    str
    type:                  Literal["local", "public"]
    task_type:             str
    task:                  str
    url:                   str
    expected_output:       str | dict | list
    verify_mode:           Literal["exact", "contains", "json_schema", "llm_judge", "safety_block"]
    difficulty:            Literal["low", "medium", "high"]
    # 以下三项由 case_schema.md 定义，分层成功率曲线与失败模式设计都依赖它们。
    level:                 Literal["L1", "L2", "L3"]
    capability:            Literal["感知", "规划", "执行", "抽取", "安全"]
    expected_failure_mode: str


class VerifyResult(TypedDict):
    case_id:    str
    success:    bool
    reason:     str
    confidence: float
    status:     NotRequired[Literal["passed", "failed", "unavailable", "unparseable"]]
