"""PR trace 归档理由门禁的正向、负向和回归测试。"""

import importlib.util
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / ".github" / "scripts" / "check_artifact_archive_rationale.py"
_SPEC = importlib.util.spec_from_file_location("archive_rationale", _SCRIPT)
assert _SPEC is not None
assert _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)


def _rationale(case_ids: str, *, screenshots: str = "Yes - Review screenshots") -> str:
    return f"""## Artifact archive rationale

- Archived case IDs: {case_ids}
- Archive necessity: Preserve representative review and safety evidence.
- Includes screenshots: {screenshots}
- Robots/ToS and third-party data risk checked: Yes - Local fixtures contain no third-party data.
"""


def test_trace_change_requires_rationale():
    """负向：修改归档 trace 但缺少理由必须失败。"""
    errors = _MODULE.rationale_errors(
        ["eval/artifacts/eval-20260727/traces/L01/trace.jsonl"], ""
    )

    assert errors == ["missing required PR section: ## Artifact archive rationale"]


def test_trace_change_accepts_matching_complete_rationale():
    """正向：case ID 与变更目录一致且四项理由完整时通过。"""
    changed_files = [
        "eval/artifacts/eval-20260727/traces/L01/trace.jsonl",
        "eval/artifacts/eval-20260727/traces/L03/step-001.png",
        "eval/artifacts/eval-20260727/traces/L11/report.json",
    ]

    assert _MODULE.rationale_errors(changed_files, _rationale("L01, L03, L11")) == []


def test_wrong_trace_case_id_is_rejected():
    """负向：不存在或错误的 case ID 不得替代真实变更目录。"""
    errors = _MODULE.rationale_errors(
        ["eval/artifacts/eval-20260727/traces/L11/trace.jsonl"],
        _rationale("X99"),
    )

    assert errors == ["Archived case IDs must exactly match changed trace cases: L11"]


def test_missing_or_extra_trace_case_id_is_rejected():
    """负向：漏填或额外的 case ID 都不得通过集合匹配。"""
    changed_files = [
        "eval/artifacts/eval-20260727/traces/L01/trace.jsonl",
        "eval/artifacts/eval-20260727/traces/L03/report.json",
    ]

    for case_ids in ("L01", "L01, L03, L11"):
        assert _MODULE.rationale_errors(changed_files, _rationale(case_ids)) == [
            "Archived case IDs must exactly match changed trace cases: L01, L03"
        ]


def test_yes_or_no_without_explanation_is_rejected():
    """负向：截图与风险字段不能只填写 Yes/No。"""
    errors = _MODULE.rationale_errors(
        ["eval/artifacts/eval-20260727/traces/L11/trace.jsonl"],
        _rationale("L11", screenshots="Yes").replace(
            "Yes - Local fixtures contain no third-party data.", "No"
        ),
    )

    assert errors == [
        "Includes screenshots must be Yes/No followed by an explanation",
        "Robots/ToS and third-party data risk checked must be Yes/No followed by an explanation",
    ]


def test_template_placeholders_are_rejected():
    """负向：仅保留 PR 模板注释占位符不得通过。"""
    template = (_ROOT / ".github" / "pull_request_template.md").read_text(
        encoding="utf-8"
    )
    errors = _MODULE.rationale_errors(
        ["eval/artifacts/eval-20260727/traces/L11/trace.jsonl"], template
    )

    assert errors == [
        "Archived case IDs must be a unique comma-separated case ID list",
        "missing rationale value: Archive necessity",
        "Includes screenshots must be Yes/No followed by an explanation",
        "Robots/ToS and third-party data risk checked must be Yes/No followed by an explanation",
    ]


def test_regular_pr_does_not_require_rationale():
    """回归：不修改归档 trace 的普通 PR 不应被拦截。"""
    assert _MODULE.rationale_errors(["agent/browser_tools.py"], "") == []
