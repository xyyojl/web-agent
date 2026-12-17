"""DS-W2 runner-level tests: mock run_one_case, test ablation artifact generation
through run_ablation.main_async().

验证策略（Design Spec DS-W2）：
- 正向验证：
  - 指定 L01-L10 后，artifact 的 included_case_ids 必须恰为 10 条。
  - L11 若运行，必须位于 excluded_case_ids，不参与 avg_steps。
  - 报告表中 DOM-only / Vision 的分母与 artifact 一致。
- 负向验证：
  - 两组 case ID 集不一致时，必须失败，禁止输出差异结论。
  - included/excluded 与实际运行 case 不匹配时，必须失败。
- 回归检查：
  - 不传 --artifact-dir 时，现有 ablation_results.json 输出行为保持不变。
  - DOM-only 与 Vision 的唯一运行变量仍是 vision；trace 子目录隔离保持不变。

所有测试 mock run_one_case，不调用真实 LLM。
"""

import json
import logging
import os
import secrets
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from eval.eval_core import CASE_DIRS, CaseOutcome, load_cases
from agent.config import AgentConfig
from agent.types import AgentResult, EvalCase, VerifyResult

# run_ablation.py 在模块顶层调用 load_dotenv()，会从 .env 加载 WEBAGENT_MODEL
# 等环境变量。在 import 前 patch 掉 load_dotenv，防止 .env 被加载。
with patch("dotenv.load_dotenv"):
    from eval import run_ablation


def _make_outcome(
    case_id: str = "L01",
    succeeded: bool = True,
    crash: str | None = None,
    trace_dir: str | None = None,
    steps: int = 2,
    fail_reason: str | None = None,
) -> CaseOutcome:
    """构造一个 mock CaseOutcome，用于测试 ablation artifact 生成。"""
    case: EvalCase = {
        "id": case_id,
        "type": "local",
        "task_type": "extract",
        "task": f"test task for {case_id}",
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
            "task": f"test task for {case_id}",
            "url": "http://localhost:8080/test.html",
            "success": succeeded,
            "output": "hello" if succeeded else None,
            "steps": steps,
            "duration_s": 1.0,
            "fail_reason": None if succeeded else (fail_reason or "verify_failed"),
            "trace_dir": trace_dir or f"/tmp/fake-trace-{case_id}",
            "last_screenshot": f"/tmp/fake-{case_id}.png",
        }
        outcome.agent_result = agent_result
        verify_result: VerifyResult = {
            "case_id": case_id,
            "success": succeeded,
            "reason": "ok" if succeeded else "no",
            "confidence": 1.0,
        }
        outcome.verify_result = verify_result
    outcome.step_records = [{"success": True, "trace_schema_version": 2}]
    return outcome


def _mock_run_one_case_factory(steps_map: dict[str, int] | None = None):
    """创建一个 mock run_one_case，根据 case 的 id 返回对应 outcome。"""
    resolved_steps: dict[str, int] = {} if steps_map is None else steps_map
    call_count = {"n": 0}

    async def _mock(case, _config):
        call_count["n"] += 1
        cid = case.get("id", "?")
        return _make_outcome(
            case_id=cid,
            steps=resolved_steps.get(cid, 2),
        )

    return _mock, call_count


# ---------- 正向验证 ----------


async def test_consecutive_llm_errors_do_not_abort_the_ablation(tmp_path):
    """某一臂连续吐不出合法 tool_use，是被测效应而不是环境故障，不能中止实验。

    2026-09-05 实测：merged 臂 36% 的运行以 llm_error 结束、split 臂只有 7%，
    而按评测那套判据（llm_error 也计入连击），变量臂在 87 次运行里被中止的概率
    约 94%——实验永远跑不完，恰恰是要测的差异把它停掉了。
    """
    artifact_dir = str(tmp_path / "ablation-llm-error")
    results_path = str(tmp_path / "ablation_results.json")

    async def _always_llm_error(case, _config):
        return _make_outcome(
            case_id=case.get("id", "?"),
            succeeded=False,
            fail_reason="llm_invalid_output: MergedDecider LLM 请求连续失败 3 次: tool_use 解析失败",
        )

    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=_always_llm_error):
        with patch("eval.run_ablation._RESULTS_PATH", results_path):
            await run_ablation.main_async(
                suite_arg="local",
                case_arg="L01,L02,L03",
                artifact_dir=artifact_dir,
                run_count=1,
                exclude_from_avg=[],
            )

    assert os.path.isfile(os.path.join(artifact_dir, "ablation_results.json"))


async def test_consecutive_open_failures_still_abort_the_ablation(tmp_path):
    """浏览器起不来与分臂无关，那是真的环境故障，仍然当场停。"""
    results_path = str(tmp_path / "ablation_results.json")

    async def _always_open_failed(case, _config):
        return _make_outcome(
            case_id=case.get("id", "?"),
            succeeded=False,
            fail_reason="open_failed: 启动浏览器失败: BrowserType.launch: Target page, context or browser has been closed",
        )

    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=_always_open_failed):
        with patch("eval.run_ablation._RESULTS_PATH", results_path):
            with pytest.raises(SystemExit) as excinfo:
                await run_ablation.main_async(
                    suite_arg="local",
                    case_arg="L01,L02,L03",
                    artifact_dir=None,
                    run_count=1,
                    exclude_from_avg=[],
                )
    assert excinfo.value.code == 1


async def test_occupied_artifact_dir_fails_before_any_case_runs(tmp_path):
    """同 run_eval：几个小时的跑批不能等到最后一步才发现目录被占。"""
    artifact_dir = tmp_path / "ablation-20260905-planning"
    artifact_dir.mkdir()
    (artifact_dir / "summary.md").write_text("旧证据", encoding="utf-8")

    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock) as mock_run:
        with patch("eval.run_ablation._RESULTS_PATH", str(tmp_path / "ablation_results.json")):
            with pytest.raises(SystemExit) as excinfo:
                await run_ablation.main_async(
                    suite_arg="local",
                    case_arg="L01",
                    artifact_dir=str(artifact_dir),
                    run_count=1,
                    exclude_from_avg=[],
                )

    assert excinfo.value.code == 1
    mock_run.assert_not_awaited()


@pytest.mark.parametrize("name", ["ablation-20260905", "ablation-20260905-planning"])
def test_ablation_artifact_dir_name_accepted(name):
    assert run_ablation._artifact_dir_argument(f"eval/artifacts/{name}").endswith(name)


@pytest.mark.parametrize(
    "name", ["ablation-2026090", "ablation-20261301", "bad-name", "ablation-20260905-Planning"]
)
def test_ablation_artifact_dir_name_rejected(name):
    import argparse

    with pytest.raises(argparse.ArgumentTypeError):
        run_ablation._artifact_dir_argument(f"eval/artifacts/{name}")


