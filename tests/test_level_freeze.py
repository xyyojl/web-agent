"""level 标签冻结清单的守护测试。

分层成功率曲线能不能当难度证据，取决于一个前提：level 是评测运行**之前**
就标好的，不是跑完之后按结果反贴的。这个前提靠声明是保证不了的，只能靠
"任何标签改动都必须显式改清单、因而必然出现在 diff 里"来保证。

test_case_labels_match_freeze_manifest 就是那道闸门。
"""

from eval.eval_core import select_cases
from eval.freeze_levels import (
    build_manifest, diff_manifest, load_manifest, page_path, page_sha256, spec_sha256,
)


def _case(**overrides):
    base = {
        "id": "L01", "task": "抓取标题", "url": "http://localhost:8080/x.html",
        "expected_output": "hello", "verify_mode": "exact",
        "level": "L1", "capability": "感知",
    }
    base.update(overrides)
    return base


def _pages(directory, **files):
    """造一个临时的 eval/pages/ 替身，返回它的路径。"""
    directory.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (directory / name).write_text(content, encoding="utf-8")
    return str(directory)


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


# --- page_sha256：页面夹具的冻结 -------------------------------------------
#
# spec_sha256 管不到 eval/pages/。而「页面文本约束」那一类强化一个字都不改
# case 文件，却直接改变分层读数——下面几条就是那道闸门。


def test_local_cases_have_page_hash_and_public_cases_do_not():
    """本地 case 的页面在仓库里，必须有 hash；公开 case 的页面在外网，必须是 null。

    公开套件的 null 不是遗漏，它就是"这几条的页面不受本仓库控制、结果会随站点
    变化而失效"这件事在清单里的表示。
    """
    frozen = load_manifest()["cases"]
    local_ids = {case["id"] for case in select_cases("local")}
    public_ids = {case["id"] for case in select_cases("public")}
    missing = sorted(cid for cid in local_ids if frozen[cid].get("page_sha256") is None)
    assert not missing, f"这些本地 case 的页面夹具 hash 缺失：{missing}"
    assert all(frozen[cid].get("page_sha256") is None for cid in public_ids)


def test_page_change_is_reported_without_claiming_the_task_changed(tmp_path):
    """只改页面：报页面变化，且不得报"这不再是同一道题"。"""
    before = _pages(tmp_path / "a", **{"x.html": "<p>请先点击「刷新状态」</p>"})
    after = _pages(tmp_path / "b", **{"x.html": "<p>状态区</p>"})
    problems = diff_manifest(
        build_manifest([_case()], before), build_manifest([_case()], after)
    )
    assert len(problems) == 1
    assert "页面夹具内容发生了变化" in problems[0]
    assert "不再是同一道题" not in problems[0]


def test_missing_page_file_is_reported_rather_than_silently_ignored(tmp_path):
    """夹具文件被删掉或改名，必须报出来——静默吞掉等于让 case 坏着跑。"""
    have = _pages(tmp_path / "have", **{"x.html": "<p>ok</p>"})
    gone = _pages(tmp_path / "gone")
    problems = diff_manifest(
        build_manifest([_case()], have), build_manifest([_case()], gone)
    )
    assert len(problems) == 1 and "读不到" in problems[0]


def test_manifest_without_page_field_requires_rebaseline():
    """旧清单（没有 page_sha256 这个键）必须提示重新冻结，不能当成"没变化"。"""
    stored = {"L01": {"level": "L1", "capability": "感知", "spec_sha256": "x"}}
    problems = diff_manifest(stored, {"L01": dict(stored["L01"], page_sha256="y")})
    assert len(problems) == 1 and "page_sha256" in problems[0]


def test_page_path_only_accepts_local_files_directly_under_pages_dir():
    """url 必须指向本地夹具目录下的直接子文件，不接受外网地址或带目录的路径。"""
    assert page_path(_case(url="http://localhost:8080/x.html"), "/pages") == "/pages/x.html"
    assert page_path(_case(url="http://127.0.0.1:8080/x.html"), "/pages") == "/pages/x.html"
    assert page_path(_case(url="https://example.com/x.html"), "/pages") is None
    assert page_path(_case(url="http://localhost:8080/../agent/config.py"), "/pages") is None
    assert page_path(_case(url="http://localhost:8080/"), "/pages") is None


def test_page_hash_reflects_file_content(tmp_path):
    pages = _pages(tmp_path, **{"x.html": "<p>a</p>", "y.html": "<p>a</p>"})
    assert page_sha256(_case(), pages) == page_sha256(_case(url="http://localhost:8080/y.html"), pages)
    (tmp_path / "y.html").write_text("<p>b</p>", encoding="utf-8")
    assert page_sha256(_case(), pages) != page_sha256(_case(url="http://localhost:8080/y.html"), pages)
