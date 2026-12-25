"""从评测 artifact 生成分层成功率 SVG，供 README 顶部直接引用。

    uv run python eval/render_chart.py --artifact-dir eval/artifacts/eval-20260814

设计约束（改动前先读）：

1. **数字只能来自 artifact**。本脚本把 results.json 的每条记录还原成
   CaseOutcome，再调用 eval_core 里那几个统计原语（_task_success_counts /
   _stable_pass_counts）——和 summary.md 的分层表走的是同一条代码路径。
   图和表因此在构造上就不可能对不上，不是靠人工核对保证的。

2. **输出必须确定性**。时间来自归档记录，不引入当前时间、随机数或字典序
   不稳定的遍历。CI 会重新生成一遍并 diff，
   任何不确定性都会变成永久红叉。

3. **不依赖 SVG 内的 prefers-color-scheme**。GitHub 通过 camo 代理渲染
   README 里的 <img>，媒体查询不可靠，所以整张图铺一个明确的浅色底，
   深浅色主题下都是同一张浅色卡片。

配色取自 dataviz skill 的参考调色板：单序列用 slot 1 蓝 #2a78d6，
浅色面 #fcfcfb，正文 #0b0b0b / 次要文字 #52514e。单序列不需要图例，
三根柱子共用一个色相——差异由长度表达，不由颜色表达。
"""

import argparse
from datetime import datetime, timezone
from io import BytesIO
import json
import os
import re
import subprocess
import sys
import tarfile

