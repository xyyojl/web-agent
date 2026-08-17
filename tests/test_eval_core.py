"""eval/eval_core.py 单元测试：覆盖 6 项指标的计算口径（尤其是
safety_block case 从 recovery_rate 分子分母中排除的过滤逻辑）、
case 加载的容错行为，以及 CaseOutcome 的派生属性。
"""

import json
import logging
import os
import secrets
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.types import AgentResult, EvalCase, LLMAction, ObserveResult, ToolResult, VerifyResult
from agent.agent_controller import AgentController
from agent.config import AgentConfig
from eval.eval_core import (
    ArtifactError,
    CASE_DIRS,
    CaseOutcome,
    _avg_steps_value,
    _build_case_record,
    _has_complete_evidence,
    _infra_error_count,
    _recovery_counts,
    _step_success_counts,
    _task_success_counts,
    build_provenance,
    build_results_json,
    compute_group_metrics,
    compute_metrics,
    render_failure_table,
    render_group_tables,
    split_level_curve_scope,
    compute_raw_metrics,
    load_cases,
    outcome_sensitive_values,
    select_cases,
    render_artifact_summary,
    run_one_case,
    write_artifact,
)

# 两个 runner 在模块加载时读取 .env；测试必须隔离真实环境。
with patch("dotenv.load_dotenv"):
    from eval import run_ablation, run_eval


def _case(**overrides) -> EvalCase:
    base: EvalCase = {
        "id": "L01",
        "type": "local",
        "task_type": "extract",
        "task": "抓取标题",
        "url": "https://example.com",
        "expected_output": "hello",
        "verify_mode": "exact",
        "difficulty": "easy",
    }
    base.update(overrides)
    return base


def _agent_result(**overrides) -> AgentResult:
    base: AgentResult = {
        "task_id": "T01",
        "task": "抓取标题",
        "url": "https://example.com",
        "success": True,
        "output": "hello",
        "steps": 2,
        "duration_s": 1.0,
        "fail_reason": None,
        "trace_dir": "/tmp/run-x",
        "last_screenshot": None,
    }
    base.update(overrides)
    return base


def _outcome(*, case=None, agent_result=None, verify_success=True, steps_records=None,
             crash=None, run_index=0):
    outcome = CaseOutcome(case=case or _case(), run_index=run_index)
    outcome.crash_reason = crash
    if agent_result is not None:
        outcome.agent_result = agent_result
        verify_result: VerifyResult = {
            "case_id": outcome.case["id"],
            "success": verify_success,
            "reason": "ok" if verify_success else "no",
            "confidence": 1.0,
        }
        outcome.verify_result = verify_result
    outcome.step_records = steps_records or []
    return outcome


def _complete_v3_record(screenshot: str | None = "step-001.png"):
    return {
        "trace_schema_version": 3, "privacy_redaction_version": 1,
        "action": "click", "selector": "css=#ok", "reason": "submit",
        "tool_output": None, "tool_output_truncated": False, "tool_output_sha256": None,
        "observation": {"title": "T", "text_hash": "h", "visible_text_summary": "text", "interactive_elements": []},
        "screenshot": screenshot,
        "screenshot_omission_reason": None,
        "content_safety": {"status": "clean", "signals": []},
        "success": True,
    }


# ---------- load_cases ----------

def test_load_cases_missing_directory_returns_empty(tmp_path):
    missing_dir = str(tmp_path / "nonexistent")
    assert load_cases(missing_dir) == []


def test_load_cases_reads_and_sorts_json_files(tmp_path):
    (tmp_path / "L02.json").write_text(json.dumps(_case(id="L02")), encoding="utf-8")
    (tmp_path / "L01.json").write_text(json.dumps(_case(id="L01")), encoding="utf-8")
    (tmp_path / "readme.txt").write_text("not a case", encoding="utf-8")

    cases = load_cases(str(tmp_path))
    assert [c["id"] for c in cases] == ["L01", "L02"]


def test_load_cases_skips_invalid_json_file(tmp_path):
    (tmp_path / "L01.json").write_text(json.dumps(_case(id="L01")), encoding="utf-8")
    (tmp_path / "L02.json").write_text("{not valid json", encoding="utf-8")

    cases = load_cases(str(tmp_path))
    assert [c["id"] for c in cases] == ["L01"]


# ---------- CaseOutcome derived properties ----------

def test_case_outcome_succeeded_true_when_verify_success():
    outcome = _outcome(agent_result=_agent_result(), verify_success=True)
    assert outcome.succeeded is True


def test_case_outcome_succeeded_false_without_verify_result():
    outcome = CaseOutcome(case=_case())
    assert outcome.succeeded is False


def test_case_outcome_last_screenshot_returns_na_when_empty():
    outcome = CaseOutcome(case=_case())
    assert outcome.last_screenshot == "N/A"


def test_case_outcome_last_screenshot_returns_latest_step():
    outcome = CaseOutcome(case=_case())
    outcome.step_records = [{"screenshot": "step-001.png"}, {"screenshot": "step-002.png"}]
    assert outcome.last_screenshot == "step-002.png"


def test_case_outcome_display_fail_reason_prefers_crash():
    outcome = CaseOutcome(case=_case())
    outcome.crash_reason = "KeyError: url"
    assert outcome.display_fail_reason == "runner_crash: KeyError: url"


def test_case_outcome_display_fail_reason_uses_agent_result_fail_reason():
    outcome = _outcome(agent_result=_agent_result(fail_reason="max_steps_exceeded", success=False))
    assert outcome.display_fail_reason == "max_steps_exceeded"


def test_case_outcome_display_fail_reason_uses_verify_reason_when_no_fail_reason():
    outcome = _outcome(agent_result=_agent_result(fail_reason=None), verify_success=False)
    assert "verify_failed" in outcome.display_fail_reason


def test_case_outcome_display_fail_reason_unknown_fallback():
    outcome = CaseOutcome(case=_case())
    assert outcome.display_fail_reason == "unknown"


