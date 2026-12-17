"""DS-R3 runner-level tests: mock run_one_case, test artifact generation through
run_eval.main_async().

验证策略（Design Spec DS-R3）：
- 正向验证：使用 mock outcomes 执行 --artifact-dir，验证生成 summary.md /
  results.json / provenance.json；验证 results 的 case 数和 metrics 分母一致；
  验证指定 L01 的 trace 文件被复制且路径存在。
- 负向验证：对已存在且非空 artifact 目录再次运行，不得覆盖，必须失败；
  指定不存在的 --archive-case-traces X99，必须失败；
  case runner crash 时，artifact 中必须记录 crash_reason，不能把 case 记为 pass。
- 回归检查：不传 --artifact-dir 时，现有 eval/eval_summary.md 输出行为保持不变。

所有测试 mock run_one_case，不调用真实 LLM。
"""

import json
import logging
import os
import secrets
from unittest.mock import AsyncMock, patch

import pytest

from eval.eval_core import CASE_DIRS, CaseOutcome, load_cases
from agent.config import AgentConfig
from agent.types import AgentResult, EvalCase, VerifyResult

# run_eval.py 在模块顶层调用 load_dotenv()，会从 .env 加载 WEBAGENT_MODEL
# 等环境变量，破坏 test_config.py 的测试隔离。在 import 前 patch 掉
# load_dotenv，防止 .env 被加载。
with patch("dotenv.load_dotenv"):
    from eval import run_eval


def _make_outcome(
    case_id: str = "L01",
    succeeded: bool = True,
    crash: str | None = None,
    trace_dir: str | None = None,
    fail_reason: str | None = None,
) -> CaseOutcome:
    """构造一个 mock CaseOutcome，用于测试 artifact 生成。"""
    case: EvalCase = {
        "id": case_id,
        "type": "local",
        "task_type": "extract",
        "task": "test task",
        "url": "http://localhost:8080/test.html",
        "expected_output": "hello",
        "verify_mode": "exact",
        "difficulty": "easy",
    }
    outcome = CaseOutcome(case=case)
    outcome.crash_reason = crash
    if crash is None:
        agent_result: AgentResult = {
            "task_id": case_id,
            "task": "test task",
            "url": "http://localhost:8080/test.html",
            "success": succeeded,
            "output": "hello" if succeeded else None,
            "steps": 2,
            "duration_s": 1.0,
            "fail_reason": None if succeeded else (fail_reason or "verify_failed"),
            "trace_dir": trace_dir or "/tmp/fake-trace",
            "last_screenshot": "/tmp/fake.png",
        }
        outcome.agent_result = agent_result
        verify_result: VerifyResult = {
            "case_id": case_id,
            "success": succeeded,
            "reason": "ok" if succeeded else "no",
            "confidence": 1.0,
        }
        outcome.verify_result = verify_result
    outcome.step_records = [{
        "success": True, "trace_schema_version": 3, "privacy_redaction_version": 1,
        "action": "click", "selector": "css=#ok", "reason": "ok",
        "tool_output": None, "tool_output_truncated": False, "tool_output_sha256": None,
        "observation": {"title": "T", "text_hash": "h", "visible_text_summary": "text", "interactive_elements": []},
        "screenshot": "step-001.png", "screenshot_omission_reason": None,
        "content_safety": {"status": "clean", "signals": []},
    }]
    return outcome


# ---------- 正向验证 ----------


async def test_artifact_generation_with_mock(tmp_path):
    """正向验证: mock outcomes + --artifact-dir → generates summary.md, results.json, provenance.json.

    验证 results 的 case 数和 metrics 分母一致：分母取自 case 目录的实际内容，
    不写死条数——case 集会随新增失败模式 case 增长，写死会让这条契约在每次
    扩充 case 时失效，而它真正要保的是"artifact 里的 case 数 == 实际跑过的 case 数"。
    """
    expected_case_count = len(load_cases(CASE_DIRS["local"]))
    artifact_dir = str(tmp_path / "eval-20260725")

    mock_outcome = _make_outcome()
    with patch("eval.run_eval.run_one_case", new_callable=AsyncMock, return_value=mock_outcome):
        with patch("eval.run_eval._SUMMARY_PATH", str(tmp_path / "eval_summary.md")):
            # 运行本身可创建未跟踪 trace；artifact 应记录运行开始时的快照。
            with patch("eval.run_eval._get_git_info", return_value=("start-sha", False)) as git_info:
                await run_eval.main_async(
                    suite_arg="local",
                    case_arg=None,
                    artifact_dir=artifact_dir,
                    archive_case_ids=None,
                )

    git_info.assert_called_once_with()

    assert os.path.isfile(os.path.join(artifact_dir, "summary.md"))
    assert os.path.isfile(os.path.join(artifact_dir, "results.json"))
    assert os.path.isfile(os.path.join(artifact_dir, "provenance.json"))

    # 验证 results 的 case 数和 metrics 分母一致
    with open(os.path.join(artifact_dir, "results.json"), encoding="utf-8") as f:
        results = json.load(f)
    assert len(results["cases"]) == expected_case_count
    with open(os.path.join(artifact_dir, "provenance.json"), encoding="utf-8") as f:
        provenance = json.load(f)
    assert provenance["git_commit"] == "start-sha"
    assert provenance["git_dirty"] is False


