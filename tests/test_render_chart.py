"""eval/render_chart.py 的单元测试。

重点是两条契约：
1. 图上的数字必须与 artifact 一致（走的是 eval_core 的同一批统计原语）；
2. 提交进仓库的 SVG 不得与它声明的 artifact 漂移——这条由
   test_committed_chart_matches_its_source_artifact 守着，README 上的图
   因此不可能悄悄和证据对不上。
"""

import json
import os
import re

import pytest

from eval import render_chart
from eval.resume import _digest
from eval.render_chart import (
    _PROJECT_ROOT,
    _outcomes_from_results,
    _scope_note,
    build_svg,
    compute_level_series,
    compute_suite_tally,
    render_svg,
    _text_px,
    wrap_text,
)

_COMMITTED_SVG = os.path.join(_PROJECT_ROOT, "eval", "assets", "level_curve.svg")
_SOURCE_RE = re.compile(r"<!-- source: (.+?) -->")


def _record(case_id, level, ok, run_index=1, suite="local", fail_reason=None):
    return {
        "case_id": case_id,
        "suite": suite,
        "level": level,
        "capability": "执行",
        "run_index": run_index,
        "succeeded": ok,
        "agent_result": {
            "task_id": case_id, "task": "t", "url": "http://localhost:8080/x.html",
            "success": ok, "output": "x", "steps": 3, "duration_s": 1.0,
            "fail_reason": fail_reason, "trace_dir": "traces/run-x", "last_screenshot": None,
        },
        "verify_result": {"case_id": case_id, "success": ok, "reason": "r", "confidence": 1.0},
        "crash_reason": None, "last_screenshot": None, "trace_dir": "traces/run-x",
    }


def test_level_series_counts_runs_and_stable_cases():
    results = {"cases": [
        *[_record("L01", "L1", True, r) for r in (1, 2, 3)],
        *[_record("L18", "L3", False, r) for r in (1, 2, 3)],
        *[_record("L27", "L3", r == 3, r) for r in (1, 2, 3)],
    ]}
    series = {row["level"]: row for row in compute_level_series(_outcomes_from_results(results))}
    assert series["L1"]["success"] == 3 and series["L1"]["total"] == 3
    # L3 六次运行里只过了一次；两条 case 都不是稳定通过。
    assert (series["L3"]["success"], series["L3"]["total"]) == (1, 6)
    assert (series["L3"]["stable"], series["L3"]["case_count"]) == (0, 2)


def test_resume_chart_uses_frozen_case_labels_and_archived_scores(tmp_path, monkeypatch):
    cases = {
        ("local", "L01"): {"id": "L01", "level": "L1", "capability": "执行"},
        ("local", "L11"): {"id": "L11", "level": "L1", "capability": "安全"},
    }
    manifest = {
        "kind": "eval", "arms": ["default"], "git_commit": "a" * 40,
        "models": {"default": {"model": "test-model"}},
        "units": [
            {"suite": suite, "case_id": case_id, "round": round_index, "arms": ["default"],
             "case_fingerprint": _digest(case)}
            for (suite, case_id), case in cases.items()
            for round_index in range(2)
        ],
    }
    records = [
        {"suite": "local", "case_id": case_id, "run_index": 0, "arm": "default",
         "judge_status": "not_run", "score_exclusion": None, "succeeded": True}
        for case_id in ("L01", "L11")
    ]
    records[1]["agent_result"] = {"success": False}
    results = {"resume_format_version": 1, "manifest": manifest, "cases": records, "attempts": []}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    (tmp_path / "results.json").write_text(json.dumps(results))
    monkeypatch.setattr(render_chart, "_frozen_cases", lambda commit: cases)

    outcomes, provenance = render_chart._load_artifact(tmp_path)

    assert compute_suite_tally(outcomes, "local") == (2, 2, 2)
    assert compute_level_series(outcomes)[0]["total"] == 1
    assert provenance["model"] == "test-model"
    assert "计划每条 2 次（部分覆盖）" in build_svg(outcomes, provenance)

    cases[("local", "L01")]["level"] = "L2"
    with pytest.raises(ValueError, match="指纹不一致"):
        render_chart._load_artifact(tmp_path)