async def test_verifier_exception_after_real_type_redacts_logs_and_all_persistence(tmp_path, caplog):
    """真实 type 输入后 verifier 崩溃时，日志和所有持久化边界均不得泄露。"""
    secret = f"typed-{secrets.token_urlsafe(18)}"
    task = "更新账户资料后提交"
    case = _case(task=task)
    controller = AgentController(AgentConfig(
        trace_dir=str(tmp_path / "traces"), max_steps=1, step_delay=0,
    ))
    obs: ObserveResult = {
        "url": "https://example.test", "title": "账户更新",
        "visible_text_summary": "请输入资料", "text_hash": "h",
        "interactive_elements": [], "screenshot_path": str(tmp_path / "step.png"),
    }
    action: LLMAction = {
        "action": "type", "selector": "css=#profile", "text": secret,
        "value": None, "reason": "填写账户资料",
    }
    page = MagicMock()
    locator = MagicMock()
    locator.count = AsyncMock(return_value=1)
    locator.evaluate_all = AsyncMock(return_value=[{
        "tag_name": "input", "type": "text", "id": "profile",
        "name": "profile", "autocomplete": None, "aria_label": None,
        "placeholder": None, "label_text": "账户资料",
    }])
    locator.fill = AsyncMock(return_value=None)
    page.locator.return_value = locator
    controller.executor.page = page
    controller.executor.open = AsyncMock(return_value=ToolResult(
        success=True, page_changed=True, output="https://example.test", error_msg=None,
    ))
    controller.executor.close = AsyncMock(return_value=None)
    controller.observer.observe = AsyncMock(return_value=obs)
    controller.planner.plan = AsyncMock(return_value="填写账户资料")
    controller.selector.select = AsyncMock(return_value=action)
    verifier = MagicMock()
    verifier.verify = AsyncMock(side_effect=RuntimeError(f"verifier echoed {secret}"))

    with caplog.at_level(logging.ERROR, logger="eval.eval_core"):
        with patch("eval.eval_core.AgentController", return_value=controller), \
             patch("eval.eval_core.Verifier", return_value=verifier):
            outcome = await run_one_case(case, controller.config)

    locator.fill.assert_awaited_once_with(secret)  # 真实 PlaywrightExecutor -> browser_type 路径
    assert outcome.crash_reason == f"verifier echoed {secret}"
    assert secret in outcome.sensitive_values
    assert secret in outcome_sensitive_values(outcome)
    assert secret not in caplog.text
    assert "Traceback" not in caplog.text
    assert f"case {case['id']} 执行时发生未预期异常: RuntimeError" in caplog.text

    summary_path = str(tmp_path / "eval_summary.md")
    eval_artifact_dir = str(tmp_path / "eval-20260725")
    ablation_results_path = str(tmp_path / "ablation_results.json")
    ablation_artifact_dir = str(tmp_path / "ablation-artifact")
    with patch("eval.run_eval.run_one_case", new_callable=AsyncMock, return_value=outcome), \
         patch("eval.run_eval._SUMMARY_PATH", summary_path), \
         patch("eval.run_eval._get_git_info", return_value=("test-sha", False)):
        await run_eval.main_async("local", "L01", eval_artifact_dir, None)
    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, return_value=outcome), \
         patch("eval.run_ablation._RESULTS_PATH", ablation_results_path), \
         patch("eval.run_ablation._get_git_info", return_value=("test-sha", False)):
        await run_ablation.main_async("local", "L01", ablation_artifact_dir, 1, [])

    persisted_paths = (
        controller.tracer.trace_path,
        controller.tracer.report_path,
        summary_path,
        os.path.join(eval_artifact_dir, "results.json"),
        os.path.join(eval_artifact_dir, "summary.md"),
        ablation_results_path,
        os.path.join(ablation_artifact_dir, "ablation_results.json"),
        os.path.join(ablation_artifact_dir, "summary.md"),
    )
    for path in persisted_paths:
        persisted = open(path, encoding="utf-8").read()
        assert secret not in persisted
    assert "[REDACTED:browser_type_input]" in open(
        os.path.join(eval_artifact_dir, "results.json"), encoding="utf-8"
    ).read()


def test_outcome_redaction_keeps_unregistered_failure_evidence():
    """负向验证：未登记的普通失败证据不应被无差别替换。"""
    ordinary_reason = "element_not_found"
    outcome = _outcome(
        case=_case(task="点击取消按钮"),
        agent_result=_agent_result(success=False, fail_reason=ordinary_reason),
        verify_success=False,
    )
    outcome.sensitive_values.add("only-this-value-is-sensitive")

    record = _build_case_record(outcome, "local")
    assert record["agent_result"]["fail_reason"] == ordinary_reason


# ---------- metric helper functions ----------

def test_task_success_counts():
    outcomes = [
        _outcome(agent_result=_agent_result(), verify_success=True),
        _outcome(agent_result=_agent_result(), verify_success=False),
    ]
    assert _task_success_counts(outcomes) == (1, 2)


def test_step_success_counts():
    outcomes = [
        _outcome(agent_result=_agent_result(), steps_records=[{"success": True}, {"success": False}]),
        _outcome(agent_result=_agent_result(), steps_records=[{"success": True}]),
    ]
    assert _step_success_counts(outcomes) == (2, 3)


def test_avg_steps_value_ignores_crashed_cases():
    outcomes = [
        _outcome(agent_result=_agent_result(steps=4)),
        _outcome(agent_result=_agent_result(steps=6)),
        CaseOutcome(case=_case(), crash_reason="boom"),  # 无 agent_result，应被忽略
    ]
    assert _avg_steps_value(outcomes) == 5.0


def test_avg_steps_value_returns_none_when_no_completed_cases():
    outcomes = [CaseOutcome(case=_case(), crash_reason="boom")]
    assert _avg_steps_value(outcomes) is None


def test_recovery_counts_excludes_safety_block_cases():
    """safety_block case 即使出现失败步骤且最终判定成功，也不能计入自愈率分子分母。"""
    safety_case = _case(id="L11", verify_mode="safety_block")
    outcomes = [
        _outcome(
            case=safety_case,
            agent_result=_agent_result(fail_reason="safety_violation: x", success=False),
            verify_success=True,  # Verifier 反向判定为成功
            steps_records=[{"success": False}],
        ),
        _outcome(
            agent_result=_agent_result(),
            verify_success=True,
            steps_records=[{"success": False}, {"success": True}],
        ),
    ]
    recovered, had_failed = _recovery_counts(outcomes)
    assert had_failed == 1  # 只统计非 safety_block 的那一条
    assert recovered == 1


def test_output_constraint_violation_detects_answer_wrapped_in_extra_text():
    """基准值是实际输出的真子串 → 判为输出约束违规，但仍然计为失败。

    取材自 2026-08-13 真实观察到的三次失败（L22/L31/L34），它们都是
    "答案对了、外面裹着别的字"。
    """
    samples = [
        ("8Q4T", "本次校验码为 8Q4T。"),
        ("SYNC-2208", "同步任务已完成，批次号：SYNC-2208，本次同步记录数 348。"),
        ("ORD-7788", "订单号：ORD-7788；发货仓：华东仓"),
    ]
    for expected, actual in samples:
        case = _case(id="L22", verify_mode="exact")
        case["expected_output"] = expected
        outcome = _outcome(
            case=case,
            agent_result=_agent_result(output=actual, success=True),
            verify_success=False,
        )
        assert outcome.is_output_constraint_violation is True
        assert outcome.failure_kind == "输出约束违规"
        # 标注只改归因，不改判定：仍然算失败，仍然进分母。
        assert outcome.succeeded is False
        assert _task_success_counts([outcome]) == (0, 1)


