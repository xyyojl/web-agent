import json
from urllib.parse import unquote

import pytest

from agent.request_usage import summarize_requests
from eval.eval_core import aggregate_attempt_cost
from eval import render_resume_summary as summary
from eval.resume import _digest, _result_metrics


def test_partial_planning_report_keeps_all_attempt_costs_and_archive_links(monkeypatch, tmp_path):
    manifest = {
        "experiment_id": "planner-test",
        "git_commit": "a" * 40,
        "git_dirty": False,
        "kind": "planning",
        "arms": ["split", "merged"],
        "models": {arm: {"model": "model"} for arm in ("split", "merged")},
        "units": [{"round": 0, "suite": "local", "key": "local/0/L11"}],
        "excluded_cases": ["L11"],
    }
    missing = summarize_requests([])
    missing["attempts"] = 1
    for key in ("cache_creation_input_tokens", "cache_creation_5m_tokens", "cache_creation_1h_tokens"):
        missing["tokens"][key]["unknown_attempts"] = 1
    recorded = summarize_requests([])
    recorded["attempts"] = 1
    recorded["tokens"]["cache_creation_input_tokens"]["known_total"] = 25
    recorded["tokens"]["cache_creation_5m_tokens"]["known_total"] = 25
    metered = {"agent_request_usage": recorded, "judge_request_usage": summarize_requests([])}
    interrupted = {"agent_request_usage": missing, "agent_usage_incomplete": True,
                   "judge_request_usage": None}
    dispatches = [
        {"started": 1, "ended": 2, "usage": metered},
        {"started": 3, "ended": None, "usage": interrupted},
    ]
    results = {
        "selected_slots": 0, "started_slots": 1, "planned_slots": 2,
        "not_dispatched_slots": 0, "stop_reason": "quota_exhausted",
        "complete_pairs": 0, "planned_units": 1, "cross_window_pairs": 0,
        "business_pairs": {"determinate": 0, "baseline_win": 0, "tie": 0, "variant_win": 0},
        "groups": {}, "attempts": [
            {"unit": "local/0/L11", "arm": "split", "selected": False, "dispatches": dispatches},
            {"unit": "local/0/L11", "arm": "merged", "selected": False, "dispatches": dispatches[:1]},
        ],
        "all_attempt_cost": aggregate_attempt_cost([metered, interrupted, metered]),
        "window_cost": {},
    }
    monkeypatch.setattr(summary, "_labeled_resume_records", lambda results, manifest: [])
    report = summary.render_summary(results, manifest)
    assert "部分结果 0/2" in report and "实际启动 1" in report
    assert "完整配对 0/1" in report and "停机原因 `quota_exhausted`" in report
    assert "通用池积分未提供" in report
    assert "主汇总排除用例 `L11`" in report
    assert "部分派发尚无结束时间" in report
    assert "| local/split | agent | 2 | 0 | 0 | 25（1 次未知） | 0 | 1 |" in report
    assert "| local/merged | agent | 1 | 0 | 0 | 25 | 0 | 0 |" in report
    assert "| 全部 | agent | 3 | 0 | 0 | 50（1 次未知）" in report
    assert "| local/split | agent | 25（1 次未知） | 0（1 次未知） |" in report
    assert "| local/merged | agent | 25 | 0 |" in report

    artifact = tmp_path / "archive (1)"
    artifact.mkdir()
    (artifact / "manifest.json").write_text(json.dumps(manifest))
    (artifact / "results.json").write_text(json.dumps(results))
    output = tmp_path / "reports" / "summary.md"
    monkeypatch.setattr("sys.argv", ["summary", "--artifact-dir", str(artifact), "--out", str(output)])
    summary.main()
    for label, filename in (("冻结清单", "manifest.json"), ("逐轮结果", "results.json")):
        href = output.read_text().split(f"[{label}](", 1)[1].split(")", 1)[0]
        assert "%20" in href and "%28" in href
        assert (output.parent / unquote(href)).resolve() == artifact / filename