def test_public_suite_excluded_from_curve():
    """曲线只讲自建难度阶梯，公开网站 case 不能混进 L1 那一档。"""
    results = {"cases": [
        _record("L01", "L1", True),
        _record("P01", "L1", False, suite="public"),
    ]}
    series = compute_level_series(_outcomes_from_results(results))
    assert [(row["success"], row["total"]) for row in series] == [(1, 1)]


def test_excluded_public_cases_are_disclosed_on_the_chart():
    """排除可以，隐瞒不行：被排除的 public case 数量与成绩必须写在图上。

    一张要当证据用的图里有沉默的排除项，哪怕理由正当也像在挑数据。
    """
    results = {"cases": [
        _record("L01", "L1", True),
        _record("P01", "L1", True, suite="public"),
        _record("P02", "L1", False, suite="public"),
    ]}
    outcomes = _outcomes_from_results(results)
    note = _scope_note(compute_level_series(outcomes), compute_suite_tally(outcomes, "public"))
    assert "本地自建 1 条" in note
    assert "公开网站 2 条" in note and "1/2 通过" in note


def test_scope_note_omits_public_clause_when_no_public_cases():
    """只跑 local 时不该出现一句"公开网站 0 条"的废话。"""
    results = {"cases": [_record("L01", "L1", True)]}
    outcomes = _outcomes_from_results(results)
    note = _scope_note(compute_level_series(outcomes), compute_suite_tally(outcomes, "public"))
    assert "公开网站" not in note


def test_infra_errors_excluded_from_ratio():
    """基础设施故障不计分，口径与 summary.md 的分层表一致。"""
    results = {"cases": [
        _record("L01", "L1", True),
        _record("L13", "L1", False, fail_reason="llm_error: 连续失败 3 次"),
    ]}
    series = compute_level_series(_outcomes_from_results(results))
    assert (series[0]["success"], series[0]["total"]) == (1, 1)


def test_render_svg_is_deterministic():
    """同样的输入必须产出逐字节相同的 SVG，否则 CI 的漂移校验会永久变红。"""
    results = {"cases": [_record("L01", "L1", True, r) for r in (1, 2, 3)]}
    series = compute_level_series(_outcomes_from_results(results))
    provenance = {"generated_at": "2026-08-14T09:15:22+00:00", "model": "m",
                  "git_commit": "abc1234def", "run_count": 3}
    assert render_svg(series, provenance, "d") == render_svg(series, provenance, "d")


def test_zero_percent_level_renders_track_without_bar():
    """0% 的那一层不能画出一根 4px 圆角的小柱子冒充"有一点成绩"。"""
    results = {"cases": [_record("L18", "L3", False), _record("L01", "L1", True)]}
    series = compute_level_series(_outcomes_from_results(results))
    svg = render_svg(series, {"generated_at": "2026-08-14T00:00:00+00:00", "run_count": 1}, "d")
    assert svg.count("<path") == 1  # 只有 L1 那根柱子
    assert "0%" in svg


@pytest.mark.skipif(
    not os.path.isfile(_COMMITTED_SVG),
    reason="尚未生成基线 artifact 与图表，漂移校验暂不适用",
)
def test_committed_chart_matches_its_source_artifact():
    """提交进仓库的 SVG 必须能从它声明的 artifact 原样重建。

    README 顶部那张图是面试官看到的第一份证据；它一旦和 artifact 对不上，
    整套"数字只从 artifact 读"的说法就破了。这条测试让漂移无法悄悄发生。
    """
    with open(_COMMITTED_SVG, encoding="utf-8") as f:
        committed = f.read()
    match = _SOURCE_RE.search(committed)
    assert match, "已提交的 SVG 缺少 <!-- source: ... --> 来源标记"

    artifact_dir = os.path.join(_PROJECT_ROOT, match.group(1))
    outcomes, provenance = render_chart._load_artifact(artifact_dir)
    regenerated = build_svg(outcomes, provenance, match.group(1))
    assert regenerated == committed, (
        "eval/assets/level_curve.svg 与其来源 artifact 不一致，"
        "请重新运行 eval/render_chart.py"
    )


