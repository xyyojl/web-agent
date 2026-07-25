"""T5 Git ignore contract for temporary traces and committed Eval evidence."""

from pathlib import Path
import subprocess

import pytest


_PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _check_ignore(path: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "check-ignore", "-v", "--", path],
        cwd=_PROJECT_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def test_root_temporary_traces_remain_ignored():
    """顶层运行 trace 仍必须被忽略。"""
    result = _check_ignore("traces/some-run/trace.jsonl")

    assert result.returncode == 0
    assert "/traces/" in result.stdout


@pytest.mark.parametrize(
    "path",
    [
        "eval/artifacts/eval-20260725/summary.md",
        "eval/artifacts/eval-20260725/traces/L01/trace.jsonl",
        "eval/artifacts/eval-20260725/traces/L11/report.json",
    ],
)
def test_dated_eval_artifact_files_are_not_ignored(path: str):
    """可提交 artifact 的根文件与归档 trace 均不得命中忽略规则。"""
    result = _check_ignore(path)

    assert result.returncode == 1
    assert result.stdout == ""
