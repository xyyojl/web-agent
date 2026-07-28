"""运行配置、文档与当前 artifact provenance 的口径契约。"""

import json
import re
from pathlib import Path

from agent.config import AgentConfig


_ROOT = Path(__file__).resolve().parents[1]
_README = _ROOT / "README.md"
_TECH_SPEC = _ROOT / "docs" / "tech-spec.md"
_ARCH_DESIGN = _ROOT / "docs" / "arch-design.md"
_PRD = _ROOT / "docs" / "prd.md"
_PROVENANCE = _ROOT / "eval" / "artifacts" / "eval-20260727" / "provenance.json"


def test_docs_match_observation_text_default():
    """文档中的 obs_text_limit 默认值必须来自 AgentConfig。"""
    limit = AgentConfig().obs_text_limit

    assert f"默认最多 {limit} 字" in _README.read_text(encoding="utf-8")
    assert f"obs_text_limit:   int   = {limit}" in _TECH_SPEC.read_text(encoding="utf-8")
    assert f"默认最多 {limit} 字" in _ARCH_DESIGN.read_text(encoding="utf-8")
    assert f"可见文本前 {limit} 字" in _PRD.read_text(encoding="utf-8")
    assert f"WEBAGENT_OBS_TEXT_LIMIT={limit}" in _TECH_SPEC.read_text(encoding="utf-8")

    for document in (_README, _PRD, _TECH_SPEC, _ARCH_DESIGN):
        assert not re.search(r"1\s*[~–-]\s*2k\s*token", document.read_text(encoding="utf-8"))


def test_readme_distinguishes_default_and_artifact_model():
    """README 必须区分默认模型配置与 artifact 的历史实际模型。"""
    provenance = json.loads(_PROVENANCE.read_text(encoding="utf-8"))
    readme = _README.read_text(encoding="utf-8")

    assert f"`{AgentConfig().model}`" in readme
    assert f"`{provenance['model']}`" in readme
    assert "eval/artifacts/eval-20260727/provenance.json" in readme
    assert f"`generated_at`: `{provenance['generated_at']}`" in readme