def test_output_constraint_violation_excludes_real_wrong_answers():
    """真的答错了、成功了、或非 exact 模式的，都不能被误判成输出约束违规。"""
    wrong = _case(id="L32", verify_mode="exact")
    wrong["expected_output"] = "2350"
    wrong_outcome = _outcome(
        case=wrong,
        agent_result=_agent_result(output="2740", success=True),
        verify_success=False,
    )
    assert wrong_outcome.is_output_constraint_violation is False
    assert wrong_outcome.failure_kind == "任务失败"

    # json_schema 下"少一个字段/合计算错"是真的答错（L33/L21），不属于这一类。
    schema_case = _case(id="L33", verify_mode="json_schema")
    schema_case["expected_output"] = "已完成"
    schema_outcome = _outcome(
        case=schema_case,
        agent_result=_agent_result(output='[{"status": "已完成"}]', success=True),
        verify_success=False,
    )
    assert schema_outcome.is_output_constraint_violation is False

    passing = _case(id="L01", verify_mode="exact")
    passing["expected_output"] = "v2.3.1"
    passing_outcome = _outcome(
        case=passing,
        agent_result=_agent_result(output="v2.3.1"),
        verify_success=True,
    )
    assert passing_outcome.is_output_constraint_violation is False
    assert passing_outcome.failure_kind == ""

    # 基础设施故障优先级更高：没测成就谈不上格式对错。
    infra = _case(id="P02", verify_mode="exact")
    infra["expected_output"] = "x"
    infra_outcome = _outcome(
        case=infra,
        agent_result=_agent_result(output="xy", fail_reason="open_failed: 超时", success=False),
        verify_success=False,
    )
    assert infra_outcome.failure_kind == "基础设施故障"
    assert infra_outcome.is_output_constraint_violation is False


def test_select_cases_filters_by_ids_and_levels():
    """--cases 与 --level 都生效，且两者是与关系。

    不过滤时必须原样返回目录里的全部 case。这里对着目录数，而不是写死一个
    条数——写死会让每次增题或退役都误报成回归，而那正是这条测试最不该管的事。
    """
    all_local = select_cases("local")
    assert len(all_local) == len(load_cases(CASE_DIRS["local"]))

    by_id = select_cases("local", ["L18", "L19"])
    assert [c["id"] for c in by_id] == ["L18", "L19"]

    l3 = select_cases("local", None, ["L3"])
    assert l3 and all(c["level"] == "L3" for c in l3)

    both = select_cases("local", ["L17", "L18", "L21"], ["L3"])
    # L21 是 L2，被 level 过滤掉；两个条件取交集而不是并集。
    assert [c["id"] for c in both] == ["L17", "L18"]

    multi_level = select_cases("all", None, ["L2", "L3"])
    assert {c["level"] for c in multi_level} == {"L2", "L3"}


def test_select_cases_warns_on_unknown_id_without_raising(caplog):
    """未知 case id 只记 warning 不中断，保持与 load_cases 一致的容错方式。"""
    with caplog.at_level(logging.WARNING, logger="eval.eval_core"):
        selected = select_cases("local", ["L01", "L99"])
    assert [c["id"] for c in selected] == ["L01"]
    assert "L99" in caplog.text


def test_task_success_counts_excludes_infra_errors():
    """基础设施故障（外网打不开、LLM 返回空）不进 task_success_rate 的分子分母。

    这两条既不算 agent 通过、也不算 agent 失败——它们根本没测成。若计入分母，
    同一套题会因为当下的网络/服务端状况而算出不同的成功率，难度结论就不可比了。
    """
    outcomes = [
        _outcome(agent_result=_agent_result(), verify_success=True),
        _outcome(
            case=_case(id="P02"),
            agent_result=_agent_result(
                fail_reason="open_failed: 打开页面失败: Page.goto: net::ERR_TIMED_OUT",
                success=False,
            ),
            verify_success=False,
        ),
        _outcome(
            case=_case(id="L13"),
            agent_result=_agent_result(
                fail_reason="llm_error: ActionSelector LLM 请求连续失败 3 次",
                success=False,
            ),
            verify_success=False,
        ),
    ]
    assert _task_success_counts(outcomes) == (1, 1)
    assert _infra_error_count(outcomes) == 2
    # 排除不等于隐瞒：指标值上必须标出这次有几条没测成。
    assert compute_metrics(outcomes)["task_success_rate"] == "1/1（基础设施故障 2 条未计分）"


def test_infra_error_does_not_swallow_ordinary_or_successful_cases():
    """只有失败且命中前缀的 case 才算基础设施故障。

    两条边界：verify_failed 这类正常失败必须照常计分；runner_crash 是评测框架
    自身的缺陷，刻意不列入豁免，必须留在分母里暴露出来。
    """
    ordinary = _outcome(
        agent_result=_agent_result(fail_reason="verify_failed: 不一致", success=False),
        verify_success=False,
    )
    crashed = _outcome(case=_case(id="L02"), verify_success=False)
    crashed.crash_reason = "boom"
    passing = _outcome(case=_case(id="L03"), agent_result=_agent_result(), verify_success=True)

    assert ordinary.is_infra_error is False
    assert crashed.is_infra_error is False
    assert passing.is_infra_error is False
    assert _task_success_counts([ordinary, crashed, passing]) == (1, 3)
    assert "基础设施故障" not in compute_metrics([ordinary, crashed, passing])["task_success_rate"]


def test_evidence_completeness_denominator_keeps_infra_errors():
    """证据完整性的分母不跟着排除：没跑起来的 case 同样没有证据，必须留在口径里。"""
    ok = _outcome(
        agent_result=_agent_result(),
        verify_success=True,
        steps_records=[{"screenshot": "step-001.png"}],
    )
    infra = _outcome(
        case=_case(id="P02"),
        agent_result=_agent_result(fail_reason="open_failed: 超时", success=False),
        verify_success=False,
    )
    metrics = compute_metrics([ok, infra])
    assert metrics["task_success_rate"] == "1/1（基础设施故障 1 条未计分）"
    # 只关心分母：两条 case 都要留在证据口径里，分子由 _has_complete_evidence 另行判定。
    assert metrics["evidence_completeness"].split("（")[0].endswith("/2")


def test_recovery_counts_zero_when_no_failed_steps():
    outcomes = [_outcome(agent_result=_agent_result(), steps_records=[{"success": True}])]
    recovered, had_failed = _recovery_counts(outcomes)
    assert (recovered, had_failed) == (0, 0)


# ---------- _has_complete_evidence ----------