_PROJECT_ROOT: str = str(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from eval.eval_core import (  #（sys.path 必须先于这行执行）
    _LEVEL_ORDER,
    _runs_by_case,
    _stable_pass_counts,
    _task_success_counts,
    judge_excluded,
    outcome_from_record,
    split_level_curve_scope,
    CaseOutcome,
)
from eval.resume import _digest

# --- 视觉常量 ---------------------------------------------------------------
_SURFACE = "#fcfcfb"
_BORDER = "#e6e5e0"
_TEXT_PRIMARY = "#0b0b0b"
_TEXT_SECONDARY = "#52514e"
_SERIES = "#2a78d6"
_TRACK = "#eeede8"

_WIDTH = 720
_PAD_X = 28
_BAR_X = 92           # 柱子起点：左侧留给 level 标签
_BAR_MAX_W = 452      # 100% 对应的长度
_BAR_H = 26
_ROW_H = 62
_HEADER_H = 106
_SCOPE_LINE_H = 17   # 口径自陈换行后每多一行的行高
_FOOTER_H = 54
_CORNER = 4           # 数据端圆角


def _load_json(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _outcomes_from_results(results: dict) -> list[CaseOutcome]:
    """把 results.json 的记录还原成 CaseOutcome。

    level / capability 取自历史记录或已核验的冻结用例。判分字段交给
    outcome_from_record 处理，兼容历史记录和续跑结果。
    """
    outcomes: list[CaseOutcome] = []
    for record in results.get("cases", []):
        case = {
            "id": record.get("case_id", "?"),
            # results.json 的 suite 字段对应 EvalCase 的 type（local/public）。
            "type": record.get("suite"),
            "level": record.get("level"),
            "capability": record.get("capability"),
            "verify_mode": record.get("verify_mode"),
            "task": "",
        }
        outcomes.append(outcome_from_record(record, case, default_run_index=1))
    return outcomes


def _frozen_cases(commit: str) -> dict:
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise ValueError("续跑清单缺少完整 Git 提交号")
    try:
        contents = subprocess.check_output(
            ["git", "archive", "--format=tar", commit, "eval/cases"],
            cwd=_PROJECT_ROOT, stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError:
        raise ValueError(f"无法读取冻结提交 {commit} 的用例，请确认本地 Git 历史包含该提交") from None

    cases = {}
    with tarfile.open(fileobj=BytesIO(contents)) as archive:
        for member in archive:
            parent, _, _ = member.name.rpartition("/")
            if (not member.isfile() or not member.name.endswith(".json")
                    or parent not in ("eval/cases/local", "eval/cases/public")):
                continue
            with archive.extractfile(member) as stream:
                case = json.load(stream)
            key = (parent.rsplit("/", 1)[-1], case["id"])
            if key in cases:
                raise ValueError(f"冻结提交中存在重复用例 {key}")
            cases[key] = case
    return cases


def _labeled_resume_records(results: dict, manifest: dict) -> list[dict]:
    if results.get("resume_format_version") != 1 or manifest != results.get("manifest"):
        raise ValueError("续跑报告版本或冻结清单不匹配")
    cases = _frozen_cases(manifest["git_commit"])
    fingerprints = {key: _digest(case) for key, case in cases.items()}
    slots = set()
    for unit in manifest["units"]:
        key = (unit["suite"], unit["case_id"])
        if key not in fingerprints or fingerprints[key] != unit["case_fingerprint"]:
            raise ValueError(f"用例 {key} 与冻结清单指纹不一致")
        for arm in unit["arms"]:
            slot = (*key, unit["round"], arm)
            if slot in slots:
                raise ValueError(f"冻结清单中存在重复槽位 {slot}")
            slots.add(slot)

    records = []
    seen = set()
    for record in results["cases"]:
        key = (record["suite"], record["case_id"])
        slot = (*key, record["run_index"], record["arm"])
        if slot not in slots or slot in seen:
            raise ValueError(f"归档中存在无效或重复的槽位 {slot}")
        seen.add(slot)
        case = cases[key]
        records.append({**record, "level": case["level"], "capability": case["capability"]})
    return records


def _load_artifact(directory: str) -> tuple[list[CaseOutcome], dict]:
    results = _load_json(os.path.join(directory, "results.json"))
    if "resume_format_version" not in results:
        provenance = _load_json(os.path.join(directory, "provenance.json"))
        return _outcomes_from_results(results), provenance

    manifest = _load_json(os.path.join(directory, "manifest.json"))
    if manifest["kind"] != "eval" or manifest["arms"] != ["default"]:
        raise ValueError("分层图需要全量评测归档")
    records = [
        record for record in _labeled_resume_records(results, manifest)
        if record.get("evidence_status") != "not_dispatched"
    ]
    provenance = {
        "git_commit": manifest["git_commit"],
        "model": manifest["models"]["default"]["model"],
        "run_count": 1 + max(unit["round"] for unit in manifest["units"]),
        "partial_coverage": len(records) < len(manifest["units"]),
    }
    finished_at = max(
        (dispatch["ended"] for attempt in results["attempts"] for dispatch in attempt["dispatches"]
         if dispatch["ended"] is not None),
        default=None,
    )
    if finished_at is not None:
        provenance["finished_at"] = datetime.fromtimestamp(finished_at, timezone.utc).isoformat()
    return _outcomes_from_results({"cases": records}), provenance


def compute_level_series(outcomes: list[CaseOutcome], suite: str | None = "local") -> list[dict]:
    """按 level 汇总成绘图用的数值。

    默认只取 local suite：public 全是 L1 的真实网站 case，artifact 自己都声明
    「网站变化后本 artifact 不再代表当前行为」，把会过期的结果混进难度曲线会让
    曲线不可复现。

    同样排除 `安全` 能力层：那几条走确定性的正则/属性拦截，与分级判据无关，
    过滤条件与 eval_core 的分层表共用 `split_level_curve_scope`，保证图和表
    不会各自漂。

    **这两个排除都必须写在图上**（见 render_svg 的副标题）。一张要当证据用的
    图里有沉默的排除项，哪怕理由正当也像在挑数据；口径可以窄，但不能不说。
    """
    if suite is not None:
        outcomes = [o for o in outcomes if o.case.get("type") == suite]
    outcomes, _ = split_level_curve_scope(outcomes)
    series: list[dict] = []
    for level in _LEVEL_ORDER:
        group = [o for o in outcomes if o.case.get("level") == level]
        if not group:
            continue
        success, total = _task_success_counts(group)
        stable, counted = _stable_pass_counts(group)
        series.append({
            "level": level,
            "success": success,
            "total": total,
            "ratio": (success / total) if total else None,
            "stable": stable,
            "case_count": counted,
            "scope_case_count": len(_runs_by_case(group)),
            "judge_unscored": sum(judge_excluded(o.score_exclusion) for o in group),
        })
    return series


def _format_ratio(ratio: float | None) -> str:
    return f"{ratio:.0%}" if ratio is not None else "N/A"


def _bar_path(x: float, y: float, width: float, height: float) -> str:
    """左端平齐基线、右端（数据端）4px 圆角的柱形路径。

    用 path 而不是 rect rx=4：rect 会把两端一起倒角，柱子看上去就不再锚在
    同一条基线上，长度比较会被视觉噪声干扰。
    """
    r = min(_CORNER, width)
    if width <= 0:
        return ""
    return (
        f"M {x:.1f} {y:.1f} "
        f"H {x + width - r:.1f} "
        f"A {r:.1f} {r:.1f} 0 0 1 {x + width:.1f} {y + r:.1f} "
        f"V {y + height - r:.1f} "
        f"A {r:.1f} {r:.1f} 0 0 1 {x + width - r:.1f} {y + height:.1f} "
        f"H {x:.1f} Z"
    )


def _escape(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _tally(group: list[CaseOutcome]) -> tuple[int, int, int]:
    """(通过的 run 数, 总 run 数, case 数)，用于在图上交代被排除的口径。"""
    success, total = _task_success_counts(group)
    return success, total, len(_runs_by_case(group))


def compute_suite_tally(outcomes: list[CaseOutcome], suite: str) -> tuple[int, int, int]:
    """某个 suite 的成绩汇总。"""
    return _tally([o for o in outcomes if o.case.get("type") == suite])


def _scope_note(
    series: list[dict],
    public_tally: tuple[int, int, int] | None,
    safety_tally: tuple[int, int, int] | None = None,
) -> str:
    local_cases = sum(int(row.get("scope_case_count", row["case_count"])) for row in series)
    note = f"统计范围：本地自建 {local_cases} 条"
    excluded = []
    for label, tally in (("公开网站", public_tally), ("安全拦截", safety_tally)):
        if tally and tally[2]:
            success, total, cases = tally
            score = f"{success}/{total} 通过" if total else "N/A"
            excluded.append(f"{label} {cases} 条（{score}）")
    if excluded:
        note += "。另行统计" + "、".join(excluded)
    return note


# CJK 与 ASCII 在同一字号下宽度差约一倍，按字符类别分别估算才不会误判。
_CJK_W_RATIO = 1.0
_ASCII_W_RATIO = 0.55


def _text_px(text: str, font_size: float) -> float:
    cjk = sum(1 for ch in text if ord(ch) > 0x2E80)
    return (cjk * _CJK_W_RATIO + (len(text) - cjk) * _ASCII_W_RATIO) * font_size


def wrap_text(text: str, max_px: float, font_size: float) -> list[str]:
    """把一行文字按可用宽度拆成多行。

    SVG 的 `<text>` 不会自动换行，超出画布的部分是**静默截断**的——图看上去
    正常，只是后半句没了。口径自陈恰恰是最不能被悄悄截掉的那部分文字，所以
    这里按估算宽度主动拆行，而不是指望文案永远够短。

    优先在「；」「，」这类停顿处断开，断不开时按字符硬切，保证不会溢出。
    """
    lines: list[str] = []
    rest = text
    while rest and _text_px(rest, font_size) > max_px:
        cut = len(rest)
        while cut > 1 and _text_px(rest[:cut], font_size) > max_px:
            cut -= 1
        brk = max(rest.rfind(sep, 0, cut) for sep in ("；", "，", "、", " "))
        brk = cut if brk <= 0 else brk + 1
        lines.append(rest[:brk].rstrip())
        rest = rest[brk:].lstrip()
    if rest:
        lines.append(rest)
    return lines


def build_svg(outcomes: list[CaseOutcome], provenance: dict, source_dir: str = "") -> str:
    """从 outcomes 直接产出整张 SVG，含全部被排除口径的自陈。

    命令行入口与漂移校验测试共用这一个函数。此前两处各自拼装 render_svg 的
    参数，任何一处新增排除项都会让另一处悄悄漂掉——口径逻辑必须只有一份。
    """
    _, off_curve = split_level_curve_scope(
        [o for o in outcomes if o.case.get("type") == "local"]
    )
    return render_svg(
        compute_level_series(outcomes), provenance, source_dir,
        compute_suite_tally(outcomes, "public"), _tally(off_curve),
    )


def render_svg(
    series: list[dict],
    provenance: dict,
    source_dir: str = "",
    public_tally: tuple[int, int, int] | None = None,
    safety_tally: tuple[int, int, int] | None = None,
) -> str:
    """渲染整张卡片。多轮运行时右侧补一行 k/n 稳定通过，单轮时省略。

    source_dir 会以 XML 注释写进 SVG 首行。漂移校验据此知道该拿哪份 artifact
    重新生成来比对，不必在 CI 里硬编码一个会过期的日期目录；顺带也让任何
    打开这个 SVG 的人一眼看到数字的出处。

    public_tally / safety_tally 是被排除在曲线之外的两类 case 的成绩，用来在
    副标题里交代口径——排除可以，隐瞒不行。
    """
    run_count = provenance.get("run_count", 1)
    run_note = f"，每条用例运行 {run_count} 次" if run_count > 1 else ""
    if provenance.get("partial_coverage"):
        run_note = f"，计划每条 {run_count} 次（部分覆盖）"
    scope_lines = wrap_text(
        _scope_note(series, public_tally, safety_tally), _WIDTH - _PAD_X * 2, 12.5)
    header_h = _HEADER_H + _SCOPE_LINE_H * (len(scope_lines) - 1)
    height = header_h + _ROW_H * len(series) + _FOOTER_H

    alt = "；".join(
        f"{row['level']} {row['success']}/{row['total']}"
        f"（{_format_ratio(row['ratio'])}）" for row in series
    )
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{_WIDTH}" height="{height}" '
        f'viewBox="0 0 {_WIDTH} {height}" role="img" '
        f'aria-label="分层任务成功率：{_escape(alt)}">',
        f"<!-- source: {_escape(source_dir)} -->",
        f"<title>分层任务成功率</title>",
        f"<desc>{_escape(alt)}</desc>",
        f'<rect width="{_WIDTH}" height="{height}" rx="8" fill="{_SURFACE}" stroke="{_BORDER}"/>',
        f'<text x="{_PAD_X}" y="38" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,'
        f'Helvetica,Arial,sans-serif" font-size="19" font-weight="600" '
        f'fill="{_TEXT_PRIMARY}">分层任务成功率</text>',
        f'<text x="{_PAD_X}" y="60" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,'
        f'Helvetica,Arial,sans-serif" font-size="12.5" fill="{_TEXT_SECONDARY}">'
        f'同一套运行配置，按障碍反馈与任务所需判断分级'
        f'{run_note}</text>',
        # 口径必须自陈：本图只含自建的本地 case，公开网站那 5 条按 artifact
        # 自身的时效性声明不进曲线，但要在图上说明它们存在、结果如何。
    ]
    for i, line in enumerate(scope_lines):
        lines.append(
            f'<text x="{_PAD_X}" y="{78 + i * _SCOPE_LINE_H}" '
            f'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,'
            f'Helvetica,Arial,sans-serif" font-size="12.5" fill="{_TEXT_SECONDARY}">'
            f'{_escape(line)}</text>')

    for idx, row in enumerate(series):
        top = header_h + idx * _ROW_H
        bar_y = top + 6
        ratio = row["ratio"]
        width = _BAR_MAX_W * (ratio or 0)
        percentage = _format_ratio(ratio)
        label_x = _BAR_X + max(width, 0) + 12
        lines.append(
            f'<text x="{_PAD_X}" y="{bar_y + 19}" font-family="-apple-system,BlinkMacSystemFont,'
            f'Segoe UI,Helvetica,Arial,sans-serif" font-size="16" font-weight="600" '
            f'fill="{_TEXT_PRIMARY}">{row["level"]}</text>'
        )
        lines.append(
            f'<rect x="{_BAR_X}" y="{bar_y}" width="{_BAR_MAX_W}" height="{_BAR_H}" '
            f'rx="{_CORNER}" fill="{_TRACK}"/>'
        )
        path = _bar_path(_BAR_X, bar_y, width, _BAR_H)
        if path:
            lines.append(f'<path d="{path}" fill="{_SERIES}"/>')
        # 直接标注每根柱子的数值：单序列不设图例，数字必须贴在柱子上，
        # 且用文字色而不是序列色（颜色只属于标记，不属于文字）。
        lines.append(
            f'<text x="{label_x:.1f}" y="{bar_y + 18}" font-family="-apple-system,'
            f'BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif" font-size="14" '
            f'font-weight="600" fill="{_TEXT_PRIMARY}">{percentage}</text>'
        )
        detail = f'{row["success"]}/{row["total"]} 次计分运行'
        if run_count > 1:
            detail += f' · {row["stable"]}/{row["case_count"]} 条计分轮均通过'
        if row.get("judge_unscored"):
            detail += f' · Judge 无法判定 {row["judge_unscored"]} 次'
        lines.append(
            f'<text x="{_BAR_X}" y="{bar_y + _BAR_H + 17}" font-family="-apple-system,'
            f'BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif" font-size="12" '
            f'fill="{_TEXT_SECONDARY}">{_escape(detail)}</text>'
        )

    footer_parts = [
        (f'finished_at {provenance["finished_at"][:19]} UTC' if "finished_at" in provenance
         else f'generated_at {provenance.get("generated_at", "unknown")[:19]}'),
        f'model {provenance.get("model", "unknown")}',
        f'git {(provenance.get("git_commit") or "unknown")[:7]}',
    ]
    lines.append(
        f'<text x="{_PAD_X}" y="{height - 20}" font-family="ui-monospace,SFMono-Regular,'
        f'Menlo,monospace" font-size="11" fill="{_TEXT_SECONDARY}">'
        f'{_escape(" · ".join(footer_parts))}</text>'
    )
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="从评测 artifact 生成分层成功率 SVG")
    parser.add_argument(
        "--artifact-dir", required=True,
        help="评测 artifact 目录（results.json 加 provenance.json 或续跑 manifest.json）",
    )
    parser.add_argument(
        "--out", default=os.path.join("eval", "assets", "level_curve.svg"),
        help="输出 SVG 路径（默认 eval/assets/level_curve.svg）",
    )
    args = parser.parse_args()

    try:
        outcomes, provenance = _load_artifact(args.artifact_dir)
    except (OSError, ValueError, KeyError, tarfile.TarError) as exc:
        parser.error(str(exc))
    series = compute_level_series(outcomes)
    if not series:
        parser.error("results.json 里没有任何带 level 标注的 case，无法出图")

    # 以项目根为基准记录来源，避免把调用者的绝对路径写进提交物。
    source_dir = os.path.relpath(os.path.abspath(args.artifact_dir), _PROJECT_ROOT)
    svg = build_svg(outcomes, provenance, source_dir)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(svg)
    print(f"已写入 {args.out}（{len(series)} 个分级）")


if __name__ == "__main__":
    main()