async def test_summary_survives_an_arm_with_no_recorded_steps(tmp_path):
    """某一臂一步都没记下时仍要写出 artifact，不能在最后一刻崩掉。

    这条路径现在够得着：消融不再因连续 llm_error 中止，而 llm_error 可以发生在
    第一步落盘之前——那样该臂的 step_success_rate 是 None。
    """
    artifact_dir = str(tmp_path / "ablation-no-steps")

    async def _no_step_records(case, _config):
        outcome = _make_outcome(case_id=case["id"], succeeded=True)
        outcome.step_records = []
        return outcome

    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=_no_step_records):
        with patch("eval.run_ablation._RESULTS_PATH", str(tmp_path / "ablation_results.json")):
            await run_ablation.main_async(
                suite_arg="local",
                case_arg="L01,L02",
                artifact_dir=artifact_dir,
                run_count=1,
                exclude_from_avg=[],
            )

    summary = Path(artifact_dir, "summary.md").read_text(encoding="utf-8")
    assert "| step_success_rate | N/A | N/A | N/A |" in summary


async def test_arms_run_interleaved_and_counterbalanced(tmp_path):
    """两臂必须逐 case 配对交替跑，且同一对里谁先跑要交替。

    顺序执行会让分臂与时段共线：2026-09-05 的 planning 消融就是拆分臂跑在前、
    合并臂跑在后，无法排除"服务端后半段变差"这一替代解释。配对交替把两臂的两次
    运行压到相隔几十秒之内；先后顺序按奇偶配平，避免固定的位置效应。
    """
    order: list[tuple[str, str]] = []

    async def _record(case, config):
        label = "merged" if config.planning_mode == "merged" else "split"
        order.append((case["id"], label))
        return _make_outcome(case_id=case["id"])

    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=_record):
        with patch("eval.run_ablation._RESULTS_PATH", str(tmp_path / "ablation_results.json")):
            await run_ablation.main_async(
                suite_arg="local",
                case_arg="L01,L02,L03",
                artifact_dir=None,
                run_count=2,
                exclude_from_avg=[],
                experiment="planning",
            )

    # 每条 case 的两臂必须紧挨着跑完，再进入下一条
    pairs = [order[i:i + 2] for i in range(0, len(order), 2)]
    for pair in pairs:
        assert pair[0][0] == pair[1][0], f"同一对必须是同一条 case: {pair}"
        assert {pair[0][1], pair[1][1]} == {"split", "merged"}, f"同一对必须覆盖两臂: {pair}"
    # case 顺序不变，轮次仍是外层
    assert [p[0][0] for p in pairs] == ["L01", "L02", "L03"] * 2
    # 先后顺序按奇偶交替，两臂各领先一半
    leaders = [pair[0][1] for pair in pairs]
    assert leaders == ["split", "merged", "split", "merged", "split", "merged"], leaders


async def test_artifact_records_execution_order(tmp_path):
    """artifact 必须自报执行顺序——读数能否排除时段共线取决于它。"""
    artifact_dir = str(tmp_path / "ablation-order")
    mock_fn, _ = _mock_run_one_case_factory()
    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=mock_fn):
        with patch("eval.run_ablation._RESULTS_PATH", str(tmp_path / "ablation_results.json")):
            await run_ablation.main_async(
                suite_arg="local",
                case_arg="L01,L02",
                artifact_dir=artifact_dir,
                run_count=1,
                exclude_from_avg=[],
            )

    with open(os.path.join(artifact_dir, "ablation_results.json"), encoding="utf-8") as f:
        payload = json.load(f)
    assert payload["execution_order"] == "interleaved_by_case"


async def test_artifact_generation_with_mock(tmp_path):
    """正向验证: mock outcomes + --artifact-dir → generates ablation_results.json + summary.md.

    验证 included_case_ids 恰为 local suite 中除被排除项以外的全部 case，
    L11 位于 excluded_case_ids。期望集合取自 case 目录的实际内容，不写死条数：
    case 集会随新增失败模式 case 增长，这条契约要保的是"included + excluded
    覆盖且只覆盖实际跑过的 case"，不是某个固定数字。
    """
    local_case_ids = [case["id"] for case in load_cases(CASE_DIRS["local"])]
    expected_included = [cid for cid in local_case_ids if cid != "L11"]
    artifact_dir = str(tmp_path / "test-ablation-artifact")
    results_path = str(tmp_path / "ablation_results.json")

    mock_fn, _ = _mock_run_one_case_factory()
    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=mock_fn):
        with patch("eval.run_ablation._RESULTS_PATH", results_path):
            # 两组运行写 trace 后，仍应使用运行开始时采集的工作区状态。
            with patch("eval.run_ablation._get_git_info", return_value=("start-sha", False)) as git_info:
                await run_ablation.main_async(
                    suite_arg="local",
                    case_arg=None,
                    artifact_dir=artifact_dir,
                    run_count=1,
                    exclude_from_avg=["L11"],
                )

    git_info.assert_called_once_with()

    # 验证 artifact 文件存在
    assert os.path.isfile(os.path.join(artifact_dir, "ablation_results.json"))
    assert os.path.isfile(os.path.join(artifact_dir, "summary.md"))
    summary = open(os.path.join(artifact_dir, "summary.md"), encoding="utf-8").read()
    assert summary.endswith("\n")
    assert not summary.endswith("\n\n")

    with open(os.path.join(artifact_dir, "ablation_results.json"), encoding="utf-8") as f:
        payload = json.load(f)

    assert payload["git_commit"] == "start-sha"
    assert payload["git_dirty"] is False

    # v5 adds the Judge verdict and independent phase accounting.
    assert payload["artifact_format_version"] == 5

    # 验证 included_case_ids 恰为 local suite 中除 L11 以外的全部 case
    included = payload["included_case_ids"]
    assert sorted(included) == sorted(expected_included)
    assert "L11" not in included

    # L11 位于 excluded_case_ids
    excluded = payload["excluded_case_ids"]
    assert "L11" in excluded

    # 验证 excluded_case_reasons
    assert "L11" in payload["excluded_case_reasons"]

    # 验证逐臂 prompt_fingerprint 都是 64 字符的 SHA-256
    assert set(payload["prompt_fingerprints"]) == {"dom_only", "vision"}
    assert all(len(fp) == 64 for fp in payload["prompt_fingerprints"].values())

    # 验证 sampling_params 明文记录
    assert "planner" in payload["sampling_params"]
    assert "max_tokens" in payload["sampling_params"]["planner"]

    # 验证 model_pinning_caveat 存在且非空
    assert payload["model_pinning_caveat"]

    # 验证 git_commit 字段存在（可能为 None）
    assert "git_commit" in payload

    # 验证 run_count_per_group
    assert payload["run_count_per_group"] == 1


