"""消融报告与可复算 artifact 的发布前一致性契约。"""

import json
import re
from pathlib import Path

import pytest


_ROOT = Path(__file__).resolve().parents[1]
# vision 实验的报告；下面那批断言写死了 dom_only/vision 两个分臂与它的表格文字。
_REPORT = _ROOT / "eval" / "ablation_report_vision.md"
# 每个消融实验一份报告，文件名与实验对应。通用契约对全部报告生效，
# 逐实验的细节断言只写在该实验自己的测试里。
_ALL_REPORTS = sorted((_ROOT / "eval").glob("ablation_report_*.md"))
_ARTIFACT_LINK = re.compile(r"\[[^]]+]\(([^)]+/ablation_results[.]json)\)")
# case ID 一律两位数（L01–L45），而 L1/L2/L3 是难度层标签。只认两位以上，
# 否则报告里提一句「L3 层」就会被当成不存在的 case ID 而误报。
_CASE_ID = re.compile(r"\bL\d{2,}\b")
_CASE_ID_RANGE = re.compile(r"\b(L)(\d+)\s*[-–]\s*(L)(\d+)\b")
# 差异列有两种写法：原始计数差（两臂分母相同的旧报告）与百分点差（分母可以不同时
# 唯一说得通的写法）。两种都校验，但校验的算式不同。
_TASK_SUCCESS_ROW = re.compile(
    r"^\| task_success_rate \| (\d+)/(\d+)（[0-9.]+%） \| (\d+)/(\d+)（[0-9.]+%） \|"
    r" ([+-]\d+)( 个百分点)? \|$",
    re.MULTILINE,
)
_AVG_STEPS_ROW = re.compile(
    r"^\| avg_steps（原始均值） \| ([0-9.]+) \| ([0-9.]+) \| ([+-][0-9.]+) \|$",
    re.MULTILINE,
)


def _artifact_of(report_path: Path) -> Path:
    links = _ARTIFACT_LINK.findall(report_path.read_text(encoding="utf-8"))
    assert len(links) == 1, f"{report_path.name} 必须包含唯一的 ablation_results.json artifact 链接"
    artifact = (report_path.parent / links[0]).resolve()
    assert artifact.is_relative_to(_ROOT.resolve()), "artifact 链接必须位于仓库内"
    assert artifact.is_file(), f"报告引用的 artifact 不存在: {artifact}"
    return artifact


def _artifact_from_report() -> Path:
    return _artifact_of(_REPORT)


def _included_runs(payload: dict, group: str) -> list[dict]:
    return [
        run
        for case in payload["groups"][group]["cases"]
        if not case["excluded"]
        for run in case["runs"]
    ]


def _expected_avg_steps(payload: dict) -> tuple[str, str, str]:
    averages = []
    for group in ("dom_only", "vision"):
        runs = [run for run in _included_runs(payload, group) if run["steps"] is not None]
        averages.append(sum(run["steps"] for run in runs) / len(runs))
    return f"{averages[0]:.3f}", f"{averages[1]:.3f}", f"{averages[1] - averages[0]:+.3f}"


def _explicit_case_ids(report: str) -> set[str]:
    case_ids = set(_CASE_ID.findall(report))
    for prefix, start, end_prefix, end in _CASE_ID_RANGE.findall(report):
        assert prefix == end_prefix, "case ID 范围的前缀必须一致"
        assert len(start) == len(end), "case ID 范围的数字宽度必须一致"
        start_num, end_num = int(start), int(end)
        assert start_num <= end_num, "case ID 范围必须递增"
        case_ids.update(
            f"{prefix}{number:0{len(start)}d}"
            for number in range(start_num, end_num + 1)
        )
    return case_ids


def _validate_report_case_ids(report: str, payload: dict) -> None:
    missing = _explicit_case_ids(report) - set(payload["case_ids"])
    assert not missing, f"报告提到但 artifact 不存在的 case ID: {sorted(missing)}"


