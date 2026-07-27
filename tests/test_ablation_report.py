"""消融报告与可复算 artifact 的指标一致性契约。"""

import json
import re
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1]
_REPORT = _ROOT / "eval" / "ablation_report.md"
_ARTIFACT_LINK = re.compile(r"\[[^]]+]\(([^)]+/ablation_results\.json)\)")
_AVG_STEPS_ROW = re.compile(
    r"^\| avg_steps（原始均值） \| ([0-9.]+) \| ([0-9.]+) \| ([+-][0-9.]+) \|$",
    re.MULTILINE,
)


def _artifact_from_report() -> Path:
    report = _REPORT.read_text(encoding="utf-8")
    links = _ARTIFACT_LINK.findall(report)
    assert len(links) == 1, "报告必须包含唯一的 ablation_results.json artifact 链接"

    artifact = (_REPORT.parent / links[0]).resolve()
    assert artifact.is_relative_to(_ROOT.resolve()), "artifact 链接必须位于仓库内"
    assert artifact.is_file(), f"报告引用的 artifact 不存在: {artifact}"
    return artifact


def _expected_avg_steps(artifact: Path) -> tuple[str, str, str]:
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    averages = []
    for group in ("dom_only", "vision"):
        runs = [
            run
            for case in payload["groups"][group]["cases"]
            if not case["excluded"]
            for run in case["runs"]
            if run["steps"] is not None
        ]
        averages.append(sum(run["steps"] for run in runs) / len(runs))
    return f"{averages[0]:.3f}", f"{averages[1]:.3f}", f"{averages[1] - averages[0]:+.3f}"


def test_avg_steps_matches_artifact_runs():
    """报告和 summary 都必须展示由原始 runs 重算的同一 avg_steps。"""
    artifact = _artifact_from_report()
    expected = _expected_avg_steps(artifact)

    for document in (_REPORT, artifact.with_name("summary.md")):
        match = _AVG_STEPS_ROW.search(document.read_text(encoding="utf-8"))
        assert match is not None, f"{document} 缺少 avg_steps 原始均值行"
        assert match.groups() == expected