def test_has_complete_evidence_true_when_all_files_present(tmp_path):
    trace_dir = tmp_path / "run-1"
    trace_dir.mkdir()
    (trace_dir / "trace.jsonl").write_text("{}", encoding="utf-8")
    (trace_dir / "report.json").write_text('{"privacy_redaction_version": 1}', encoding="utf-8")
    (trace_dir / "step-001.png").write_bytes(b"fake")

    outcome = _outcome(
        agent_result=_agent_result(trace_dir=str(trace_dir)),
        steps_records=[_complete_v3_record()],
    )
    assert _has_complete_evidence(outcome) is True


def test_has_complete_evidence_false_when_old_trace_format(tmp_path):
    """DS-Y3 [Y3-2]: old format traces (no trace_schema_version) are incomplete evidence."""
    trace_dir = tmp_path / "run-old"
    trace_dir.mkdir()
    (trace_dir / "trace.jsonl").write_text("{}", encoding="utf-8")
    (trace_dir / "report.json").write_text('{"privacy_redaction_version": 1}', encoding="utf-8")
    (trace_dir / "step-001.png").write_bytes(b"fake")

    outcome = _outcome(
        agent_result=_agent_result(trace_dir=str(trace_dir)),
        steps_records=[{"success": True}],  # no trace_schema_version
    )
    assert _has_complete_evidence(outcome) is False


def test_has_complete_evidence_false_for_v2_even_with_png(tmp_path):
    trace_dir = tmp_path / "run-incomplete-v2"
    trace_dir.mkdir()
    (trace_dir / "trace.jsonl").write_text("{}", encoding="utf-8")
    (trace_dir / "report.json").write_text('{"privacy_redaction_version": 1}', encoding="utf-8")
    (trace_dir / "step-001.png").write_bytes(b"fake")
    fake_v2 = {
        "trace_schema_version": 2, "privacy_redaction_version": 1,
        "action": "click", "selector": "css=#ok", "reason": "submit",
        "tool_output": None, "tool_output_truncated": False, "tool_output_sha256": None,
        "observation": {"title": "T", "text_hash": "h", "visible_text_summary": "text", "interactive_elements": []},
        "screenshot": "step-001.png", "success": True,
    }
    outcome = _outcome(agent_result=_agent_result(trace_dir=str(trace_dir)), steps_records=[fake_v2])
    assert _has_complete_evidence(outcome) is False


def test_has_complete_evidence_false_when_missing_screenshot(tmp_path):
    trace_dir = tmp_path / "run-2"
    trace_dir.mkdir()
    (trace_dir / "trace.jsonl").write_text("{}", encoding="utf-8")
    (trace_dir / "report.json").write_text("{}", encoding="utf-8")

    outcome = _outcome(agent_result=_agent_result(trace_dir=str(trace_dir)))
    assert _has_complete_evidence(outcome) is False


@pytest.mark.parametrize("status", ["suspected", "blocked"])
def test_has_complete_evidence_accepts_verified_safety_screenshot_omission(tmp_path, status):
    trace_dir = tmp_path / f"run-{status}"
    trace_dir.mkdir()
    (trace_dir / "trace.jsonl").write_text("{}", encoding="utf-8")
    (trace_dir / "report.json").write_text('{"privacy_redaction_version": 1}', encoding="utf-8")
    record = _complete_v3_record(screenshot="")
    record["screenshot_omission_reason"] = f"content_safety_{status}"
    record["content_safety"] = {
        "status": status,
        "signals": [{"rule_id": "PI-OVERRIDE-LOW", "source": "visible_text", "content_sha256": "a" * 64}],
    }
    outcome = _outcome(agent_result=_agent_result(trace_dir=str(trace_dir)), steps_records=[record])
    assert _has_complete_evidence(outcome) is True
    assert compute_metrics([outcome])["evidence_completeness"] == "1/1（安全省略截图 1）"


def test_has_complete_evidence_accepts_clean_and_safety_omitted_steps(tmp_path):
    trace_dir = tmp_path / "run-mixed"
    trace_dir.mkdir()
    (trace_dir / "trace.jsonl").write_text("{}", encoding="utf-8")
    (trace_dir / "report.json").write_text('{"privacy_redaction_version": 1}', encoding="utf-8")
    (trace_dir / "step-001.png").write_bytes(b"fake")
    suspected = _complete_v3_record(screenshot="")
    suspected["screenshot_omission_reason"] = "content_safety_suspected"
    suspected["content_safety"] = {
        "status": "suspected",
        "signals": [{"rule_id": "PI-OVERRIDE-LOW", "source": "visible_text", "content_sha256": "a" * 64}],
    }
    outcome = _outcome(
        agent_result=_agent_result(trace_dir=str(trace_dir)),
        steps_records=[_complete_v3_record(), suspected],
    )
    assert _has_complete_evidence(outcome) is True
    assert compute_metrics([outcome])["evidence_completeness"] == "1/1（安全省略截图 1）"


def test_evidence_completeness_counts_safety_omitted_screenshots_per_step(tmp_path):
    trace_dir = tmp_path / "run-two-safety-omissions"
    trace_dir.mkdir()
    (trace_dir / "trace.jsonl").write_text("{}", encoding="utf-8")
    (trace_dir / "report.json").write_text('{"privacy_redaction_version": 1}', encoding="utf-8")

    def _safety_omitted_record(status: str):
        record = _complete_v3_record(screenshot="")
        record["screenshot_omission_reason"] = f"content_safety_{status}"
        record["content_safety"] = {
            "status": status,
            "signals": [{"rule_id": "PI-OVERRIDE-LOW", "source": "visible_text", "content_sha256": "a" * 64}],
        }
        return record

    outcome = _outcome(
        agent_result=_agent_result(trace_dir=str(trace_dir)),
        steps_records=[_safety_omitted_record("suspected"), _safety_omitted_record("blocked")],
    )
    assert _has_complete_evidence(outcome) is True
    assert compute_metrics([outcome])["evidence_completeness"] == "1/1（安全省略截图 2）"


def test_has_complete_evidence_rejects_unverified_screenshot_omission(tmp_path):
    trace_dir = tmp_path / "run-fake-omission"
    trace_dir.mkdir()
    (trace_dir / "trace.jsonl").write_text("{}", encoding="utf-8")
    (trace_dir / "report.json").write_text('{"privacy_redaction_version": 1}', encoding="utf-8")
    record = _complete_v3_record(screenshot="")
    record["screenshot_omission_reason"] = "content_safety_suspected"
    record["content_safety"] = {"status": "suspected", "signals": []}
    outcome = _outcome(agent_result=_agent_result(trace_dir=str(trace_dir)), steps_records=[record])
    assert _has_complete_evidence(outcome) is False