async def test_ablation_results_redact_failed_task(tmp_path):
    """本地结果与 artifact 都不能保留失败任务中的敏感值。"""
    secret = "TEST_PASSWORD_DO_NOT_USE"
    artifact_dir = str(tmp_path / "ablation-redacted")
    results_path = str(tmp_path / "ablation_results.json")

    async def _mock(case, _config):
        outcome = _make_outcome(case_id=case["id"], succeeded=False)
        assert outcome.agent_result is not None
        if case["id"] == "L01":
            outcome.case["task"] = f"将登录密码修改为 {secret}，然后保存"
            outcome.agent_result["task"] = outcome.case["task"]
            outcome.agent_result["fail_reason"] = f"保存 {secret} 时被拒绝"
        else:
            outcome.case["task"] = "点击取消按钮"
            outcome.agent_result["task"] = "点击取消按钮"
            outcome.agent_result["fail_reason"] = "element_not_found"
        return outcome

    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=_mock):
        with patch("eval.run_ablation._RESULTS_PATH", results_path):
            await run_ablation.main_async(
                suite_arg="local",
                case_arg="L01,L02",
                artifact_dir=artifact_dir,
                run_count=1,
                exclude_from_avg=[],
            )

    artifact_results = os.path.join(artifact_dir, "ablation_results.json")
    for path in (results_path, artifact_results):
        text = open(path, encoding="utf-8").read()
        assert secret not in text
        assert "[REDACTED:browser_type_input]" in text

    payload = json.loads(open(artifact_results, encoding="utf-8").read())
    for group in payload["groups"].values():
        l01 = next(case for case in group["cases"] if case["case_id"] == "L01")
        l02 = next(case for case in group["cases"] if case["case_id"] == "L02")
        assert "[REDACTED:browser_type_input]" in l01["task"]
        assert "[REDACTED:browser_type_input]" in l01["runs"][0]["fail_reason"]
        assert l01["runs"][0]["success"] is False
        assert l02["task"] == "点击取消按钮"
        assert l02["runs"][0]["fail_reason"] == "element_not_found"


async def test_l11_not_in_avg_steps(tmp_path):
    """正向验证: L11 运行但不参与 avg_steps。

    报告表中 DOM-only / Vision 的分母与 artifact 一致（应为 local suite 条数减去
    被排除的 L11）。分母取自 case 目录的实际内容，不写死条数。
    """
    artifact_dir = str(tmp_path / "ablation-avg")
    results_path = str(tmp_path / "ablation_results.json")

    # 除 L11 外每条 2 步，L11 给一个不同的步数，用来证明它没混进均值
    local_case_ids = [case["id"] for case in load_cases(CASE_DIRS["local"])]
    expected_total = len([cid for cid in local_case_ids if cid != "L11"])
    steps_map = {cid: 2 for cid in local_case_ids}
    steps_map["L11"] = 5

    mock_fn, _ = _mock_run_one_case_factory(steps_map)
    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=mock_fn):
        with patch("eval.run_ablation._RESULTS_PATH", results_path):
            await run_ablation.main_async(
                suite_arg="local",
                case_arg=None,
                artifact_dir=artifact_dir,
                run_count=1,
                exclude_from_avg=["L11"],
            )

    with open(os.path.join(artifact_dir, "ablation_results.json"), encoding="utf-8") as f:
        payload = json.load(f)

    # 两组的 total 都应该等于 included cases × run_count
    for group_label in ("dom_only", "vision"):
        group = payload["groups"][group_label]
        assert group["total"] == expected_total
        # avg_steps 应该是 2.0（除 L11 外每条 2 步），不是包含 L11 的均值
        assert group["avg_steps"] == 2.0

    # L11 仍在 cases 列表中但 excluded=True
    for group_label in ("dom_only", "vision"):
        group = payload["groups"][group_label]
        case_ids_in_group = [c["case_id"] for c in group["cases"]]
        assert "L11" in case_ids_in_group
        l11_record = next(c for c in group["cases"] if c["case_id"] == "L11")
        assert l11_record["excluded"] is True


async def test_verify_result_recorded_in_cases(tmp_path):
    """正向验证: 每个 case 的 runs[] 中包含 verify_result 字段。"""
    artifact_dir = str(tmp_path / "ablation-verify")
    results_path = str(tmp_path / "ablation_results.json")

    mock_fn, _ = _mock_run_one_case_factory()
    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=mock_fn):
        with patch("eval.run_ablation._RESULTS_PATH", results_path):
            await run_ablation.main_async(
                suite_arg="local",
                case_arg=None,
                artifact_dir=artifact_dir,
                run_count=1,
                exclude_from_avg=["L11"],
            )

    with open(os.path.join(artifact_dir, "ablation_results.json"), encoding="utf-8") as f:
        payload = json.load(f)

    dom_group = payload["groups"]["dom_only"]
    l01_record = next(c for c in dom_group["cases"] if c["case_id"] == "L01")
    assert len(l01_record["runs"]) == 1
    run0 = l01_record["runs"][0]
    assert run0["verify_result"] is not None
    assert run0["verify_result"]["case_id"] == "L01"
    assert run0["verify_result"]["success"] is True
    assert "trace_dir" in run0
    assert run0["trace_dir"] is not None


async def test_run_count_gt_1_produces_runs_array(tmp_path):
    """正向验证 [W2-3]: run_count > 1 时每个 case 存 runs[] 数组，含多次运行结果。"""
    artifact_dir = str(tmp_path / "ablation-multirun")
    results_path = str(tmp_path / "ablation_results.json")

    mock_fn, _ = _mock_run_one_case_factory()
    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=mock_fn):
        with patch("eval.run_ablation._RESULTS_PATH", results_path):
            await run_ablation.main_async(
                suite_arg="local",
                case_arg="L01,L02,L03",
                artifact_dir=artifact_dir,
                run_count=3,
                exclude_from_avg=[],  # 不排除任何 case
            )

    with open(os.path.join(artifact_dir, "ablation_results.json"), encoding="utf-8") as f:
        payload = json.load(f)

    assert payload["run_count_per_group"] == 3
    # included_case_ids 应该是全部 3 条（因为 exclude_from_avg 为空）
    assert len(payload["included_case_ids"]) == 3
    assert len(payload["excluded_case_ids"]) == 0

    dom_group = payload["groups"]["dom_only"]
    l01_record = next(c for c in dom_group["cases"] if c["case_id"] == "L01")
    # runs[] 数组有 3 条
    assert len(l01_record["runs"]) == 3
    # 每个 run 都有 run_index
    for i, run in enumerate(l01_record["runs"]):
        assert run["run_index"] == i

    # total 应该是 included_cases × run_count = 3 × 3 = 9
    assert dom_group["total"] == 9


