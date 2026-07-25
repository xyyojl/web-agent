"""评审输入文档与代码基线的可追溯性 Contract。"""

import re
import subprocess
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1]
_DOCS = _ROOT / "docs"
_REVIEW_INPUTS = (
    "prd.md",
    "tech-spec.md",
    "arch-design.md",
    "design-spec.md",
    "review/review-report-round-1.md",
    "task-breakdown.md",
)
_RUNTIME_SUFFIXES = {".json", ".jsonl", ".png", ".jpg", ".jpeg"}
_REAL_SECRET_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_-]{16,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


def test_review_input_documents_and_baseline_readme_are_present():
    """正向验证：规格、首轮报告、任务拆解与基线说明均在受控目录。"""
    assert (_DOCS / "README.md").is_file()
    for name in _REVIEW_INPUTS:
        assert (_DOCS / name).is_file(), name


def test_documented_baseline_commit_is_reachable():
    """Contract：README 记录的基线必须是当前仓库可达的 commit。"""
    baseline = re.search(
        r"制定基线 commit：`([0-9a-f]{40})`",
        (_DOCS / "README.md").read_text(encoding="utf-8"),
    )
    assert baseline is not None
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", baseline.group(1), "HEAD"],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0


def test_review_inputs_are_present_in_head_history():
    """Contract：全部受控输入都必须已经被当前 HEAD 追溯。"""
    for relative_path in ("README.md", *_REVIEW_INPUTS):
        result = subprocess.run(
            ["git", "cat-file", "-e", f"HEAD:docs/{relative_path}"],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, relative_path


def test_docs_forbid_real_tokens_private_keys_and_runtime_artifacts():
    """负向验证：禁止真实 token、私钥与运行产物，允许无真实值安全占位符。"""
    files = [path for path in _DOCS.rglob("*") if path.is_file() and path.name != ".DS_Store"]
    assert all(path.suffix == ".md" for path in files)
    assert not [path for path in files if path.suffix in _RUNTIME_SUFFIXES]
    content = "\n".join(path.read_text(encoding="utf-8") for path in files)
    assert not [pattern.pattern for pattern in _REAL_SECRET_PATTERNS if pattern.search(content)]
    assert "ANTHROPIC_API_KEY=<configure-outside-repository>" in (
        _DOCS / "tech-spec.md"
    ).read_text(encoding="utf-8")