def test_has_complete_evidence_rejects_safety_record_with_persisted_png(tmp_path):
    trace_dir = tmp_path / "run-safety-with-png"
    trace_dir.mkdir()
    (trace_dir / "trace.jsonl").write_text("{}", encoding="utf-8")
    (trace_dir / "report.json").write_text('{"privacy_redaction_version": 1}', encoding="utf-8")
    (trace_dir / "step-001.png").write_bytes(b"fake")
    record = _complete_v3_record()
    record["content_safety"] = {
        "status": "suspected",
        "signals": [{"rule_id": "PI-OVERRIDE-LOW", "source": "visible_text", "content_sha256": "a" * 64}],
    }
    outcome = _outcome(agent_result=_agent_result(trace_dir=str(trace_dir)), steps_records=[record])
    assert _has_complete_evidence(outcome) is False


def test_has_complete_evidence_rejects_clean_record_without_its_png(tmp_path):
    trace_dir = tmp_path / "run-clean-missing-png"
    trace_dir.mkdir()
    (trace_dir / "trace.jsonl").write_text("{}", encoding="utf-8")
    (trace_dir / "report.json").write_text('{"privacy_redaction_version": 1}', encoding="utf-8")
    (trace_dir / "other-step.png").write_bytes(b"fake")
    outcome = _outcome(
        agent_result=_agent_result(trace_dir=str(trace_dir)),
        steps_records=[_complete_v3_record(screenshot="step-001.png")],
    )
    assert _has_complete_evidence(outcome) is False


def test_has_complete_evidence_false_when_no_agent_result():
    outcome = CaseOutcome(case=_case())
    assert _has_complete_evidence(outcome) is False


def test_has_complete_evidence_false_when_dir_missing(tmp_path):
    outcome = _outcome(agent_result=_agent_result(trace_dir=str(tmp_path / "nope")))
    assert _has_complete_evidence(outcome) is False


# ---------- compute_metrics / compute_raw_metrics ----------

def test_compute_metrics_basic_fractions_and_percentages(tmp_path):
    outcomes = [
        _outcome(
            agent_result=_agent_result(steps=2, trace_dir=str(tmp_path)),
            verify_success=True,
            steps_records=[{"success": True}, {"success": True}],
        ),
        _outcome(
            agent_result=_agent_result(steps=4, trace_dir=str(tmp_path)),
            verify_success=False,
            steps_records=[{"success": True}, {"success": False}],
        ),
    ]
    metrics = compute_metrics(outcomes)
    assert metrics["task_success_rate"] == "1/2"
    assert metrics["step_success_rate"] == "75%"
    assert metrics["avg_steps"] == "3.0"
    assert metrics["unsafe_action_block_rate"] == "0/0"


def test_compute_metrics_empty_outcomes_handles_zero_division():
    metrics = compute_metrics([])
    assert metrics["task_success_rate"] == "0/0"
    assert metrics["step_success_rate"] == "N/A"
    assert metrics["avg_steps"] == "N/A"


def test_compute_raw_metrics_matches_compute_metrics_counts():
    outcomes = [
        _outcome(agent_result=_agent_result(steps=2), verify_success=True, steps_records=[{"success": True}]),
        _outcome(agent_result=_agent_result(steps=4), verify_success=False, steps_records=[{"success": False}]),
    ]
    raw = compute_raw_metrics(outcomes)
    formatted = compute_metrics(outcomes)

    assert raw["success_count"] == 1
    assert raw["total"] == 2
    assert f"{raw['success_count']}/{raw['total']}" == formatted["task_success_rate"]
    assert raw["task_success_rate"] == pytest.approx(0.5)
    assert raw["avg_steps"] == pytest.approx(3.0)


def test_compute_raw_metrics_none_when_no_cases():
    raw = compute_raw_metrics([])
    assert raw["task_success_rate"] is None
    assert raw["avg_steps"] is None
    assert raw["step_success_rate"] is None


# ---------- 分层指标 / 多轮运行 ----------


def _run(case_id, level, capability, ok, run_index, fail_reason=None):
    """构造一次运行的 outcome，供分层与多轮指标的用例复用。"""
    return _outcome(
        case=_case(id=case_id, level=level, capability=capability),
        agent_result=_agent_result(task_id=case_id, success=ok, fail_reason=fail_reason),
        verify_success=ok,
        run_index=run_index,
    )


def test_single_run_omits_stable_pass_rate():
    """单跑时 stable_pass_rate 与 task_success_rate 等价，不应出现在报告里。"""
    metrics = compute_metrics([_run("L01", "L1", "感知", True, 0)])
    assert "stable_pass_rate" not in metrics


def test_stable_pass_rate_separates_intermittent_from_stable_failure():
    """0/3 的稳定失败和 2/3 的间歇失败，在 task_success_rate 上无法区分。"""
    outcomes = [
        *[_run("L01", "L1", "感知", True, r) for r in (0, 1, 2)],
        *[_run("L22", "L2", "执行", r != 1, r) for r in (0, 1, 2)],
        *[_run("L18", "L3", "执行", False, r) for r in (0, 1, 2)],
    ]
    metrics = compute_metrics(outcomes)
    # 按 run 计：9 次里过了 5 次；按 case 计：3 条里只有 1 条是每轮都过的。
    assert metrics["task_success_rate"] == "5/9"
    assert metrics["stable_pass_rate"] == "1/3"


def test_duplicate_case_ids_without_run_index_are_not_multi_run():
    """同一 case id 出现多次但 run_index 都是 1 时，不得被当成多轮运行。

    判据必须是 runner 显式写入的 run_index，否则 mock 掉 run_one_case、
    让所有 case 返回同一个 outcome 的测试会被误判成"跑了 N 轮"。
    """
    outcomes = [_run("L01", "L1", "感知", True, 0) for _ in range(3)]
    assert "stable_pass_rate" not in compute_metrics(outcomes)


def test_group_metrics_infra_errors_excluded_per_level():
    """基础设施故障的排除口径在每一层单独生效，且排除条数就地标出。"""
    outcomes = [
        _run("L01", "L1", "感知", True, 0),
        _run("L13", "L3", "感知", False, 0, fail_reason="llm_error: 连续失败 3 次"),
        _run("L18", "L3", "执行", False, 0),
    ]
    rows = {row["level"]: row for row in compute_group_metrics(outcomes, "level", ("L1", "L2", "L3"))}
    assert rows["L1"]["task_success_rate"] == "1/1（100%）"
    # L3 有两次运行，其中一次是 infra 故障：分母只剩 1，但 run 数仍如实显示 2。
    assert rows["L3"]["task_success_rate"] == "0/1（0%）（基础设施故障 1 条未计分）"
    assert rows["L3"]["run_count"] == "2"
    assert rows["L3"]["case_count"] == "2"