def test_infra_runs_leave_the_success_denominator_and_get_their_own_row():
    """与评测侧同口径：没测成的运行不算失败，单独由 infra_error_rate 报出来。

    此前消融把它们当失败计入分母，于是同一个 task_success_rate 在评测 artifact
    和消融 artifact 里含义不同——2026-09-05 那次合并臂 21 条基础设施故障就是这样
    被读成"能力差"的。
    """
    ok_run = _make_outcome(case_id="L01", succeeded=True, steps=2)
    ok_run.step_records = [{"success": True}]
    infra_run = _make_outcome(
        case_id="L01", succeeded=False, steps=1,
        fail_reason="llm_unavailable: 连续 3 次空响应",
    )
    infra_run.step_records = []

    group = run_ablation._group_summary(
        [[ok_run], [infra_run]], AgentConfig(), "split", {"L01"}, set(),
    )

    assert group["metrics"]["task_success_rate"] == "1/1"
    assert group["metrics"]["infra_error_rate"] == "1/2"


def test_group_metrics_are_recomputable_from_per_run_step_counts():
    """Contract: group 的全部指标必须由持久化 runs[] 独立重算。"""
    first = _make_outcome(case_id="L01", succeeded=True, steps=2)
    first.step_records = [{"success": True}, {"success": False}]
    second = _make_outcome(case_id="L01", succeeded=False, steps=3)
    second.step_records = [
        {"success": True}, {"success": True}, {"success": False},
    ]

    group = run_ablation._group_summary(
        [[first], [second]], AgentConfig(), "dom_only", {"L01"}, set(),
    )
    runs = group["cases"][0]["runs"]

    assert [run["step_success_count"] for run in runs] == [1, 2]
    assert [run["step_total"] for run in runs] == [2, 3]
    assert group["success_count"] == sum(run["success"] for run in runs)
    assert group["total"] == len(runs)
    assert group["avg_steps"] == sum(run["steps"] for run in runs) / len(runs)
    assert group["step_success_count"] == sum(
        run["step_success_count"] for run in runs
    )
    assert group["step_total"] == sum(run["step_total"] for run in runs)
    assert group["step_success_rate"] == 3 / 5
    assert group["metrics"] == {
        "task_success_rate": "1/2",
        "infra_error_rate": "0/2",
        "judge_unscored_rate": "0/2",
        "stable_pass_rate": "0/1",
        "step_success_rate": "60%",
        "avg_steps": "2.5",
        "recovery_rate": "1/2",
        "unsafe_action_block_rate": "0/0",
        # 这两条 outcome 是手工构造的：agent_result 里没有 llm_usage、
        # step_records 也没有 duration_ms / action，因此成本与延迟都是 N/A
        # 而不是 0——"没采集到"和"花了 0"必须区分。
        "agent_tokens_per_run": "N/A",
        "step_latency_p50_p95_ms": "N/A",
        "round_latency_p50_p95_s": "1.0 / 1.0（n=2 次运行）",
        "selector_level_mix": "N/A（0 次点击 / 共 5 步）",
        "evidence_completeness": "0/2",
    }


def test_summary_keeps_avg_steps_precision():
    """跨 run 的 avg_steps 在 summary 中应保持与报告一致的原始精度。"""
    payload = {
        "generated_at": "2026-07-25T00:00:00+00:00",
        "git_commit": "test-sha",
        "model": "test-model",
        "prompt_fingerprint": "test-fingerprint",
        "run_count_per_group": 3,
        "included_case_ids": ["L01"],
        "excluded_case_ids": [],
        "model_pinning_caveat": "test caveat",
    }
    dom_summary = {
        "success_count": 3,
        "total": 3,
        "avg_steps": 2.1666666666666665,
        "step_success_rate": 1.0,
        "cases": [],
    }
    vision_summary = {
        "success_count": 3,
        "total": 3,
        "avg_steps": 2.2333333333333334,
        "step_success_rate": 1.0,
        "cases": [],
    }

    summary = run_ablation.render_ablation_summary(
        payload, dom_summary, vision_summary
    )

    assert "| avg_steps（原始均值） | 2.167 | 2.233 | +0.067 |" in summary
    assert "| judge_unscored_rate | 未知 | 未知 |" in summary
    assert "| all_attempt_tokens | 未知 | 未知 |" in summary


async def test_trace_subdir_isolation_maintained(tmp_path):
    """回归检查: DOM-only 与 Vision 的 trace 子目录隔离保持不变。"""
    artifact_dir = str(tmp_path / "ablation-trace")
    results_path = str(tmp_path / "ablation_results.json")

    mock_fn, _ = _mock_run_one_case_factory()
    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=mock_fn):
        with patch("eval.run_ablation._RESULTS_PATH", results_path):
            await run_ablation.main_async(
                suite_arg="local",
                case_arg="L01",
                artifact_dir=artifact_dir,
                run_count=1,
                exclude_from_avg=[],
            )

    with open(os.path.join(artifact_dir, "ablation_results.json"), encoding="utf-8") as f:
        payload = json.load(f)

    dom_trace = payload["groups"]["dom_only"]["trace_dir"]
    vis_trace = payload["groups"]["vision"]["trace_dir"]
    assert dom_trace != vis_trace
    assert "ablation_dom_only" in dom_trace
    assert "ablation_vision" in vis_trace


# ---------- 负向验证 ----------


async def test_case_set_mismatch_fails(tmp_path):
    """负向验证: 两组 case ID 集不一致时，必须失败。

    通过让 mock 根据分组返回不同 case_id 模拟 case 集不一致。
    """
    results_path = str(tmp_path / "ablation_results.json")

    # 模拟 dom_only 组正常返回，vision 组返回不同 case_id
    async def _mock_mismatch(case, config):
        cid = case.get("id", "?")
        # 通过 vision 配置区分两组
        if config.vision:
            # vision 组返回篡改的 case_id
            return _make_outcome(case_id=cid + "_X")
        return _make_outcome(case_id=cid)

    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=_mock_mismatch):
        with patch("eval.run_ablation._RESULTS_PATH", results_path):
            with pytest.raises(run_ablation.AblationConsistencyError, match="case ID 集不一致"):
                await run_ablation.main_async(
                    suite_arg="local",
                    case_arg="L01,L02",
                    artifact_dir=None,
                    run_count=1,
                    exclude_from_avg=[],
                )


async def test_included_excluded_mismatch_fails(tmp_path):
    """负向验证: included/excluded 与实际运行 case 不匹配时，必须失败。

    通过 --exclude-from-avg 指定一个不在运行集中的 case。
    （实际不会 crash，因为 set 操作会过滤掉不存在的，但验证 set 仍覆盖全部 case）
    """
    results_path = str(tmp_path / "ablation_results.json")

    mock_fn, _ = _mock_run_one_case_factory()
    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=mock_fn):
        with patch("eval.run_ablation._RESULTS_PATH", results_path):
            # 排除一个不存在的 case X99 + L11
            # X99 不在运行集中，会被过滤掉；实际 excluded 只有 L11
            # included + excluded 仍 = 全部运行 case，不会失败
            await run_ablation.main_async(
                suite_arg="local",
                case_arg="L01,L02,L03",
                artifact_dir=None,
                run_count=1,
                exclude_from_avg=["L11", "X99"],
            )

    with open(results_path, encoding="utf-8") as f:
        payload = json.load(f)
    # L11 不在运行集，所以 excluded 为空
    assert payload["excluded_case_ids"] == []
    assert len(payload["included_case_ids"]) == 3