def test_wrap_text_never_exceeds_the_width():
    """长文案必须换行，且每一行都放得下。

    SVG 的 <text> 不换行，超出画布的部分是**静默截断**——图看上去正常，只是
    后半句没了。口径自陈恰恰是最不能被悄悄截掉的那部分文字。
    """
    note = ("统计范围：本地自建 37 条；公开网站 5 条（15/15 通过）、"
            "安全拦截 3 条（9/9 通过）不进曲线，理由见 README，"
            "另有若干条因为别的原因被排除在外")
    lines = wrap_text(note, 664, 12.5)
    assert len(lines) > 1
    assert all(_text_px(line, 12.5) <= 664 for line in lines)
    assert "".join(lines).replace(" ", "") == note.replace(" ", "")


def test_wrap_text_keeps_a_short_note_on_one_line():
    assert wrap_text("统计范围：本地自建 37 条", 664, 12.5) == ["统计范围：本地自建 37 条"]


def test_committed_chart_has_no_overflowing_text():
    """已提交的 SVG 里每一行副标题都必须在画布内。

    这条守的是"文案变长之后图上少了半句话，而没有任何测试会红"这类回归。
    """
    with open(_COMMITTED_SVG, encoding="utf-8") as f:
        svg = f.read()
    width = int(re.search(r'width="(\d+)"', svg).group(1))
    usable = width - 28 * 2
    over = [
        (t, _text_px(t, 12.5))
        for t in re.findall(r'font-size="12\.5"[^>]*>([^<]*)<', svg)
        if _text_px(t, 12.5) > usable
    ]
    assert not over, f"这些副标题行会被静默截断（可用 {usable}px）：{over}"


def test_step2_fully_unscored_level_uses_archived_verdict_after_redaction():
    record = _record("L05", "L1", False, run_index=1)
    record.update(verify_mode="llm_judge", judge_status="unavailable", score_exclusion="judge_unavailable")
    record["agent_result"]["success"] = True
    record["verify_result"]["status"] = "un[REDACTED:browser_type_input]vailable"
    series = compute_level_series(_outcomes_from_results({"cases": [record, {**record, "run_index": 2}]}))
    assert (series[0]["success"], series[0]["total"], series[0]["stable"], series[0]["case_count"]) == (0, 0, 0, 0)
    svg = render_svg(series, {"generated_at": "2026-12-16T00:00:00+00:00", "run_count": 2}, "test")
    assert ">N/A</text>" in svg
    assert "0/0 条计分轮均通过" in svg
    mixed = compute_level_series(_outcomes_from_results({"cases": [record, _record("L01", "L1", True)]}))
    assert (mixed[0]["case_count"], mixed[0]["scope_case_count"]) == (1, 2)
    assert "本地自建 2 条" in _scope_note(mixed, None)
    assert mixed[0]["judge_unscored"] == 1
    assert "Judge 无法判定 1 次" in render_svg(
        mixed, {"generated_at": "2026-12-16T00:00:00+00:00", "run_count": 1}, "test",
    )


def test_step2_chart_discloses_public_suite_without_scored_runs():
    public = _record("P01", "L1", False, suite="public")
    public.update(verify_mode="llm_judge", judge_status="unavailable", score_exclusion="judge_unavailable")
    public["agent_result"]["success"] = True
    outcomes = _outcomes_from_results({"cases": [_record("L01", "L1", True), public]})
    note = _scope_note(compute_level_series(outcomes), compute_suite_tally(outcomes, "public"))
    assert "公开网站 1 条（N/A）" in note