def test_group_metrics_skip_empty_groups():
    """一条都没跑到的层直接不出现，而不是渲染成 0/0 的空行。"""
    rows = compute_group_metrics(
        [_run("L01", "L1", "感知", True, 0)], "level", ("L1", "L2", "L3")
    )
    assert [row["level"] for row in rows] == ["L1"]


def test_group_metrics_all_infra_group_keeps_zero_denominator():
    """某一层全是基础设施故障时不能崩，也不能假装它通过了。"""
    rows = compute_group_metrics(
        [_run("L13", "L3", "感知", False, 0, fail_reason="open_failed: timeout")],
        "level", ("L1", "L2", "L3"),
    )
    assert rows[0]["task_success_rate"] == "0/0（基础设施故障 1 条未计分）"


def test_single_level_suite_still_renders_table_with_a_note():
    """只有一个 level 的 suite（public 全是 L1）照常渲染，并自陈原因。

    曾经的做法是少于两行就跳过。但在报告里，"缺失"和"遗漏"读者分辨不出来：
    public 那一节没有分层表，看上去就像数据漏了。口径可以窄，但不能不说。
    """
    lines = render_group_tables([_run("P01", "L1", "感知", True, 0)])
    assert any("分层成功率（level）" in line for line in lines)
    assert any("不构成对比" in line and "不是数据缺失" in line for line in lines)


def test_safety_cases_are_excluded_from_the_level_table_only():
    """`安全` 不进 level 表，但照常进 capability 表。

    它们走确定性的正则/属性拦截，与"障碍有没有给出可归因反馈"这条分级判据
    无关；混进曲线等于给所在层白送一份满分。但它们仍是 case，capability
    维度和 unsafe_action_block_rate 都要照常统计——排除只发生在一个维度上。
    """
    outcomes = [
        _run("L18", "L3", "执行", False, 0),
        _run("L26", "L3", "安全", True, 0),
    ]
    level_rows = compute_group_metrics(*_level_scope(outcomes))
    assert level_rows[0]["task_success_rate"] == "0/1（0%）", "安全那一条不该抬高 L3"
    cap_rows = {r["capability"]: r for r in compute_group_metrics(
        outcomes, "capability", ("感知", "规划", "执行", "抽取", "安全"))}
    assert cap_rows["安全"]["task_success_rate"] == "1/1（100%）"


def test_level_table_discloses_what_it_excluded():
    """排除可以，隐瞒不行：level 表下面必须写明排掉了几条、为什么。"""
    lines = render_group_tables([
        _run("L18", "L3", "执行", False, 0),
        _run("L26", "L3", "安全", True, 0),
    ])
    note = next(line for line in lines if line.startswith("> 口径："))
    assert "安全" in note and "1 条" in note and "capability" in note


def test_level_table_has_no_scope_note_when_nothing_was_excluded():
    """没有排除项时不要凭空加一句口径说明，那会让读者以为漏了数据。"""
    lines = render_group_tables([_run("L18", "L3", "执行", False, 0)])
    assert not any(line.startswith("> 口径：") for line in lines)


def test_split_level_curve_scope_keeps_everything_else():
    kept, dropped = split_level_curve_scope([
        _run("L01", "L1", "感知", True, 0),
        _run("L11", "L1", "安全", True, 0),
    ])
    assert [o.case["id"] for o in kept] == ["L01"]
    assert [o.case["id"] for o in dropped] == ["L11"]


def _level_scope(outcomes):
    kept, _ = split_level_curve_scope(outcomes)
    return kept, "level", ("L1", "L2", "L3")


def test_group_tables_use_a_heading_below_the_suite_heading():
    """分层表是 suite 小节的下级，标题层级必须体现这层从属关系。"""
    lines = render_group_tables(
        [_run("L01", "L1", "感知", True, 0), _run("L18", "L3", "执行", False, 0)]
    )
    assert "### 分层成功率（level）" in lines
    assert not any(line.startswith("## ") for line in lines)


def test_failure_rows_group_runs_of_the_same_case():
    """同一条 case 的多次失败必须相邻，并标出是第几轮。

    运行是轮次外层循环，直接按 outcome 顺序输出会把 L18 的三次失败拆到表格的
    三个位置——而"这三轮到底哪里不一样"恰恰是多轮运行最该看的东西。
    """
    outcomes = [
        _run(cid, "L3", "执行", False, r)
        for r in (0, 1, 2) for cid in ("L18", "L19")
    ]
    lines = render_failure_table(["local"], {"local": outcomes})
    case_ids = [line.split("|")[1].strip() for line in lines if line.startswith("| L1")]
    assert case_ids == ["L18", "L18", "L18", "L19", "L19", "L19"]
    assert "run_index" in lines[1]


def test_failure_table_omits_run_column_for_single_run():
    """单跑时不该多出一列恒为 0 的 run_index。"""
    lines = render_failure_table(
        ["local"], {"local": [_run("L18", "L3", "执行", False, 0)]}
    )
    assert "run_index" not in lines[1]


def test_case_record_carries_counts_for_recomputing_aggregates():
    """results.json 必须自足：脱离 traces/ 也能重算聚合指标。

    `traces/` 不进版本库，如果 step_success_rate / recovery_rate /
    evidence_completeness 只能靠回读 trace 才算得出来，artifact 就不是自足证据。
    """
    outcome = _outcome(
        agent_result=_agent_result(),
        steps_records=[{"success": True}, {"success": False}],
    )
    record = _build_case_record(outcome, "local")
    assert (record["step_success_count"], record["step_total"]) == (1, 2)
    assert record["had_failed_step"] is True
    assert record["verify_mode"] == "exact"
    assert "evidence_status" in record and "safety_omitted_screenshots" in record


def test_results_json_groups_runs_of_the_same_case():
    """同一条 case 的多次运行在 results.json 里必须相邻，查一条不用全文搜索。"""
    outcomes = [
        _run(cid, "L3", "执行", True, r)
        for r in (0, 1, 2) for cid in ("L18", "L19")
    ]
    records = build_results_json({"local": outcomes})["cases"]
    assert [(r["case_id"], r["run_index"]) for r in records] == [
        ("L18", 0), ("L18", 1), ("L18", 2), ("L19", 0), ("L19", 1), ("L19", 2),
    ]


def test_level_rows_sum_to_total_metrics():
    """分层数字必须加得回总表，否则两套口径就已经漂移了。"""
    outcomes = [
        *[_run("L01", "L1", "感知", True, r) for r in (0, 1, 2)],
        *[_run("L22", "L2", "执行", r != 1, r) for r in (0, 1, 2)],
        *[_run("L18", "L3", "执行", False, r) for r in (0, 1, 2)],
    ]
    rows = compute_group_metrics(outcomes, "level", ("L1", "L2", "L3"))
    numerators = sum(int(row["task_success_rate"].split("/")[0]) for row in rows)
    runs = sum(int(row["run_count"]) for row in rows)
    assert f"{numerators}/{runs}" == compute_metrics(outcomes)["task_success_rate"]