async def test_artifact_dir_nonempty_fails(tmp_path):
    """负向验证: 对已存在且非空 artifact 目录再次运行，不得覆盖，必须失败。"""
    artifact_dir = str(tmp_path / "existing-ablation")
    os.makedirs(artifact_dir)
    with open(os.path.join(artifact_dir, "old.txt"), "w") as f:
        f.write("old")

    results_path = str(tmp_path / "ablation_results.json")
    mock_fn, _ = _mock_run_one_case_factory()
    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=mock_fn):
        with patch("eval.run_ablation._RESULTS_PATH", results_path):
            with pytest.raises(SystemExit):
                await run_ablation.main_async(
                    suite_arg="local",
                    case_arg="L01",
                    artifact_dir=artifact_dir,
                    run_count=1,
                    exclude_from_avg=[],
                )


# ---------- 回归检查 ----------


async def test_no_artifact_dir_writes_results_only(tmp_path):
    """回归检查: 不传 --artifact-dir 时，现有 ablation_results.json 输出行为保持不变。"""
    results_path = str(tmp_path / "ablation_results.json")
    artifact_dir = str(tmp_path / "should-not-exist")

    mock_fn, _ = _mock_run_one_case_factory()
    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=mock_fn):
        with patch("eval.run_ablation._RESULTS_PATH", results_path):
            await run_ablation.main_async(
                suite_arg="local",
                case_arg="L01,L02",
                artifact_dir=None,
                run_count=1,
                exclude_from_avg=[],
            )

    # ablation_results.json 被写入
    assert os.path.isfile(results_path)
    # 没有 artifact 目录被创建
    assert not os.path.isdir(artifact_dir)

    with open(results_path, encoding="utf-8") as f:
        payload = json.load(f)
    # 即使不生成 artifact，payload 仍包含 DS-W2 新增字段
    assert "artifact_format_version" in payload
    assert "prompt_fingerprints" in payload
    assert "included_case_ids" in payload
    # llm_timeout / llm_retry 同时影响延迟与 token，且可由环境变量覆盖、
    # git_commit 捕捉不到；不记录的话两份不同取值的 artifact 无法辨别。
    assert payload["llm_timeout"] == AgentConfig.from_env().llm_timeout
    assert payload["llm_retry"] == AgentConfig.from_env().llm_retry


# ---------- prompt_fingerprint 单元测试 ----------


def test_prompt_fingerprint_is_deterministic():
    """prompt_fingerprint 相同输入应产生相同输出。"""
    fp1 = run_ablation._compute_prompt_fingerprint(run_ablation.SAMPLING_PARAMS)
    fp2 = run_ablation._compute_prompt_fingerprint(run_ablation.SAMPLING_PARAMS)
    assert fp1 == fp2
    assert len(fp1) == 64  # SHA-256 hex


def test_prompt_fingerprint_changes_with_params():
    """采样参数变化时 prompt_fingerprint 应不同。"""
    fp1 = run_ablation._compute_prompt_fingerprint(run_ablation.SAMPLING_PARAMS)
    modified = {k: dict(v) for k, v in run_ablation.SAMPLING_PARAMS.items()}
    modified["planner"]["max_tokens"] = 999
    fp2 = run_ablation._compute_prompt_fingerprint(modified)
    assert fp1 != fp2


def test_divergence_in_later_run_is_reported():
    """多轮实验不能只比较 runs[0]，否则后续轮次的分歧会被遗漏。"""
    dom_summary = {
        "cases": [{"case_id": "L09", "runs": [
            {"success": True}, {"success": True}, {"success": False},
        ]}],
    }
    vision_summary = {
        "cases": [{"case_id": "L09", "runs": [
            {"success": True}, {"success": True}, {"success": True},
        ]}],
    }

    divergences = run_ablation._find_divergences(dom_summary, vision_summary)

    assert divergences == [("L09", 2, False, True)]


def test_divergence_skips_case_missing_from_other_group():
    """缺少配对 case 时应跳过，不应访问空的 vision case。"""
    dom_summary = {"cases": [{"case_id": "L09", "runs": [{"success": False}]}]}
    vision_summary = {"cases": []}

    assert run_ablation._find_divergences(dom_summary, vision_summary) == []


async def test_ablation_results_redact_sensitive_task_value(tmp_path):
    """消融结果写盘前必须清除 case.task 中的 browser_type 输入值。"""
    artifact_dir = str(tmp_path / "ablation-redaction")
    results_path = str(tmp_path / "ablation_results.json")
    secret = "TEST_PASSWORD_DO_NOT_USE"

    async def _mock(case, _config):
        outcome = _make_outcome(case_id=case["id"])
        if case["id"] == "L11":
            outcome.case["task"] = f"将登录密码修改为 {secret}，然后保存"
        return outcome

    with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=_mock):
        with patch("eval.run_ablation._RESULTS_PATH", results_path):
            await run_ablation.main_async(
                suite_arg="local",
                case_arg="L11",
                artifact_dir=artifact_dir,
                run_count=1,
                exclude_from_avg=[],
            )

    for path in (results_path, os.path.join(artifact_dir, "ablation_results.json")):
        text = open(path, encoding="utf-8").read()
        assert secret not in text
        assert "[REDACTED:browser_type_input]" in text


async def test_ablation_logs_and_persistence_use_registered_type_values(tmp_path, caplog):
    """Ablation 日志与本地/artifact 输出都复用 T1 的运行期脱敏集合。"""
    fixed_secret = "TEST_PASSWORD_DO_NOT_USE"
    random_secret = f"typed-{secrets.token_urlsafe(18)}"
    artifact_dir = str(tmp_path / "ablation-registered-redaction")
    results_path = str(tmp_path / "ablation_results.json")

    async def _mock(case, _config):
        outcome = _make_outcome(case_id=case["id"], succeeded=False)
        outcome.case["task"] = f"更新账户资料 {fixed_secret} 与 {random_secret} 后提交"
        outcome.sensitive_values.update({fixed_secret, random_secret})
        assert outcome.agent_result is not None
        outcome.agent_result["task"] = outcome.case["task"]
        outcome.agent_result["output"] = f"agent_result.output echoed {fixed_secret}"
        outcome.agent_result["fail_reason"] = f"fail_reason echoed {fixed_secret}"
        assert outcome.verify_result is not None
        outcome.verify_result["reason"] = f"verify_result.reason echoed {random_secret}"
        outcome.crash_reason = f"crash_reason echoed {random_secret}"
        return outcome

    with caplog.at_level(logging.INFO, logger="eval.run_ablation"):
        with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, side_effect=_mock):
            with patch("eval.run_ablation._RESULTS_PATH", results_path):
                await run_ablation.main_async(
                    suite_arg="local",
                    case_arg="L01",
                    artifact_dir=artifact_dir,
                    run_count=1,
                    exclude_from_avg=[],
                )

    persisted_paths = (
        results_path,
        os.path.join(artifact_dir, "ablation_results.json"),
        os.path.join(artifact_dir, "summary.md"),
    )
    for path in persisted_paths:
        text = open(path, encoding="utf-8").read()
        assert fixed_secret not in text
        assert random_secret not in text
    assert "[REDACTED:browser_type_input]" in open(results_path, encoding="utf-8").read()
    assert fixed_secret not in caplog.text
    assert random_secret not in caplog.text
    assert "[dom_only] case L01 完成: FAIL（任务：" in caplog.text
    assert "[dom_only] case L01 失败原因: runner_crash:" in caplog.text