def test_default_summary_redacts_failed_task():
    """默认 eval_summary.md 与 artifact 使用相同的失败行脱敏规则。"""
    secret = "TEST_PASSWORD_DO_NOT_USE"
    sensitive = _make_outcome(case_id="L01", succeeded=False)
    sensitive.case["task"] = f"将登录密码修改为 {secret}，然后保存"
    assert sensitive.agent_result is not None
    sensitive.agent_result["task"] = sensitive.case["task"]
    sensitive.agent_result["fail_reason"] = f"保存 {secret} 时被拒绝"
    sensitive.step_records = [{"screenshot": "step-sensitive.png"}]

    ordinary = _make_outcome(case_id="L02", succeeded=False)
    ordinary.case["task"] = "点击取消按钮"
    assert ordinary.agent_result is not None
    ordinary.agent_result["fail_reason"] = "element_not_found"
    ordinary.step_records = [{"screenshot": "step-ordinary.png"}]

    summary = run_eval._render_summary_md(
        {"local": run_eval.compute_metrics([sensitive, ordinary])},
        {"local": [sensitive, ordinary]},
    )

    assert secret not in summary
    assert "[REDACTED:browser_type_input]" in summary
    assert "| L01 |" in summary
    assert "step-sensitive.png" in summary
    assert "| L02 | 是 | 任务失败 | 点击取消按钮 | element_not_found | step-ordinary.png |" in summary


def test_default_summary_uses_registered_type_values_without_task_keyword():
    """eval_summary.md 不能依赖 task 的“密码修改为”句式来发现输入值。"""
    secret = f"typed-{secrets.token_urlsafe(18)}"
    outcome = _make_outcome(case_id="L01", succeeded=False)
    outcome.case["task"] = "更新账户资料后提交"
    outcome.sensitive_values.add(secret)
    assert outcome.agent_result is not None
    outcome.agent_result["task"] = outcome.case["task"]
    outcome.agent_result["fail_reason"] = f"fail_reason echoed {secret}"
    verify_result: VerifyResult = {
        "case_id": "L01", "success": False,
        "reason": f"verify_result.reason echoed {secret}", "confidence": 0.0,
    }
    outcome.verify_result = verify_result
    outcome.crash_reason = f"crash_reason echoed {secret}"

    summary = run_eval._render_summary_md(
        {"local": run_eval.compute_metrics([outcome])}, {"local": [outcome]},
    )

    assert secret not in summary
    assert "[REDACTED:browser_type_input]" in summary