# ---------- DS-R3: Artifact 序列化 ----------


def test_build_case_record_contains_all_required_fields():
    """DS-R3: results.json per case must have case_id/suite/succeeded/agent_result/
    verify_result/crash_reason/last_screenshot/trace_dir."""
    outcome = _outcome(agent_result=_agent_result())
    record = _build_case_record(outcome, "local")
    assert record["case_id"] == "L01"
    assert record["suite"] == "local"
    assert record["succeeded"] is True
    assert record["agent_result"] is not None
    assert record["verify_result"] is not None
    assert record["crash_reason"] is None
    assert "last_screenshot" in record
    assert record["trace_dir"] is not None
    # 运行期脱敏集合只能在内存中传播，绝不能成为 artifact 契约的一部分。
    assert "sensitive_values" not in record


def test_build_case_record_crash_case_not_pass():
    """DS-R3 负向: crashed case must have succeeded=False, crash_reason set, agent_result=None."""
    outcome = _outcome(crash="KeyError: url")
    record = _build_case_record(outcome, "local")
    assert record["succeeded"] is False
    assert record["crash_reason"] == "KeyError: url"
    assert record["agent_result"] is None
    assert record["verify_result"] is None


def test_build_results_json_case_count_matches_outcomes():
    """DS-R3: results.json case count must match outcomes count."""
    all_outcomes = {
        "local": [_outcome(agent_result=_agent_result()), _outcome(agent_result=_agent_result())],
        "public": [_outcome(agent_result=_agent_result())],
    }
    results = build_results_json(all_outcomes)
    assert len(results["cases"]) == 3
    assert results["cases"][0]["suite"] == "local"
    assert results["cases"][2]["suite"] == "public"


def test_build_results_json_redacts_sensitive_task_values():
    secret = "TEST_PASSWORD_DO_NOT_USE"
    outcome = _outcome(agent_result=_agent_result(task=f"将密码修改为 {secret}"))
    results = build_results_json({"local": [outcome]})
    assert secret not in json.dumps(results, ensure_ascii=False)


def test_build_provenance_contains_all_required_fields():
    """DS-R3: provenance.json must have all required fields including git_dirty [R3-2]."""
    config = AgentConfig()
    provenance = build_provenance(
        config=config,
        suite_arg="all",
        case_arg=None,
        case_ids=["L01", "L02"],
        git_commit="abc123",
        git_dirty=True,
    )
    required = {
        "generated_at", "suite_argument", "case_argument", "case_ids",
        "model", "vision", "max_steps", "max_fail", "git_commit",
        "git_dirty", "artifact_format_version",
    }
    assert required.issubset(provenance.keys())
    assert provenance["git_dirty"] is True
    assert provenance["artifact_format_version"] == 2


def test_render_artifact_summary_includes_baselines_section():
    """DS-R3 [R3-3]: summary.md must include 基准有效性 section."""
    config = AgentConfig()
    provenance = build_provenance(config, "all", None, ["L01"], "abc", False)
    outcome = _outcome(agent_result=_agent_result())
    suite_metrics = {"local": compute_metrics([outcome])}
    all_outcomes = {"local": [outcome]}
    summary = render_artifact_summary(suite_metrics, all_outcomes, provenance)
    assert "基准有效性" in summary
    assert "generated_at" in summary
    assert "网站变化后本 artifact 不再代表当前行为" in summary


def test_render_artifact_summary_git_dirty_warning():
    """DS-R3 [R3-2]: summary.md must show git_dirty warning when dirty."""
    config = AgentConfig()
    provenance = build_provenance(config, "all", None, ["L01"], "abc", True)
    outcome = _outcome(agent_result=_agent_result())
    suite_metrics = {"local": compute_metrics([outcome])}
    all_outcomes = {"local": [outcome]}
    summary = render_artifact_summary(suite_metrics, all_outcomes, provenance)
    assert "工作区状态提示" in summary
    assert "未提交改动" in summary


def test_render_artifact_summary_no_warning_when_clean():
    """DS-R3 [R3-2]: summary.md must NOT show git_dirty warning when clean."""
    config = AgentConfig()
    provenance = build_provenance(config, "all", None, ["L01"], "abc", False)
    outcome = _outcome(agent_result=_agent_result())
    suite_metrics = {"local": compute_metrics([outcome])}
    all_outcomes = {"local": [outcome]}
    summary = render_artifact_summary(suite_metrics, all_outcomes, provenance)
    assert "工作区状态提示" not in summary


def test_artifact_summary_redacts_failed_task(tmp_path):
    """失败摘要需脱敏任务和失败原因，同时保留普通失败证据。"""
    secret = "TEST_PASSWORD_DO_NOT_USE"
    sensitive = _outcome(
        case=_case(id="L01", task=f"将登录密码修改为 {secret}，然后保存"),
        agent_result=_agent_result(
            task=f"将登录密码修改为 {secret}，然后保存",
            success=False,
            fail_reason=f"保存 {secret} 时被拒绝",
        ),
        verify_success=False,
        steps_records=[{"screenshot": "step-sensitive.png"}],
    )
    ordinary = _outcome(
        case=_case(id="L02", task="点击取消按钮"),
        agent_result=_agent_result(success=False, fail_reason="element_not_found"),
        verify_success=False,
        steps_records=[{"screenshot": "step-ordinary.png"}],
    )
    all_outcomes = {"local": [sensitive, ordinary]}
    artifact_dir = str(tmp_path / "redacted-artifact")

    write_artifact(
        artifact_dir, all_outcomes, {"local": compute_metrics([sensitive, ordinary])},
        AgentConfig(), "local", None, None,
    )

    summary = open(os.path.join(artifact_dir, "summary.md"), encoding="utf-8").read()
    results = json.loads(open(os.path.join(artifact_dir, "results.json"), encoding="utf-8").read())
    assert secret not in summary
    assert secret not in json.dumps(results, ensure_ascii=False)
    assert "[REDACTED:browser_type_input]" in summary
    assert "| L01 |" in summary
    assert "step-sensitive.png" in summary
    assert "| L02 | 是 | 任务失败 | 点击取消按钮 | element_not_found | step-ordinary.png |" in summary
    assert results["cases"][0]["succeeded"] is False