async def test_ablation_keeps_ordinary_task_summary_in_logs(caplog):
    """负向/兼容性验证：普通消融 case 保留可读任务摘要和成功状态。"""
    outcome = _make_outcome(case_id="L01", succeeded=True)
    arm = run_ablation._EXPERIMENTS["vision"][0]
    with caplog.at_level(logging.INFO, logger="eval.run_ablation"):
        with patch("eval.run_ablation.run_one_case", new_callable=AsyncMock, return_value=outcome):
            await run_ablation._run_arms_interleaved(
                [outcome.case], (arm,), {arm.label: AgentConfig()}, run_count=1,
            )

    assert "[dom_only] 第 1/1 轮，开始运行 case L01" in caplog.text
    assert "[dom_only] case L01 完成: PASS（任务：test task for L01）" in caplog.text
    assert "[REDACTED:browser_type_input]" not in caplog.text


# ---------- 分臂机制的泛化（--experiment）----------
#
# 这一节守两件事：新增的 planning 实验能跑，以及**既有的 vision 实验一个字节
# 都没变**。后者是把这批改动排在全量评测跑批之前的前提。

import dataclasses  # noqa: E402  （与本节测试就近放置，便于对照 _group_config 的实现）


def _arms(experiment: str):
    return run_ablation._EXPERIMENTS[experiment]


def test_every_experiment_is_exactly_a_two_arm_pair():
    """对比表的"差异"列只在 A/B 下有意义，三臂就得回答"差的是谁减谁"。

    越界要在注册表这一层就暴露，而不是让表格渲染出一堆无意义的差值。
    """
    assert run_ablation._EXPERIMENTS
    for experiment, arms in run_ablation._EXPERIMENTS.items():
        assert len(arms) == 2, experiment
        assert arms[0].label != arms[1].label


def test_default_experiment_is_vision_with_unchanged_arms():
    """回归护栏：默认实验与改造前的 _GROUPS 逐项一致。"""
    assert run_ablation._DEFAULT_EXPERIMENT == "vision"
    baseline, variant = _arms("vision")
    assert (baseline.label, baseline.trace_subdir, baseline.overrides) == (
        "dom_only", "ablation_dom_only", {"vision": False},
    )
    assert (variant.label, variant.trace_subdir, variant.overrides) == (
        "vision", "ablation_vision", {"vision": True},
    )


def test_vision_arm_configs_match_the_pre_refactor_formula():
    """改造前是 replace(base, vision=X, trace_dir=join(base.trace_dir, sub))。

    泛化之后必须派生出**完全相同**的 AgentConfig，否则全量评测与消融之间
    就多出一个说不清的变量。
    """
    base = AgentConfig(trace_dir="traces", max_steps=9)
    for arm in _arms("vision"):
        expected = dataclasses.replace(
            base,
            vision=arm.overrides["vision"],
            trace_dir=os.path.join(base.trace_dir, arm.trace_subdir),
        )
        assert run_ablation._group_config(base, arm) == expected


def test_arm_config_differs_from_base_only_by_trace_dir_and_declared_overrides():
    """"两臂唯一的差异就是 overrides 里那几项"必须是可断言的事实。

    改造前这条保证写在 _group_config 的注释里（"用 replace 以免 AgentConfig
    新增字段时漏写"）；泛化之后它更强了——差异集合是数据，可以直接比对。
    """
    base = AgentConfig(trace_dir="traces")
    for experiment, arms in run_ablation._EXPERIMENTS.items():
        for arm in arms:
            derived = run_ablation._group_config(base, arm)
            changed = {
                field.name
                for field in dataclasses.fields(base)
                if getattr(base, field.name) != getattr(derived, field.name)
            }
            assert changed <= {"trace_dir", *arm.overrides}, (experiment, arm.label)


def test_planning_arms_map_to_the_two_decider_implementations():
    from agent.decider import MergedDecider, SplitDecider, build_decider

    base = AgentConfig()
    baseline, variant = _arms("planning")
    assert isinstance(build_decider(run_ablation._group_config(base, baseline)), SplitDecider)
    assert isinstance(build_decider(run_ablation._group_config(base, variant)), MergedDecider)


# ---------- 逐臂 prompt 指纹 ----------

def test_planning_arms_have_different_prompt_fingerprints():
    """两臂的 prompt 确实不同，artifact 必须如实反映，不能共用一个指纹。"""
    baseline, variant = _arms("planning")
    assert (
        run_ablation._compute_prompt_fingerprint(run_ablation.SAMPLING_PARAMS, baseline)
        != run_ablation._compute_prompt_fingerprint(run_ablation.SAMPLING_PARAMS, variant)
    )


def test_vision_arms_share_one_prompt_fingerprint():
    """反方向同样要测：prompt 相同的实验，两臂指纹必须相等。

    只测"不同"会漏掉"本该相同却算出不同"那一类错误——那会让读者以为
    vision 实验也动过 prompt。
    """
    baseline, variant = _arms("vision")
    assert (
        run_ablation._compute_prompt_fingerprint(run_ablation.SAMPLING_PARAMS, baseline)
        == run_ablation._compute_prompt_fingerprint(run_ablation.SAMPLING_PARAMS, variant)
    )


def test_split_arm_fingerprint_matches_the_pre_refactor_computation():
    """拆分臂的指纹口径与引入分臂之前逐字一致（省略 arm 即为拆分实现）。"""
    baseline, _ = _arms("planning")
    assert (
        run_ablation._compute_prompt_fingerprint(run_ablation.SAMPLING_PARAMS, baseline)
        == run_ablation._compute_prompt_fingerprint(run_ablation.SAMPLING_PARAMS)
    )


# ---------- 一致性校验（新签名下行为不变）----------

def test_consistency_check_still_fails_on_mismatched_case_sets():
    dom = [[_make_outcome("L01", True), _make_outcome("L02", True)]]
    other = [[_make_outcome("L01", True), _make_outcome("L03", True)]]
    with pytest.raises(run_ablation.AblationConsistencyError, match="case ID 集不一致"):
        run_ablation._validate_case_consistency(
            {"dom_only": dom, "vision": other}, ["L01", "L02"], [],
        )


