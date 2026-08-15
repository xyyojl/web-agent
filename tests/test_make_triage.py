"""eval/make_triage.py 单元测试。

守两条最容易出事的契约：一行一个失败 run（不是一行一个 case），
以及重跑绝不覆盖已经手工填好的分诊结论。
"""

import json
import os

from eval.make_triage import _clip, _failed_step_index, build_rows, main, render_markdown


def _record(case_id, run_index, succeeded, output="x", level="L3", trace_dir=""):
    return {
        "case_id": case_id, "suite": "local", "level": level, "capability": "执行",
        "run_index": run_index, "succeeded": succeeded,
        "agent_result": {
            "task_id": case_id, "task": "t", "url": "http://localhost:8080/x.html",
            "success": succeeded, "output": output, "steps": 3, "duration_s": 1.0,
            "fail_reason": None, "trace_dir": trace_dir, "last_screenshot": None,
        },
        "verify_result": {"case_id": case_id, "success": succeeded, "reason": "r", "confidence": 1.0},
        "crash_reason": None, "last_screenshot": None, "trace_dir": trace_dir,
    }


def _artifact(tmp_path, records, **provenance_overrides):
    artifact_dir = tmp_path / "eval-20260814"
    artifact_dir.mkdir(exist_ok=True)
    (artifact_dir / "results.json").write_text(
        json.dumps({"cases": records}, ensure_ascii=False), encoding="utf-8"
    )
    provenance = {
        "generated_at": "2026-08-14T09:15:22+00:00", "model": "m", "git_commit": "abc1234",
        "run_count": 3, "vision": False, "max_steps": 15, "max_fail": 3,
    }
    provenance.update(provenance_overrides)
    (artifact_dir / "provenance.json").write_text(json.dumps(provenance), encoding="utf-8")
    return str(artifact_dir)


def test_one_row_per_failing_run_not_per_case(tmp_path):
    """0/3 的 case 占三行——三轮的现象常常不同，压成一行必然失真。"""
    records = [_record("L18", r, False) for r in (0, 1, 2)]
    rows = build_rows(_artifact(tmp_path, records))
    assert [row["run_index"] for row in rows] == ["0", "1", "2"]
    assert all(row["k_n"] == "0/3" for row in rows)


def test_passing_runs_excluded_but_counted_in_k_n(tmp_path):
    """通过的那一轮不占行，但必须体现在 k/n 里，否则看不出是间歇失败。"""
    records = [_record("L27", 0, False), _record("L27", 1, False), _record("L27", 2, True)]
    rows = build_rows(_artifact(tmp_path, records))
    assert len(rows) == 2
    assert all(row["k_n"] == "1/3" for row in rows)


def test_rows_sorted_by_case_then_run(tmp_path):
    """同一 case 的多行必须相邻，人工填 A/B 时才看得出是一组。"""
    records = [_record("L27", 1, False), _record("L18", 2, False), _record("L27", 0, False)]
    rows = build_rows(_artifact(tmp_path, records))
    assert [(row["case_id"], row["run_index"]) for row in rows] == [
        ("L18", "2"), ("L27", "0"), ("L27", "1"),
    ]


def test_verdict_columns_are_left_blank(tmp_path):
    """分诊结论 / failure_id / 根因猜测 三列必须留空由人填。"""
    md = render_markdown(
        build_rows(_artifact(tmp_path, [_record("L18", 0, False)])),
        "eval/artifacts/eval-20260814",
        {"generated_at": "2026-08-14T09:15:22+00:00", "run_count": 3},
    )
    data_row = [line for line in md.splitlines() if line.startswith("| L18 ")][0]
    assert data_row.rstrip().endswith("|  |  |  |")


def test_existing_file_is_never_overwritten(tmp_path, monkeypatch, capsys):
    """重跑不得冲掉手工填写的内容——已存在就写 .new 旁路文件。"""
    artifact_dir = _artifact(tmp_path, [_record("L18", 0, False)])
    out_path = tmp_path / "triage.md"
    out_path.write_text("# 已经人工填过 A/B 的版本", encoding="utf-8")

    monkeypatch.setattr(
        "sys.argv", ["make_triage.py", "--artifact-dir", artifact_dir, "--out", str(out_path)]
    )
    main()

    assert out_path.read_text(encoding="utf-8") == "# 已经人工填过 A/B 的版本"
    assert os.path.isfile(str(out_path) + ".new")
    assert "未覆盖" in capsys.readouterr().out


def test_no_failed_step_is_stated_explicitly(tmp_path):
    """「7 步全成功但任务仍失败」本身是重要现象，不能留空格。"""
    assert _failed_step_index([{"step": 0, "success": True}]) == "无失败步骤"
    assert _failed_step_index([{"step": 2, "action": "click", "success": False}]) == "第 2 步（click）"


def test_cell_clipping_caps_at_80_chars_and_escapes_pipes():
    """80 字符硬上限；表格里的竖线必须转义，否则整行结构会散掉。"""
    assert len(_clip("字" * 200)) == 80
    assert _clip("a|b") == "a\\|b"