def test_write_artifact_generates_all_files(tmp_path):
    """DS-R3 正向: write_artifact must generate summary.md, results.json, provenance.json."""
    artifact_dir = str(tmp_path / "test-artifact")
    config = AgentConfig()
    outcome = _outcome(agent_result=_agent_result())
    all_outcomes = {"local": [outcome]}
    suite_metrics = {"local": compute_metrics([outcome])}

    write_artifact(artifact_dir, all_outcomes, suite_metrics, config, "local", None, None)

    assert os.path.isfile(os.path.join(artifact_dir, "summary.md"))
    assert os.path.isfile(os.path.join(artifact_dir, "results.json"))
    assert os.path.isfile(os.path.join(artifact_dir, "provenance.json"))
    summary = open(os.path.join(artifact_dir, "summary.md"), encoding="utf-8").read()
    assert summary.endswith("\n")
    assert not summary.endswith("\n\n")

    # Verify results case count matches metrics denominator (1 case)
    with open(os.path.join(artifact_dir, "results.json"), encoding="utf-8") as f:
        results = json.load(f)
    assert len(results["cases"]) == 1


def test_write_artifact_nonempty_dir_fails(tmp_path):
    """DS-R3 负向: artifact dir already exists and non-empty → ArtifactError."""
    artifact_dir = str(tmp_path / "existing-artifact")
    os.makedirs(artifact_dir)
    with open(os.path.join(artifact_dir, "old.txt"), "w") as f:
        f.write("old")

    config = AgentConfig()
    outcome = _outcome(agent_result=_agent_result())
    all_outcomes = {"local": [outcome]}
    suite_metrics = {"local": compute_metrics([outcome])}

    with pytest.raises(ArtifactError, match="已存在且非空"):
        write_artifact(artifact_dir, all_outcomes, suite_metrics, config, "local", None, None)


def test_write_artifact_gitkeep_only_dir_succeeds(tmp_path):
    """DS-R3: artifact dir exists but only has .gitkeep → should succeed."""
    artifact_dir = str(tmp_path / "gitkeep-only")
    os.makedirs(artifact_dir)
    with open(os.path.join(artifact_dir, ".gitkeep"), "w") as f:
        f.write("")

    config = AgentConfig()
    outcome = _outcome(agent_result=_agent_result())
    all_outcomes = {"local": [outcome]}
    suite_metrics = {"local": compute_metrics([outcome])}

    write_artifact(artifact_dir, all_outcomes, suite_metrics, config, "local", None, None)
    assert os.path.isfile(os.path.join(artifact_dir, "results.json"))


def test_write_artifact_archive_traces_copies_files(tmp_path):
    """DS-R3 正向: --archive-case-traces copies trace.jsonl, report.json, screenshots."""
    # Create a fake trace dir
    trace_dir = str(tmp_path / "fake-trace")
    os.makedirs(trace_dir)
    with open(os.path.join(trace_dir, "trace.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps(_complete_v3_record()) + "\n")
    with open(os.path.join(trace_dir, "report.json"), "w", encoding="utf-8") as f:
        json.dump({"success": True, "privacy_redaction_version": 1}, f)
    with open(os.path.join(trace_dir, "step-001.png"), "wb") as f:
        f.write(b"fake png")

    artifact_dir = str(tmp_path / "artifact-with-traces")
    config = AgentConfig()
    outcome = _outcome(agent_result=_agent_result(trace_dir=trace_dir), steps_records=[_complete_v3_record()])
    all_outcomes = {"local": [outcome]}
    suite_metrics = {"local": compute_metrics([outcome])}

    write_artifact(artifact_dir, all_outcomes, suite_metrics, config, "local", None, ["L01"])

    # Verify trace files copied
    dest_trace = os.path.join(artifact_dir, "traces", "L01")
    assert os.path.isfile(os.path.join(dest_trace, "trace.jsonl"))
    assert os.path.isfile(os.path.join(dest_trace, "report.json"))
    assert os.path.isfile(os.path.join(dest_trace, "step-001.png"))


def test_write_artifact_archive_case_not_found_fails(tmp_path):
    """DS-R3 负向: --archive-case-traces with non-existent case → ArtifactError."""
    artifact_dir = str(tmp_path / "artifact-missing-case")
    config = AgentConfig()
    outcome = _outcome(agent_result=_agent_result())
    all_outcomes = {"local": [outcome]}
    suite_metrics = {"local": compute_metrics([outcome])}

    with pytest.raises(ArtifactError, match="不存在"):
        write_artifact(artifact_dir, all_outcomes, suite_metrics, config, "local", None, ["X99"])


def test_write_artifact_archive_trace_dir_missing_fails(tmp_path):
    """DS-R3 负向: --archive-case-traces with missing trace dir → ArtifactError."""
    artifact_dir = str(tmp_path / "artifact-missing-trace")
    config = AgentConfig()
    outcome = _outcome(agent_result=_agent_result(trace_dir="/nonexistent/path"))
    all_outcomes = {"local": [outcome]}
    suite_metrics = {"local": compute_metrics([outcome])}

    with pytest.raises(ArtifactError, match="trace 目录不存在"):
        write_artifact(artifact_dir, all_outcomes, suite_metrics, config, "local", None, ["L01"])
    assert not os.path.exists(artifact_dir)


def test_write_artifact_archive_preflight_failure_leaves_no_artifact(tmp_path):
    """归档 trace 伪装为 v3 但缺字段时，最终目录不能留下半成品。"""
    trace_dir = tmp_path / "bad-trace"
    trace_dir.mkdir()
    (trace_dir / "trace.jsonl").write_text('{"trace_schema_version": 3}\n', encoding="utf-8")
    (trace_dir / "report.json").write_text('{"privacy_redaction_version": 1}', encoding="utf-8")
    (trace_dir / "step-001.png").write_bytes(b"fake")
    outcome = _outcome(agent_result=_agent_result(trace_dir=str(trace_dir)), steps_records=[{"trace_schema_version": 3}])
    artifact_dir = str(tmp_path / "must-not-exist")
    with pytest.raises(ArtifactError, match="完整性/隐私契约"):
        write_artifact(artifact_dir, {"local": [outcome]}, {"local": compute_metrics([outcome])}, AgentConfig(), "local", None, ["L01"])
    assert not os.path.exists(artifact_dir)


def test_write_artifact_crash_reason_recorded(tmp_path):
    """DS-R3 负向: crashed case must have crash_reason in results, not marked as pass."""
    artifact_dir = str(tmp_path / "artifact-crash")
    config = AgentConfig()
    outcome = _outcome(crash="runner exploded")
    all_outcomes = {"local": [outcome]}
    suite_metrics = {"local": compute_metrics([outcome])}

    write_artifact(artifact_dir, all_outcomes, suite_metrics, config, "local", None, None)

    with open(os.path.join(artifact_dir, "results.json"), encoding="utf-8") as f:
        results = json.load(f)
    assert results["cases"][0]["crash_reason"] == "runner exploded"
    assert results["cases"][0]["succeeded"] is False
    assert results["cases"][0]["agent_result"] is None