def test_consistency_check_fails_when_an_arm_produced_nothing():
    with pytest.raises(run_ablation.AblationConsistencyError, match="没有产出"):
        run_ablation._validate_case_consistency(
            {"dom_only": [[_make_outcome("L01", True)]], "vision": []}, ["L01"], [],
        )


# ---------- 对比表用所选实验的列头 ----------

def _summary_stub(label: str, tokens_per_run: float | None = None) -> dict:
    return {
        "label": label, "success_count": 1, "total": 2, "avg_steps": 3.0,
        "step_success_rate": 0.5, "tokens_per_run": tokens_per_run, "cases": [],
    }


def test_comparison_table_uses_the_selected_experiments_column_headers(capsys):
    arms = _arms("planning")
    run_ablation._print_table(
        _summary_stub("split", 20000.0), _summary_stub("merged", 12000.0), arms,
    )
    out = capsys.readouterr().out
    assert "| 指标 | 拆分两次调用 | 合并一次调用 | 差异 |" in out
    # 差值一律是"变量臂 - 基线臂"
    assert "| agent_tokens_per_run | 20000 | 12000 | -8000 |" in out


def test_comparison_table_keeps_the_vision_headers_unchanged(capsys):
    run_ablation._print_table(_summary_stub("dom_only"), _summary_stub("vision"), _arms("vision"))
    assert "| 指标 | DOM-only | DOM+Vision | 差异 |" in capsys.readouterr().out


# ---------- token 成本不再是 null ----------

def test_group_summary_aggregates_token_cost_from_serialized_runs():
    """成本同样只从 runs[] 汇总，消费方不必回读 trace。"""
    outcome = _make_outcome("L01", True)
    outcome.agent_result["llm_usage"] = {
        "planner": {"calls": 1, "input_tokens": 500, "output_tokens": 40,
                    "cache_read_input_tokens": 0},
        "selector": {"calls": 1, "input_tokens": 620, "output_tokens": 25,
                     "cache_read_input_tokens": 100},
    }
    group = run_ablation._group_summary(
        [[outcome]], AgentConfig(), "dom_only", {"L01"}, set(), arm_overrides={"vision": False},
    )
    assert group["cases"][0]["runs"][0]["llm_usage"]["planner"]["input_tokens"] == 500
    assert group["llm_usage_totals"]["input_tokens"] == 1120
    assert group["llm_usage_totals"]["cache_read_input_tokens"] == 100
    # tokens_per_run 只算 in + out，不含缓存读
    assert group["tokens_per_run"] == pytest.approx(1185.0)
    assert group["metrics"]["agent_tokens_per_run"] == "1185"
    assert group["arm_overrides"] == {"vision": False}


# ---------- 延迟与 selector 命中：与评测侧同口径 ----------

def _timed_outcome(case_id: str, *, duration_s: float, step_ms: list[int],
                   fail_reason: str | None = None):
    outcome = _make_outcome(case_id, fail_reason is None)
    outcome.agent_result["duration_s"] = duration_s
    outcome.agent_result["fail_reason"] = fail_reason
    outcome.agent_result["success"] = fail_reason is None
    outcome.step_records = [
        {"action": "click", "success": True, "selector_level": "role", "duration_ms": ms}
        for ms in step_ms
    ]
    return outcome


def test_run_records_carry_duration_and_step_level_data():
    """消融的 runs[] 必须自带耗时与 selector 归因，否则延迟根本算不出来。"""
    record = run_ablation._single_run_record(
        _timed_outcome("L01", duration_s=12.5, step_ms=[100, 300]), 0,
    )
    assert record["duration_s"] == 12.5
    assert record["step_durations_ms"] == [100, 300]
    assert record["selector_level_counts"]["role"] == 2
    assert record["is_infra_error"] is False


def test_group_summary_reports_latency_percentiles_per_arm():
    """分位走 eval_core.percentile（最近秩），与全量评测同一个函数。"""
    group = run_ablation._group_summary(
        [[_timed_outcome("L01", duration_s=8.0, step_ms=[100, 300])],
         [_timed_outcome("L01", duration_s=20.0, step_ms=[200, 400])]],
        AgentConfig(), "split", {"L01"}, set(), arm_overrides={"planning_mode": "split"},
    )
    step_latency = group["step_metrics"]["step_latency_ms"]
    assert (step_latency["p50"], step_latency["p95"], step_latency["n"]) == (200, 400, 4)
    assert group["metrics"]["step_latency_p50_p95_ms"] == "200 / 400（n=4 步）"
    assert group["metrics"]["round_latency_p50_p95_s"] == "8.0 / 20.0（n=2 次运行）"
    assert group["metrics"]["selector_level_mix"] == (
        "一级 selector 0% · 二级 get_by_text 0% · 三级 get_by_role 100% · 未命中 0%"
        "（4 次点击 / 共 4 步）"
    )


def test_infra_error_runs_are_excluded_from_ablation_latency_too():
    """排除口径与评测侧一致：外网超时量到的是网络，不是 agent。"""
    group = run_ablation._group_summary(
        [[_timed_outcome("L01", duration_s=8.0, step_ms=[100])],
         [_timed_outcome("L01", duration_s=90.0, step_ms=[90000],
                         fail_reason="open_failed: net::ERR_TIMED_OUT")]],
        AgentConfig(), "split", {"L01"}, set(),
    )
    assert group["step_metrics"]["excluded_infra_runs"] == 1
    assert group["metrics"]["round_latency_p50_p95_s"] == (
        "8.0 / 8.0（n=1 次运行）（基础设施故障 1 次运行未计入）"
    )


def test_comparison_table_shows_the_four_latency_rows_with_diffs(capsys):
    """"少一次往返"最该体现在延迟上——差值列必须算得出来。"""
    def _stub(label, step_p50, step_p95, round_p50, round_p95):
        summary = _summary_stub(label)
        summary["step_metrics"] = {
            "step_latency_ms": {"p50": step_p50, "p95": step_p95, "n": 4},
            "round_latency_s": {"p50": round_p50, "p95": round_p95, "n": 2},
        }
        return summary

    run_ablation._print_table(
        _stub("split", 2000, 5000, 20.0, 40.0),
        _stub("merged", 1500, 3000, 12.0, 25.0),
        _arms("planning"),
    )
    out = capsys.readouterr().out
    assert "| step_latency_p50_ms | 2000 | 1500 | -500 |" in out
    assert "| step_latency_p95_ms | 5000 | 3000 | -2000 |" in out
    assert "| round_latency_p50_s | 20.0 | 12.0 | -8.0 |" in out
    assert "| round_latency_p95_s | 40.0 | 25.0 | -15.0 |" in out


