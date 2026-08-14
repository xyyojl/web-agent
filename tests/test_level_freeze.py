"""level 标签冻结清单的守护测试。

分层成功率曲线能不能当难度证据，取决于一个前提：level 是评测运行**之前**
就标好的，不是跑完之后按结果反贴的。这个前提靠声明是保证不了的，只能靠
"任何标签改动都必须显式改清单、因而必然出现在 diff 里"来保证。

test_case_labels_match_freeze_manifest 就是那道闸门。
"""

from eval.eval_core import select_cases
from eval.freeze_levels import build_manifest, diff_manifest, load_manifest, spec_sha256


def _case(**overrides):
    base = {
        "id": "L01", "task": "抓取标题", "url": "http://localhost:8080/x.html",
        "expected_output": "hello", "verify_mode": "exact",
        "level": "L1", "capability": "感知",
    }
    base.update(overrides)
    return base


def test_case_labels_match_freeze_manifest():
    """实际 case 文件必须与冻结清单一致。

    这条挂了说明有 case 的 level / capability 或题目本身被改动过。改动不被
    禁止——按证据修正分类是对的——但必须显式跑 `uv run python
    eval/freeze_levels.py --write` 重新冻结，并在 commit message 里说明理由。
    """
    problems = diff_manifest(load_manifest().get("cases", {}), build_manifest(select_cases("all")))
    assert not problems, (
        "level 标签与冻结清单不一致：\n  " + "\n  ".join(problems)
        + "\n如果是有意改动，运行 `uv run python eval/freeze_levels.py --write` 重新冻结。"
    )


def test_spec_hash_ignores_key_order():
    """hash 必须只取决于内容，否则 case 文件重排字段就会误报成改了题目。"""
    assert spec_sha256(_case()) == spec_sha256(
        {"verify_mode": "exact", "expected_output": "hello",
         "url": "http://localhost:8080/x.html", "task": "抓取标题"}
    )


def test_spec_hash_ignores_pure_annotation_fields():
    """difficulty / task_type 不参与判定，改它们不该被报成改了题目。"""
    assert spec_sha256(_case(difficulty="low")) == spec_sha256(_case(difficulty="high"))


def test_level_only_change_is_reported_without_spec_warning():
    """只改分级：报 level 变化，但不得报"这不再是同一道题"。"""
    frozen = build_manifest([_case()])
    problems = diff_manifest(frozen, build_manifest([_case(level="L3")]))
    assert problems == ["L01: level 由 L1 改为 L3"]


def test_changing_expected_output_is_reported_separately():
    """改基准值必须单独报出来——它意味着分层成绩不能跨这条改动比较。"""
    frozen = build_manifest([_case()])
    problems = diff_manifest(frozen, build_manifest([_case(expected_output="world")]))
    assert len(problems) == 1
    assert "不再是同一道题" in problems[0]


def test_added_and_retired_cases_are_both_reported():
    frozen = build_manifest([_case(id="L01"), _case(id="L29")])
    problems = diff_manifest(frozen, build_manifest([_case(id="L01"), _case(id="L36")]))
    assert any("L36" in p and "新增" in p for p in problems)
    assert any("L29" in p and "退役" in p for p in problems)
