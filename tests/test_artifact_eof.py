"""已提交评测 artifact 的 Markdown EOF 格式契约。"""

from pathlib import Path

import pytest


_ROOT = Path(__file__).resolve().parents[1]
_ARTIFACTS_DIR = _ROOT / "eval" / "artifacts"


def _artifact_markdown_paths() -> list[Path]:
    return sorted(_ARTIFACTS_DIR.rglob("*.md"))


def test_artifact_markdown_exists():
    assert _artifact_markdown_paths(), "eval/artifacts 中应至少存在一个 Markdown artifact"


@pytest.mark.parametrize("artifact", _artifact_markdown_paths())
def test_artifact_has_single_eof_newline(artifact: Path):
    content = artifact.read_bytes()

    assert content.endswith(b"\n")
    assert not content.endswith(b"\n\n")