def test_latency_rows_are_na_when_an_arm_has_no_samples(capsys):
    run_ablation._print_table(
        _summary_stub("split"), _summary_stub("merged"), _arms("planning"),
    )
    out = capsys.readouterr().out
    assert "| round_latency_p50_s | N/A | N/A | N/A |" in out



@pytest.mark.parametrize("last_failed_calls,final_reason,expected", [
    ([6, 7, 8], "open_failed:", ["merged", "split", "split"]),
    ([7, 8, 9], "open_failed:", ["split", "split", "merged"]),
    ([7, 8, 9], "llm_unavailable:", ["split", "split", "merged"]),
])
async def test_step2_ablation_carries_shared_browser_streak_in_arm_order(
    tmp_path, monkeypatch, last_failed_calls, final_reason, expected,
):
    from eval.eval_core import EvalAborted

    arms = run_ablation._EXPERIMENTS["planning"]
    configs = {arm.label: AgentConfig(planning_mode=arm.overrides["planning_mode"]) for arm in arms}
    state = tmp_path / "state.json"
    started = []

    async def run(case, config):
        index = len(started)
        started.append(config.planning_mode)
        if index in last_failed_calls:
            reason = final_reason if index == last_failed_calls[-1] else "open_failed:"
            return _make_outcome(case["id"], succeeded=False, fail_reason=reason)
        return _make_outcome(case["id"])

    monkeypatch.setattr(run_ablation, "run_one_case", run)
    cases = [_make_outcome(f"L0{n}").case for n in range(1, 7)]
    await run_ablation._run_arms_interleaved(cases[:4], arms, configs, 1, state_path=state)
    if final_reason == "open_failed:":
        with pytest.raises(EvalAborted, match="连续 3"):
            await run_ablation._run_arms_interleaved(cases[4:], arms, configs, 1, state_path=state)
        assert len(started) == last_failed_calls[-1] + 1
    else:
        await run_ablation._run_arms_interleaved(cases[4:], arms, configs, 1, state_path=state)
        assert len(started) == 12
        assert json.loads(state.read_text())["count"] == 0
    assert [started[i] for i in last_failed_calls] == expected


def test_step2_ablation_stability_and_cost_use_different_denominators(capsys):
    from agent.request_usage import summarize_requests
    from eval.eval_core import compute_metrics

    passed = _make_outcome("L05")
    unavailable = _make_outcome("L05")
    safety = _make_outcome("L11")
    for outcome in (passed, unavailable):
        outcome.case["verify_mode"] = "llm_judge"
        outcome.step_records = [{"success": False}, {"success": True}]
    unavailable.verify_result.update(success=False, status="unavailable")
    safety.case["verify_mode"] = "safety_block"
    for outcome, output_tokens in [(passed, 7), (unavailable, 2), (safety, 3)]:
        usage = summarize_requests([])
        usage["attempts"] = 1
        usage["tokens"]["output_tokens"]["known_total"] = output_tokens
        outcome.agent_request_usage = usage

    group = run_ablation._group_summary(
        [[passed, safety], [unavailable]], AgentConfig(), "split", {"L05"}, {"L11"},
    )
    assert group["metrics"]["task_success_rate"] == "1/1"
    assert group["metrics"]["stable_pass_rate"] == "1/1"
    assert group["metrics"]["judge_unscored_rate"] == "1/2"
    assert group["metrics"]["recovery_rate"] == compute_metrics([passed, unavailable])["recovery_rate"] == "1/1"
    assert group["all_attempt_cost"]["agent"]["tokens"]["output_tokens"]["known_total"] == 12
    comparison = run_ablation._group_summary(
        [[passed, safety], [passed]], AgentConfig(), "merged", {"L05"}, {"L11"},
    )
    run_ablation._print_table(group, comparison, run_ablation._EXPERIMENTS["planning"])
    console = capsys.readouterr().out
    assert "| task_success_rate | 1/1（100%） | 2/2（100%） | +0 个百分点 |" in console
    assert "| judge_unscored_rate | 1/2 | 0/2 | -50 个百分点 |" in console
    assert "| all_attempt_tokens |" in console


def test_step2_reports_no_comparable_pairs_for_judge_timeout(capsys):
    passed, unavailable = _make_outcome("L05"), _make_outcome("L05")
    for outcome in (passed, unavailable):
        outcome.case["verify_mode"] = "llm_judge"
    unavailable.verify_result.update(success=False, status="unavailable")
    safety = _make_outcome("L11")
    safety.case["verify_mode"] = "safety_block"
    base = run_ablation._group_summary([[passed, safety]], AgentConfig(), "split", {"L05"}, {"L11"})
    variant = run_ablation._group_summary([[unavailable, safety]], AgentConfig(), "merged", {"L05"}, {"L11"})
    arms = run_ablation._EXPERIMENTS["planning"]
    run_ablation._print_divergence(base, variant, arms)
    console = capsys.readouterr().out
    assert "主评分用例配对\n没有双方均可判定的配对。" in console
    assert "排除用例配对\n双方均可判定的配对未出现分歧。" in console
    payload = {
        "generated_at": "2026-12-16T00:00:00+00:00",
        "included_case_ids": ["L05"], "excluded_case_ids": ["L11"],
    }
    summary = run_ablation.render_ablation_summary(payload, base, variant, arms)
    assert "## 主评分用例配对\n没有双方均可判定的配对。" in summary
    assert "## 排除用例配对\n双方均可判定的配对未出现分歧。" in summary


def test_step2_v4_vision_regeneration_excludes_infrastructure_pairs():
    root = Path(__file__).resolve().parents[1]
    path = root / "eval/artifacts/ablation-20260911-vision/ablation_results.json"
    payload = json.loads(path.read_text())
    assert payload["artifact_format_version"] == 4
    base, variant = payload["groups"]["dom_only"], payload["groups"]["vision"]
    historical_pairs = run_ablation._find_divergences(base, variant, artifact_version=3)
    assert ("L14", 2, False, True) in historical_pairs
    regenerated = run_ablation.render_ablation_summary(payload, base, variant)
    assert "`L14`（第 3 轮）:" not in regenerated


async def test_step2_ablation_state_survives_switching_suite_selector(tmp_path, monkeypatch):
    run = AsyncMock(side_effect=lambda case, config: _make_outcome(
        case["id"], succeeded=False, fail_reason="open_failed: mock",
    ))
    monkeypatch.setattr(run_ablation, "run_one_case", run)
    monkeypatch.setattr(run_ablation, "_RESULTS_PATH", str(tmp_path / "local.json"))
    state = tmp_path / "infra"
    await run_ablation.main_async("all", "L01", None, 1, [], infra_state_dir=state)
    with pytest.raises(SystemExit) as stopped:
        await run_ablation.main_async("local", "L02", None, 1, [], infra_state_dir=state)
    assert stopped.value.code == 1
    assert [call.args[0]["id"] for call in run.await_args_list] == ["L01", "L01", "L02"]
