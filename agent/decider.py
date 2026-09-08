"""每一步「怎么把观察结果变成一个动作」的两种实现，供消融实验做 A/B。

- `SplitDecider`（默认）：现有行为——先调 WebPlanner 拿一段自然语言计划，
  再调 ActionSelector 把计划转成结构化动作。每步两次 LLM 调用，两次都完整
  携带 history 与 observation。
- `MergedDecider`：合并成一次调用，plan 作为工具的必填参数一并返回。

AgentController 只认 `decide()` 这一个方法，主循环里没有分支——分臂是构造期
的选择，由 `AgentConfig.planning_mode` 决定。这样既让热路径保持无条件，也让
消融的分臂可以表达成纯粹的 config 覆盖（见 eval/run_ablation.py 的 AblationArm）。

这里从 action_selector / planner 导入了几个私有函数（`_format_observation` /
`_extract_tool_use` / `_build_llm_action` / `_contains_selector_syntax`）：两臂必须
在动作语义、观察结果渲染、plan 合法性判据上同源，各写一份的话，日后单边修改会让
消融测到实现差异而不是调用次数差异。
"""

import logging
from typing import Protocol, cast

from anthropic.types import Message, MessageParam, ToolChoiceAnyParam, ToolParam

from agent.action_selector import (
    ActionSelector,
    _build_llm_action,
    _extract_tool_use,
    _format_observation,
)
from agent.config import AgentConfig
from agent.llm_client import LLMClient, LLMEmptyResponse, LLMOutputRetry
from agent.llm_usage import CALLER_MERGED_DECIDER
from agent.planner import WebPlanner, _contains_selector_syntax
from agent.prompts import (
    MERGED_PLAN_SELECT_SYSTEM,
    MERGED_PLAN_SELECT_TOOLS,
    PLANNER_USER_TMPL,
)
from agent.types import LLMAction, ObserveResult
from agent.vision import build_vision_user_content

logger = logging.getLogger(__name__)

PLANNING_MODES = ("split", "merged")

# 取拆分臂两次调用之和（1024 + 1024），使两臂每步的输出预算相同。沿用单次的 1024
# 会让合并臂在一半预算里同时产出 plan 与 tool_use，触顶截断将被记成解析失败。
MERGED_MAX_TOKENS = 2048


class Decider(Protocol):
    """把一步的观察结果变成 (plan, action)。"""

    async def decide(
        self, task: str, obs: ObserveResult, history: list[dict],
    ) -> tuple[str, LLMAction]:
        ...


class SplitDecider:
    """拆分实现：Planner 与 ActionSelector 各一次调用。

    默认路径，行为与引入本模块之前逐字一致；`tests/test_decider.py` 用请求负载的
    字节比对守住这一点。
    """

    def __init__(self, config: AgentConfig) -> None:
        self.planner = WebPlanner(config)
        self.selector = ActionSelector(config)

    async def decide(
        self, task: str, obs: ObserveResult, history: list[dict],
    ) -> tuple[str, LLMAction]:
        plan = await self.planner.plan(task, obs, history)
        action = await self.selector.select(plan, obs, history)
        return plan, action


class MergedDecider:
    """合并实现：一次 Tool Calling 同时产出 plan 与 action。

    user 消息不引入新文案：模板用 Planner 的 `PLANNER_USER_TMPL`，观察结果用
    ActionSelector 的 `_format_observation`。取后者是因为合并调用必须填 selector
    参数——**这是一处伴随差异**：拆分版的 Planner 刻意看不见 selector（降低 plan
    里混入定位语法的概率），合并版没有这道防线，消融报告须声明。
    """

    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self._llm = LLMClient(config)

    async def decide(
        self, task: str, obs: ObserveResult, history: list[dict],
    ) -> tuple[str, LLMAction]:
        user_content = build_vision_user_content(
            obs, PLANNER_USER_TMPL.format(task=task, observation=_format_observation(obs))
        )
        messages: list[MessageParam] = cast(
            "list[MessageParam]", [*history, {"role": "user", "content": user_content}]
        )
        tools: list[ToolParam] = cast("list[ToolParam]", MERGED_PLAN_SELECT_TOOLS)
        tool_choice: ToolChoiceAnyParam = {"type": "any"}

        def _parse(message: Message) -> tuple[str, LLMAction]:
            tool_use = _extract_tool_use(message)
            if tool_use is None:
                raise LLMEmptyResponse("response.content 为空或未找到 tool_use block")
            try:
                action = _build_llm_action(tool_use)
            except (ValueError, TypeError, KeyError) as exc:
                raise LLMOutputRetry(f"tool_use 解析失败: {exc}") from exc

            raw_input = tool_use.input
            plan = raw_input.get("plan") if isinstance(raw_input, dict) else None
            # 判据与 WebPlanner._parse_plan 保持一致：空 plan 视为本次输出不可用。
            if not isinstance(plan, str) or not plan.strip():
                raise LLMOutputRetry("合并调用返回了空的 plan 文本")
            plan = plan.strip()
            if _contains_selector_syntax(plan):
                # 与 Planner 一样只记 warning、不拦截。合并臂看得见 selector，
                # 这条日志因此是个可观测信号：它显著变多即说明那道防线起过作用。
                logger.warning(
                    "MergedDecider 输出的 plan 疑似包含 selector 语法: %s", plan,
                )
            return plan, action

        return await self._llm.call_with_retry(
            caller_name=CALLER_MERGED_DECIDER,
            parse_response=_parse,
            model=self.config.model,
            max_tokens=MERGED_MAX_TOKENS,
            system=MERGED_PLAN_SELECT_SYSTEM,
            tools=tools,
            tool_choice=tool_choice,
            messages=messages,
        )


def build_decider(config: AgentConfig) -> Decider:
    """按 config.planning_mode 构造 decider；取值非法时立刻报错。

    不静默回退到 split：拼错的模式名会让两臂跑出相同配置，而对比表照样渲染出
    一堆 0 差异。
    """
    mode = config.planning_mode
    if mode not in PLANNING_MODES:
        raise ValueError(
            f"planning_mode 取值非法: {mode!r}，可选值为 {PLANNING_MODES}"
        )
    return MergedDecider(config) if mode == "merged" else SplitDecider(config)