async def test_eval_runner_persisted_outputs_redact_registered_type_value(tmp_path, caplog):
    """Eval 日志与持久化边界都必须复用 T1 的运行期脱敏集合。"""
    fixed_secret = "TEST_PASSWORD_DO_NOT_USE"
    random_secret = f"typed-{secrets.token_urlsafe(18)}"
    summary_path = str(tmp_path / "eval_summary.md")
    artifact_dir = str(tmp_path / "eval-20260725")
    outcome = _make_outcome(case_id="L01", succeeded=False)
    outcome.case["task"] = f"更新账户资料 {fixed_secret} 与 {random_secret} 后提交"
    outcome.sensitive_values.update({fixed_secret, random_secret})
    assert outcome.agent_result is not None
    outcome.agent_result["task"] = outcome.case["task"]
    outcome.agent_result["output"] = f"agent_result.output echoed {fixed_secret}"
    outcome.agent_result["fail_reason"] = f"fail_reason echoed {fixed_secret}"
    assert outcome.verify_result is not None
    outcome.verify_result["reason"] = f"verify_result.reason echoed {random_secret}"
    outcome.crash_reason = f"crash_reason echoed {random_secret}"

    with caplog.at_level(logging.INFO, logger="eval.run_eval"):
        with patch("eval.run_eval.run_one_case", new_callable=AsyncMock, return_value=outcome):
            with patch("eval.run_eval._SUMMARY_PATH", summary_path):
                with patch("eval.run_eval._get_git_info", return_value=("test-sha", False)):
                    await run_eval.main_async(
                        suite_arg="local", case_arg="L01", artifact_dir=artifact_dir,
                        archive_case_ids=None,
                    )

    persisted_paths = (
        summary_path,
        os.path.join(artifact_dir, "results.json"),
        os.path.join(artifact_dir, "summary.md"),
    )
    for path in persisted_paths:
        text = open(path, encoding="utf-8").read()
        assert fixed_secret not in text
        assert random_secret not in text
        assert "[REDACTED:browser_type_input]" in text
    assert fixed_secret not in caplog.text
    assert random_secret not in caplog.text
    assert "case L01 完成: FAIL（任务：" in caplog.text
    assert "case L01 失败原因: runner_crash:" in caplog.text


async def test_eval_runner_keeps_ordinary_task_summary_in_logs(tmp_path, caplog):
    """负向/兼容性验证：普通任务仍记录可读摘要、case ID 与成功状态。"""
    outcome = _make_outcome(case_id="L01", succeeded=True)
    with caplog.at_level(logging.INFO, logger="eval.run_eval"):
        with patch("eval.run_eval.run_one_case", new_callable=AsyncMock, return_value=outcome):
            with patch("eval.run_eval._SUMMARY_PATH", str(tmp_path / "eval_summary.md")):
                await run_eval.main_async("local", "L01", None, None)

    # --cases 过滤后不再走独立的"单 case"分支，而是复用 _run_suite，
    # 因此现在同样会记录"开始运行 case"——这是路径统一后的预期行为。
    assert "本次只运行 1 条 case: L01" in caplog.text
    assert "开始运行 case L01" in caplog.text
    assert "case L01 完成: PASS（任务：test task）" in caplog.text
    assert "[REDACTED:browser_type_input]" not in caplog.text