def test_cache_write_summary_distinguishes_unreported_zero_and_no_requests():
    unreported = summarize_requests([])
    unreported["attempts"] = 2
    for key in ("cache_creation_input_tokens", "cache_creation_5m_tokens", "cache_creation_1h_tokens"):
        unreported["tokens"][key]["unknown_attempts"] = 2
    empty = summarize_requests([])
    costs = aggregate_attempt_cost([{"agent_request_usage": unreported, "judge_request_usage": empty}])

    report = "\n".join(summary._usage_lines(costs, {}))

    assert "| 全部 | agent | 2 | 0 | 0 | 未上报（2 次） | 0 | 0 |" in report
    assert "| 全部 | judge | 0 | — | — | — | — | 0 |" in report
    assert "本批次没有实报的缓存写入期限分项" in report
    assert "5 分钟" not in report and "1 小时" not in report


def test_points_must_match_archive_and_use_decimal_totals():
    results = {"selected_slots": 3, "attempts": []}
    manifest = {"experiment_id": "full-test"}
    points = {
        "experiment_id": "full-test", "cumulative_settled_slots": 3,
        "results_fingerprint": _digest(results),
        "cumulative_account_points": "0.3", "by_suite": {"local": "0.1", "public": "0.2"},
    }
    assert summary._points_lines(points, results, manifest) == [
        "通用池累计净扣减 **0.3 积分**。", "各套件积分为本地 0.1、公网 0.2。",
    ]
    with pytest.raises(ValueError, match="槽位数"):
        summary._points_lines({**points, "cumulative_settled_slots": 2}, results, manifest)
    with pytest.raises(ValueError, match="总额"):
        summary._points_lines({**points, "by_suite": {"local": "0.2"}}, results, manifest)
    with pytest.raises(ValueError, match="快照指纹"):
        summary._points_lines(points, {**results, "attempts": [{"dispatches": [{"id": "new"}]}]}, manifest)
    with pytest.raises(ValueError, match="快照指纹"):
        summary._points_lines({key: value for key, value in points.items() if key != "results_fingerprint"},
                              results, manifest)


def test_robots_skip_is_settled_without_polluting_run_metrics(monkeypatch):
    manifest = {
        "experiment_id": "public-test", "git_commit": "a" * 40, "git_dirty": False,
        "kind": "eval", "arms": ["default"], "models": {"default": {"model": "model"}},
        "units": [{"round": 0, "suite": "public", "key": f"public/0/{case_id}"}
                  for case_id in ("P01", "P02", "P03")],
        "excluded_cases": [],
    }
    ran = {
        "suite": "public", "case_id": "P01", "arm": "default", "run_index": 0,
        "level": "L1", "capability": "感知", "verify_mode": "exact",
        "succeeded": True, "score_exclusion": None, "judge_status": "not_run",
        "evidence_status": "complete", "safety_omitted_screenshots": 0,
        "agent_result": {"success": True, "steps": 1, "duration_s": 1.0},
        "had_failed_step": False, "step_success_count": 1, "step_total": 1,
    }
    skip = {**ran, "case_id": "P02", "succeeded": False, "score_exclusion": "robots_denied",
            "evidence_status": "not_dispatched", "failure_kind": "任务失败",
            "agent_result": None, "step_success_count": 0, "step_total": 0}
    records = [ran, skip]
    group = _result_metrics(records, planned_rounds=1)
    group["planned_slots"] = 3
    usage = {**summarize_requests([]), "unknown_runs": 0}
    results = {
        "planned_slots": 3, "selected_slots": 2, "started_slots": 1,
        "not_dispatched_slots": 1, "stop_reason": "paused",
        "groups": {"public/default": group}, "attempts": [
            {"unit": "public/0/P01", "arm": "default", "dispatches": [
                {"started": 1, "ended": 2, "usage": {}},
            ]},
            {"unit": "public/0/P02", "arm": "default", "dispatches": [
                {"started": None, "ended": 3, "usage": {}},
            ]},
        ],
        "all_attempt_cost": {phase: usage for phase in ("agent", "judge")}, "window_cost": {},
    }
    monkeypatch.setattr(summary, "_labeled_resume_records", lambda results, manifest: records)

    report = summary.render_summary(results, manifest)

    assert "| 已结算／计划 | 2/3 |" in report
    assert "| evidence_completeness | 1/1 |" in report
    assert "| L1 | 1 | 1 | 1/1" in report
    assert "| public | P02 | 0 | default | 未派发 | robots_denied |" in report
    assert "本 suite 的 case 全部属于" not in report
    assert "实际派发 1 次" in report
    assert "最晚于 1970-01-01T00:00:02+00:00 结束" in report
    assert "1970-01-01T00:00:03+00:00" not in report