def test_report_metrics_match_artifact_runs():
    """报告和 summary 都必须展示由原始 runs 重算的发布指标。"""
    artifact = _artifact_from_report()
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    expected_avg = _expected_avg_steps(payload)
    report = _REPORT.read_text(encoding="utf-8")
    summary = artifact.with_name("summary.md").read_text(encoding="utf-8")

    for document in (report, summary):
        match = _AVG_STEPS_ROW.search(document)
        assert match is not None, "报告或 summary 缺少 avg_steps 原始均值行"
        assert match.groups() == expected_avg

    dom_runs = _included_runs(payload, "dom_only")
    vision_runs = _included_runs(payload, "vision")
    dom_scored_runs = [run for run in dom_runs if not run["is_infra_error"]]
    vision_scored_runs = [run for run in vision_runs if not run["is_infra_error"]]
    dom_step_success = sum(run["step_success_count"] for run in dom_runs)
    dom_step_total = sum(run["step_total"] for run in dom_runs)
    vision_step_success = sum(run["step_success_count"] for run in vision_runs)
    vision_step_total = sum(run["step_total"] for run in vision_runs)
    dom_success = sum(run["success"] for run in dom_scored_runs)
    vision_success = sum(run["success"] for run in vision_scored_runs)

    assert f"- **生成时间**：`{payload['generated_at']}`" in report
    assert f"- **git commit**：`{payload['git_commit']}`" in report
    assert (
        "- **prompt_fingerprint**：DOM-only 与 DOM+Vision 均为 "
        f"`{payload['prompt_fingerprints']['dom_only']}`"
    ) in report
    assert f"- **run_count_per_group**：`{payload['run_count_per_group']}`" in report
    dom_pct = dom_success / len(dom_scored_runs) * 100
    vision_pct = vision_success / len(vision_scored_runs) * 100
    assert (
        f"| task_success_rate | {dom_success}/{len(dom_scored_runs)}（{dom_pct:.1f}%） | "
        f"{vision_success}/{len(vision_scored_runs)}（{vision_pct:.1f}%） | +4 个百分点 |"
    ) in report
    assert (
        f"| step_success_rate | {dom_step_success}/{dom_step_total}（95%） | "
        f"{vision_step_success}/{vision_step_total}（98%） | +3 个百分点 |"
    ) in report
    assert (
        f"| task_success_rate | {dom_success}/{len(dom_scored_runs)}（{dom_pct:.0f}%） | "
        f"{vision_success}/{len(vision_scored_runs)}（{vision_pct:.0f}%） | +4 个百分点 |"
    ) in summary
    assert "| step_success_rate | 95% | 98% | +4% |" in summary


def test_report_case_ids_belong_to_artifact():
    """报告明确提到的 case ID 必须属于其链接 artifact 的顶层 case_ids。"""
    artifact = _artifact_from_report()
    payload = json.loads(artifact.read_text(encoding="utf-8"))

    _validate_report_case_ids(_REPORT.read_text(encoding="utf-8"), payload)


def test_unknown_report_case_id_is_rejected(tmp_path):
    """发布前 CI 必须拒绝报告中不存在于 artifact 的 case ID。"""
    temporary_report = tmp_path / "ablation_report.md"
    temporary_report.write_text("报告明确提到 L99。", encoding="utf-8")

    with pytest.raises(AssertionError, match="L99"):
        _validate_report_case_ids(
            temporary_report.read_text(encoding="utf-8"), {"case_ids": ["L01"]}
        )


# ---------- 对每一份消融报告都生效的通用契约 ----------


def _group_labels(payload: dict) -> list[str]:
    """分臂顺序取自 artifact 自身，报告的列顺序必须与它一致。

    新格式记在 arms[]，旧格式（ablation-20260730）没有该字段，退回 groups 的键序
    ——JSON 保序，那就是写入时的分臂顺序。
    """
    arms = payload.get("arms")
    if arms:
        return [arm["label"] for arm in arms]
    return list(payload["groups"])


@pytest.mark.parametrize("report_path", _ALL_REPORTS, ids=lambda p: p.name)
def test_every_report_is_pinned_to_its_artifact(report_path):
    """报告里的溯源字段与成功率必须能从它链接的 artifact 重算。"""
    payload = json.loads(_artifact_of(report_path).read_text(encoding="utf-8"))
    report = report_path.read_text(encoding="utf-8")

    assert f"- **生成时间**：`{payload['generated_at']}`" in report
    assert f"- **git commit**：`{payload['git_commit']}`" in report
    assert f"- **run_count_per_group**：`{payload['run_count_per_group']}`" in report

    labels = _group_labels(payload)
    assert len(labels) == 2, "本契约只覆盖两臂实验"
    counts = []
    for label in labels:
        # 分母只含测成了的运行，与 artifact 的 task_success_rate 同口径；
        # 早于该字段的 artifact（0730）里没有 is_infra_error，等价于全部计分。
        runs = [r for r in _included_runs(payload, label) if not r.get("is_infra_error")]
        counts.append((sum(run["success"] for run in runs), len(runs)))
    match = _TASK_SUCCESS_ROW.search(report)
    assert match is not None, f"{report_path.name} 缺少可校验的 task_success_rate 行"
    (a, b, c, d, diff, percentage_points) = match.groups()
    assert (int(a), int(b)) == counts[0], f"{report_path.name} 的基线臂成功率与 artifact 不一致"
    assert (int(c), int(d)) == counts[1], f"{report_path.name} 的变量臂成功率与 artifact 不一致"
    if percentage_points:
        assert int(diff) == round((int(c) / int(d) - int(a) / int(b)) * 100)
    else:
        assert int(diff) == counts[1][0] - counts[0][0]


@pytest.mark.parametrize("report_path", _ALL_REPORTS, ids=lambda p: p.name)
def test_every_report_only_cites_case_ids_from_its_artifact(report_path):
    """报告提到的 case ID 必须属于其 artifact 的 case_ids。"""
    payload = json.loads(_artifact_of(report_path).read_text(encoding="utf-8"))
    _validate_report_case_ids(report_path.read_text(encoding="utf-8"), payload)
