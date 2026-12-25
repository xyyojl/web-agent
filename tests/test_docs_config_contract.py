"""运行配置、文档与当前 artifact provenance 的口径契约。"""

import json
import re
from pathlib import Path

from agent.config import AgentConfig
from eval.render_chart import _load_artifact, compute_level_series


_ROOT = Path(__file__).resolve().parents[1]
_README = _ROOT / "README.md"
_TECH_SPEC = _ROOT / "docs" / "tech-spec.md"
_ARCH_DESIGN = _ROOT / "docs" / "arch-design.md"
_PRD = _ROOT / "docs" / "prd.md"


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


def test_readme_links_one_evaluation_artifact_and_distinguishes_models():
    """README 的报告、溯源与图表必须来自同一份评测归档。"""
    readme = _README.read_text(encoding="utf-8")
    report_link = re.search(r"\[汇总报告\]\((eval/artifacts/eval-\d{8})/summary\.md\)", readme)
    provenance_link = re.search(
        r"\[运行溯源\]\((eval/artifacts/eval-\d{8})/(provenance|manifest)\.json\)", readme
    )
    chart_link = re.search(r'<img\s+src="(eval/assets/level_curve\.svg)"', readme)
    assert report_link is not None, "README 缺少评测汇总报告链接"
    assert provenance_link is not None, "README 缺少评测运行溯源链接"
    assert chart_link is not None, "README 缺少分层评测图表"

    chart = (_ROOT / chart_link.group(1)).read_text(encoding="utf-8")
    chart_source = re.search(r"<!-- source: (.+?) -->", chart)
    assert chart_source is not None, "分层评测图表缺少来源标记"
    assert report_link.group(1) == provenance_link.group(1) == chart_source.group(1)

    artifact = _ROOT / provenance_link.group(1)
    assert (artifact / "summary.md").is_file()
    results = json.loads((artifact / "results.json").read_text(encoding="utf-8"))
    assert provenance_link.group(2) == ("manifest" if "resume_format_version" in results else "provenance")
    outcomes, provenance = _load_artifact(str(artifact))
    date = artifact.name.removeprefix("eval-")
    eval_date = f"{date[:4]}-{date[4:6]}-{date[6:]}"

    assert f"默认模型为 `{AgentConfig().model}`" in readme
    assert f"{eval_date} 的评测使用 `{provenance['model']}`" in readme
    alt = "，".join(f"{row['level']} {row['success']}/{row['total']}" for row in compute_level_series(outcomes))
    assert f'alt="{eval_date} 本地任务分层成功率：{alt}"' in readme


_CASE_SCHEMA = _ROOT / "eval" / "cases" / "case_schema.md"


def _schema_field_table() -> list[tuple[str, str]]:
    """解析 case_schema.md「字段表」那一张表，返回 [(字段名, 是否必填)]。

    只取该小节内的表：文件后面还有 level / capability 两张表，它们第一列放的是
    取值而不是字段名，混进来会把契约校验变成噪声。
    """
    text = _CASE_SCHEMA.read_text(encoding="utf-8")
    section = text.split("## 字段表", 1)[1].split("\n## ", 1)[0]
    rows = []
    for line in section.splitlines():
        match = re.match(r"^\|\s*`([^`]+)`\s*\|\s*([^|]+?)\s*\|", line)
        if match:
            rows.append((match.group(1), match.group(2)))
    return rows


def test_eval_case_typeddict_mirrors_the_case_schema_field_table():
    """Contract：`EvalCase` 的字段必须与 case_schema.md 的字段表逐项一致。

    两者漂开过一次——文档补了 level / capability / expected_failure_mode，
    TypedDict 停在前 8 个字段，靠文件末尾一段说明"暂不同步"来掩盖。说明会过期，
    测试不会。
    """
    from agent.types import EvalCase

    documented = [name for name, _ in _schema_field_table()]
    assert documented, "未能从 case_schema.md 解析出字段表"
    assert list(EvalCase.__annotations__) == documented


def test_fields_documented_as_mandatory_are_required_in_the_typeddict():
    """Contract：文档标「必填=是」的字段，在 TypedDict 里不能是 NotRequired。"""
    from agent.types import EvalCase

    mandatory = {name for name, required in _schema_field_table() if required == "是"}
    assert mandatory, "字段表里没有任何必填字段，解析多半出错了"
    assert mandatory <= set(EvalCase.__required_keys__)