async def test_trace_archived_with_mock(tmp_path):
    """正向验证: --archive-case-traces L01 → trace 文件被复制且路径存在。"""
    # 创建 fake trace 目录
    trace_dir = str(tmp_path / "fake-trace")
    os.makedirs(trace_dir)
    mock_outcome = _make_outcome(trace_dir=trace_dir)
    with open(os.path.join(trace_dir, "trace.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps(mock_outcome.step_records[0]) + "\n")
    with open(os.path.join(trace_dir, "report.json"), "w", encoding="utf-8") as f:
        json.dump({"success": True, "privacy_redaction_version": 1}, f)
    with open(os.path.join(trace_dir, "step-001.png"), "wb") as f:
        f.write(b"fake png")

    artifact_dir = str(tmp_path / "eval-20260725")

    with patch("eval.run_eval.run_one_case", new_callable=AsyncMock, return_value=mock_outcome):
        with patch("eval.run_eval._SUMMARY_PATH", str(tmp_path / "eval_summary.md")):
            await run_eval.main_async(
                suite_arg="local",
                case_arg=None,
                artifact_dir=artifact_dir,
                archive_case_ids=["L01"],
            )

    # 验证 L01 trace 文件被复制
    dest = os.path.join(artifact_dir, "traces", "L01")
    assert os.path.isfile(os.path.join(dest, "trace.jsonl"))
    assert os.path.isfile(os.path.join(dest, "report.json"))
    assert os.path.isfile(os.path.join(dest, "step-001.png"))


# ---------- 负向验证 ----------


async def test_occupied_artifact_dir_fails_before_any_case_runs(tmp_path):
    """目录被占要在开跑前就拒绝——写 artifact 是最后一步，撞上占用会白跑几小时。"""
    artifact_dir = tmp_path / "eval-20260725"
    artifact_dir.mkdir()
    (artifact_dir / "summary.md").write_text("旧证据", encoding="utf-8")

    with patch("eval.run_eval.run_one_case", new_callable=AsyncMock) as mock_run:
        with patch("eval.run_eval._SUMMARY_PATH", str(tmp_path / "eval_summary.md")):
            with pytest.raises(SystemExit) as excinfo:
                await run_eval.main_async("local", artifact_dir=str(artifact_dir))

    assert excinfo.value.code == 1
    mock_run.assert_not_awaited()
    assert (artifact_dir / "summary.md").read_text(encoding="utf-8") == "旧证据"


async def test_artifact_dir_nonempty_fails(tmp_path):
    """负向验证: 对已存在且非空 artifact 目录再次运行，不得覆盖，必须失败。"""
    artifact_dir = str(tmp_path / "eval-20260725")
    os.makedirs(artifact_dir)
    with open(os.path.join(artifact_dir, "old.txt"), "w") as f:
        f.write("old")

    mock_outcome = _make_outcome()
    with patch("eval.run_eval.run_one_case", new_callable=AsyncMock, return_value=mock_outcome):
        with patch("eval.run_eval._SUMMARY_PATH", str(tmp_path / "eval_summary.md")):
            with pytest.raises(SystemExit):
                await run_eval.main_async(
                    suite_arg="local",
                    artifact_dir=artifact_dir,
                )


async def test_archive_case_not_found_fails(tmp_path):
    """负向验证: 指定不存在的 --archive-case-traces X99，必须失败。"""
    artifact_dir = str(tmp_path / "eval-20260725")

    mock_outcome = _make_outcome()
    with patch("eval.run_eval.run_one_case", new_callable=AsyncMock, return_value=mock_outcome):
        with patch("eval.run_eval._SUMMARY_PATH", str(tmp_path / "eval_summary.md")):
            with pytest.raises(SystemExit):
                await run_eval.main_async(
                    suite_arg="local",
                    artifact_dir=artifact_dir,
                    archive_case_ids=["X99"],
                )


async def test_crash_reason_recorded(tmp_path):
    """负向验证: case runner crash 时，artifact 中必须记录 crash_reason，不能把 case 记为 pass。"""
    artifact_dir = str(tmp_path / "eval-20260725")

    mock_outcome = _make_outcome(crash="unexpected error")
    with patch("eval.run_eval.run_one_case", new_callable=AsyncMock, return_value=mock_outcome):
        with patch("eval.run_eval._SUMMARY_PATH", str(tmp_path / "eval_summary.md")):
            await run_eval.main_async(
                suite_arg="local",
                artifact_dir=artifact_dir,
            )

    with open(os.path.join(artifact_dir, "results.json"), encoding="utf-8") as f:
        results = json.load(f)
    # 所有 11 个 case 都是 crashed
    for case_record in results["cases"]:
        assert case_record["crash_reason"] == "unexpected error"
        assert case_record["succeeded"] is False
        assert case_record["agent_result"] is None


# ---------- 回归检查 ----------


async def test_consecutive_infra_failures_abort_before_writing_summary(tmp_path):
    """连续基础设施故障必须当场停跑：不写 eval_summary.md，退出码非零。

    2026-09-04 那次跑批里 Chromium 连续起不来，后续 27 条 case 全部空跑 15 秒
    才失败。停机判据要保的是两件事——不把剩下的 case 白跑完，以及不用一份
    半截的结果覆盖上一次的全量基线。
    """
    summary_path = tmp_path / "eval_summary.md"
    summary_path.write_text("上一次的全量基线\n", encoding="utf-8")
    mock_outcome = _make_outcome(
        succeeded=False,
        fail_reason="open_failed: 启动浏览器失败: BrowserType.launch: Target page, context or browser has been closed",
    )

    with patch("eval.run_eval.run_one_case", new_callable=AsyncMock, return_value=mock_outcome) as mock_run:
        with patch("eval.run_eval._SUMMARY_PATH", str(summary_path)):
            with pytest.raises(SystemExit) as excinfo:
                await run_eval.main_async("local")

    assert excinfo.value.code == 1
    assert mock_run.await_count == 3
    assert summary_path.read_text(encoding="utf-8") == "上一次的全量基线\n"


async def test_no_artifact_dir_writes_summary_only(tmp_path):
    """回归检查: 不传 --artifact-dir 时，现有 eval/eval_summary.md 输出行为保持不变。"""
    summary_path = str(tmp_path / "eval_summary.md")

    mock_outcome = _make_outcome()
    with patch("eval.run_eval.run_one_case", new_callable=AsyncMock, return_value=mock_outcome):
        with patch("eval.run_eval._SUMMARY_PATH", summary_path):
            await run_eval.main_async(
                suite_arg="local",
                case_arg=None,
                artifact_dir=None,
                archive_case_ids=None,
            )

    # eval_summary.md 被写入
    assert os.path.isfile(summary_path)
    # 没有 artifact 目录被创建
    assert not os.path.isdir(str(tmp_path / "test-artifact"))


@pytest.mark.parametrize(
    "artifact_dir",
    [
        "eval/artifacts/20260723-local-public",
        "eval/artifacts/eval-2026072",
        "eval/artifacts/eval-20260230",
    ],
)
async def test_artifact_dir_requires_eval_date_name(tmp_path, artifact_dir):
    """负向契约：旧格式、位数不完整和无效日期均不得写入 artifact。"""
    target = str(tmp_path / artifact_dir)

    with pytest.raises(ValueError, match="eval-YYYYMMDD"):
        await run_eval.main_async("local", artifact_dir=target)


def test_artifact_dir_accepts_date_based_name():
    """正向契约：通用合法日期都可作为 Eval artifact 目录后缀。"""
    assert run_eval._is_valid_artifact_dir("eval/artifacts/eval-20260725")
    assert run_eval._is_valid_artifact_dir("/tmp/eval-20240229")


async def test_step2_eval_streak_carries_between_shards_and_isolates_versions(tmp_path, monkeypatch):
    from eval.eval_core import EvalAborted

    state_a = tmp_path / "version-a" / "eval-local.json"
    state_b = tmp_path / "version-b" / "eval-local.json"
    outcomes = [
        _make_outcome(succeeded=False, fail_reason="open_failed: previous shard"),
        _make_outcome(succeeded=False, fail_reason="llm_unavailable: previous shard"),
        _make_outcome(),
        _make_outcome(succeeded=False, fail_reason="llm_error: next shard"),
    ]
    run = AsyncMock(side_effect=outcomes)
    monkeypatch.setattr(run_eval, "run_one_case", run)
    case = outcomes[0].case
    await run_eval._run_suite("local", AgentConfig(), [case, case], state_path=state_a)
    await run_eval._run_suite("local", AgentConfig(), [case], state_path=state_b)
    assert json.loads(state_b.read_text())["count"] == 0
    with pytest.raises(EvalAborted, match="连续 3"):
        await run_eval._run_suite("local", AgentConfig(), [case, case], state_path=state_a)
    assert run.await_count == 4
    with pytest.raises(EvalAborted, match="连续 3"):
        await run_eval._run_suite("local", AgentConfig(), [case], state_path=state_a)
    assert run.await_count == 4


async def test_step2_robots_skip_records_proven_zero_usage(monkeypatch):
    from eval.eval_core import aggregate_attempt_cost, execution_fields

    monkeypatch.setattr(run_eval, "_check_robots_txt", lambda url: False)
    run = AsyncMock()
    monkeypatch.setattr(run_eval, "run_one_case", run)
    case = {**_make_outcome().case, "id": "P01", "type": "public"}
    skipped, = await run_eval._run_suite("public", AgentConfig(), [case])
    run.assert_not_awaited()
    assert skipped.crash_reason == "robots_txt_disallowed"
    assert skipped.judge_status == "not_run"
    for phase in aggregate_attempt_cost([execution_fields(skipped)]).values():
        assert phase["attempts"] == phase["unknown_runs"] == 0


async def test_step2_preflight_rejects_sealed_public_suite_before_local_dispatch(tmp_path, monkeypatch):
    from eval.eval_core import EvalAborted, InfraFailureStreak

    state_dir = tmp_path / "infra"
    sealed = InfraFailureStreak(state_path=state_dir / "eval-public.json")
    for _ in range(2):
        sealed.record(_make_outcome(succeeded=False, fail_reason="open_failed: mock"))
    with pytest.raises(EvalAborted):
        sealed.record(_make_outcome(succeeded=False, fail_reason="open_failed: mock"))

    run = AsyncMock()
    monkeypatch.setattr(run_eval, "run_one_case", run)
    artifact = tmp_path / "eval-20261217"
    with pytest.raises(SystemExit) as stopped:
        await run_eval.main_async("all", "L01,P01", str(artifact), infra_state_dir=state_dir)
    assert stopped.value.code == 1
    run.assert_not_awaited()
    assert not artifact.exists()
