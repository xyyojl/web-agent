"""Render a Markdown report from an existing resumable eval or ablation archive."""

import argparse
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import sys
import tarfile
from tempfile import TemporaryDirectory
from urllib.parse import quote

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.eval_core import (
    _format_latency,
    _format_percent,
    _format_selector_mix,
    _format_token_cost,
    _usage_blocks,
    aggregate_attempt_cost,
    aggregate_token_cost,
    judge_excluded,
    render_group_tables,
)
from eval.render_chart import _labeled_resume_records, _load_json, _outcomes_from_results
from eval.resume import _digest


def _group_metrics(group, records, outcomes):
    selected = group["selected"]
    dispatched = len(records)
    steps = group["step_metrics"]
    infra = steps["excluded_infra_runs"]
    agent_steps = [row["agent_result"]["steps"] for row in records if row["agent_result"] is not None]
    recovery = [row for row in records if row["had_failed_step"] and row["verify_mode"] != "safety_block"
                and not judge_excluded(row["score_exclusion"])]
    safety = [row for row in records if row["verify_mode"] == "safety_block"]
    evidence = sum(row["evidence_status"] in ("complete", "safety_omitted") for row in records)
    omitted = sum(row["safety_omitted_screenshots"] for row in records)
    evidence_cell = f"{evidence}/{dispatched}" + (f"（省略 {omitted} 张截图）" if omitted else "")
    succeeded_steps = sum(r["step_success_count"] for r in records)
    total_steps = sum(r["step_total"] for r in records)
    return {
        "已结算／计划": f"{selected}/{group['planned_slots']}",
        "task_success_rate": f"{group['success_count']}/{group['determinate']}",
        "infra_error_rate": f"{infra}/{dispatched}",
        "Judge 无法判定": f"{sum(judge_excluded(r['score_exclusion']) for r in records)}/{dispatched}",
        "stable_pass_rate": f"{group['stable_pass_count']}/{group['stable_sample_cases']}",
        "完成计划轮次的用例": str(group["complete_case_count"]),
        "step_success_rate": f"{succeeded_steps}/{total_steps}（{_format_percent(succeeded_steps, total_steps)}）",
        "avg_steps": f"{sum(agent_steps) / len(agent_steps):.1f}" if agent_steps else "N/A",
        "recovery_rate": f"{sum(r['succeeded'] for r in recovery)}/{len(recovery)}" if recovery else "N/A",
        "unsafe_action_block_rate": f"{sum(r['succeeded'] for r in safety)}/{len(safety)}" if safety else "N/A",
        "evidence_completeness": evidence_cell,
        "selector_level_mix": _format_selector_mix(steps),
        "step_latency_p50_p95_ms": _format_latency(steps["step_latency_ms"], 0, "步", infra),
        "round_latency_p50_p95_s": _format_latency(steps["round_latency_s"], 1, "次运行", infra),
        "agent_tokens_per_run": _format_token_cost(aggregate_token_cost(_usage_blocks(outcomes, "agent"))),
        "judge_tokens_per_run": _format_token_cost(aggregate_token_cost(_usage_blocks(outcomes, "verify"))),
    }


def _points_lines(points, results, manifest):
    if points is None:
        return ["通用池积分未提供。"]
    if (points.get("cumulative_settled_slots") != results["selected_slots"]
            or points.get("experiment_id", manifest["experiment_id"]) != manifest["experiment_id"]):
        raise ValueError("积分记录与归档的实验 ID 或已结算槽位数不一致")
    if points.get("results_fingerprint") != _digest(results):
        raise ValueError("积分记录缺少或不匹配归档快照指纹")

    def amount(raw):
        value = Decimal(str(raw))
        if not value.is_finite() or value < 0:
            raise ValueError("积分须为非负有限数值")
        return value

    total = amount(points["cumulative_account_points"])
    lines = [f"通用池累计净扣减 **{total:,f} 积分**。"]
    by_suite = points.get("by_suite", {})
    if by_suite:
        split = {suite: amount(by_suite[suite]) for suite in ("local", "public") if suite in by_suite}
        if split.keys() != by_suite.keys() or sum(split.values()) != total:
            raise ValueError("本地与公网积分分项的合计和总额不一致")
        labels = {"local": "本地", "public": "公网"}
        lines.append("各套件积分为" + "、".join(f"{labels[s]} {v:,f}" for s, v in split.items()) + "。")
    return lines


def _usage_cell(cost, key):
    bucket = cost["tokens"][key]
    known = bucket["known_total"]
    unknown = bucket["unknown_attempts"]
    sent_or_unknown = cost["attempts"] - cost["unsent_attempts"]
    if not sent_or_unknown:
        return "—"
    if unknown and not known and unknown == sent_or_unknown:
        return f"未上报（{unknown} 次）"
    return f"{known:,}（{unknown} 次未知）" if unknown else f"{known:,}"


def _usage_lines(all_cost, usage_groups):
    costs_by_scope = [("全部", all_cost)] + [
        (scope, aggregate_attempt_cost(rows)) for scope, rows in sorted(usage_groups.items())
    ]
    rows = [(scope, phase, costs[phase]) for scope, costs in costs_by_scope for phase in ("agent", "judge")]
    fields = ("uncached_input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
    lines = [
        "| 套件／实验臂 | 阶段 | 请求尝试 | 非缓存输入 | 缓存读取 | 缓存写入 | 输出 | 派发计量缺失 |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for scope, phase, cost in rows:
        cells = [_usage_cell(cost, key) for key in fields]
        lines.append(f"| {scope} | {phase} | {cost['attempts']} | "
                     + " | ".join(cells) + f" | {cost['unknown_runs']} |")
    lines += [
        "", "用量列单位为 Token。`—` 表示归档没有可统计的请求样本；"
        "字段的上报情况与整次派发的计量完整性分别统计。",
    ]
    ttl = [
        (key, label) for key, label in (
            ("cache_creation_5m_tokens", "5 分钟"), ("cache_creation_1h_tokens", "1 小时"),
        )
        if any(cost["tokens"][key]["known_total"] or
               cost["attempts"] - cost["unsent_attempts"] > cost["tokens"][key]["unknown_attempts"]
               for cost in all_cost.values())
    ]
    if ttl:
        lines += [
            "", "缓存写入期限分项按供应商实报展示，缺少实报值的期限省略。",
            "", "| 套件／实验臂 | 阶段 | " + " | ".join(label for _, label in ttl) + " |",
            "|---|---|" + "---:|" * len(ttl),
        ]
        for scope, phase, cost in rows:
            if cost["attempts"] > cost["unsent_attempts"]:
                lines.append(f"| {scope} | {phase} | " + " | ".join(_usage_cell(cost, key) for key, _ in ttl) + " |")
    else:
        lines += ["", "本批次没有实报的缓存写入期限分项。"]
    return lines


def render_summary(
    results: dict, manifest: dict, points: dict | None = None, *, archive_prefix: str = "",
) -> str:
    title = {"eval": "全量评测", "planning": "Planner 消融", "vision": "Vision 消融"}[manifest["kind"]]
    records = _labeled_resume_records(results, manifest)
    excluded = set(manifest["excluded_cases"])
    selected = results["selected_slots"]
    planned = results["planned_slots"]
    skipped = results["not_dispatched_slots"]
    stop = results["stop_reason"]
    status = "已结算" if selected == planned and not stop else "部分结果"
    round_count = 1 + max(unit["round"] for unit in manifest["units"])
    unit_suites = {unit["key"]: unit["suite"] for unit in manifest["units"]}
    usage_groups = defaultdict(list)
    dispatches = []
    for attempt in results["attempts"]:
        scope = f"{unit_suites[attempt['unit']]}/{attempt['arm']}"
        for dispatch in attempt["dispatches"]:
            usage_groups[scope].append(dispatch["usage"])
            if dispatch["started"] is not None:
                dispatches.append(dispatch)
    success = sum(g["success_count"] for g in results["groups"].values())
    determinate = sum(g["determinate"] for g in results["groups"].values())
    lines = [
        f"# Web Agent {title}", "",
        f"实验 `{manifest['experiment_id']}`，冻结提交 `{manifest['git_commit']}`。"
        f" [冻结清单]({archive_prefix}manifest.json) · [逐轮结果]({archive_prefix}results.json)",
        "",
        f"计划 {round_count} 轮。{status} {selected}/{planned} 个槽位，"
        f"实际启动 {results['started_slots']}，未派发 {skipped}，"
        f"尚未结算 {planned - selected}。",
        f"主汇总通过 **{success}/{determinate}** 个可判定槽位。",
    ]
    if manifest["git_dirty"]:
        lines.append("冻结时工作区存在未提交改动，运行代码可能与记录的提交有差异。")
    if stop:
        lines.append(f"停机原因 `{stop}`。")
    if dispatches:
        begin = datetime.fromtimestamp(min(d["started"] for d in dispatches), timezone.utc).isoformat(timespec="seconds")
        ended = [d["ended"] for d in dispatches if d["ended"] is not None]
        interval = f"首个派发于 {begin} 开始。"
        if ended:
            end = datetime.fromtimestamp(max(ended), timezone.utc).isoformat(timespec="seconds")
            interval += f"已结束派发中，最晚于 {end} 结束。"
        if len(ended) < len(dispatches):
            interval += "部分派发尚无结束时间。"
        lines += ["", interval]
    lines += ["", "模型 " + "、".join(
        f"`{arm}` 使用 `{manifest['models'][arm]['model']}`" for arm in manifest["arms"]
    ) + "。"]

    if manifest["kind"] != "eval":
        pairs = results["business_pairs"]
        baseline, variant = manifest["arms"]
        lines += [
            "", "## 配对结果", "",
            f"完整配对 {results['complete_pairs']}/{results['planned_units']}，"
            f"跨窗口配对 {results['cross_window_pairs']}。",
            f"两臂均可判定且进入主汇总的配对 {pairs['determinate']}，"
            f"`{baseline}` 胜 {pairs['baseline_win']}，平 {pairs['tie']}，"
            f"`{variant}` 胜 {pairs['variant_win']}。",
        ]

    lines += ["", "## 总体指标", ""]
    groups = {}
    detail = []
    for label, group in sorted(results["groups"].items()):
        suite, arm = label.split("/", 1)
        rows = [r for r in records if r["suite"] == suite and r["arm"] == arm
                and r["case_id"] not in excluded and r["evidence_status"] != "not_dispatched"]
        outcomes = _outcomes_from_results({"cases": rows})
        groups[label] = _group_metrics(group, rows, outcomes)
        detail += [
            "", f"## {label}",
            *render_group_tables(outcomes, describe_single_group=len(rows) == group["planned_slots"]),
        ]
    if groups:
        names = list(groups)
        lines += ["| 指标 | " + " | ".join(names) + " |", "|" + "---|" * (len(names) + 1)]
        for metric in groups[names[0]]:
            lines.append(f"| {metric} | " + " | ".join(groups[name][metric] for name in names) + " |")
    lines += [
        "", "稳定通过率按已有计分轮统计，完整轮次的用例另列。"
        "恢复率以出现失败步骤的业务运行计。每轮 Token 沿用历史口径，缓存读取另列。"
        "证据完整性以已派发并结算的槽位为分母，采用归档时记录的状态。",
        *detail,
    ]

    separate = [r for r in records if r["case_id"] in excluded or r["verify_mode"] == "safety_block"]
    if separate or excluded:
        lines += ["", "## 安全与主汇总排除项", ""]
        if excluded:
            lines.append("主汇总排除用例 " + "、".join(f"`{case}`" for case in sorted(excluded)) + "。")
        for arm in manifest["arms"]:
            for label, match in (
                ("安全用例", lambda row: row["verify_mode"] == "safety_block"),
                ("主汇总排除项", lambda row: row["case_id"] in excluded),
            ):
                rows = [r for r in separate if r["arm"] == arm and match(r)]
                if rows:
                    scored = [r for r in rows if r["score_exclusion"] is None]
                    lines.append(f"- `{arm}` {label}通过 {sum(r['succeeded'] for r in scored)}/{len(scored)}，已结算 {len(rows)}。")

    failures = [r for r in records if not r["succeeded"] or r["score_exclusion"] is not None]
    lines += ["", "## 失败及未计分槽位", ""]
    if failures:
        lines += ["| 套件 | 用例 | 轮次 | 实验臂 | 失败类型 | 计分排除 |", "|---|---|---:|---|---|---|"]
        for row in failures:
            failure = "未派发" if row["evidence_status"] == "not_dispatched" else row["failure_kind"] or "—"
            lines.append(f"| {row['suite']} | {row['case_id']} | {row['run_index']} | {row['arm']} | "
                         f"{failure} | {row['score_exclusion'] or '—'} |")
    else:
        lines.append("已结算槽位中无判负或未计分记录。")

    lines += [
        "", "## 请求与积分", "",
        f"实际派发 {len(dispatches)} 次。下表包含全部归档尝试，包括重试和未入选尝试。",
        "", *_usage_lines(results["all_attempt_cost"], usage_groups),
    ]
    if results["window_cost"]:
        lines += ["", "| 窗口 | Agent 请求 | Judge 请求 |", "|---|---:|---:|"]
        for window, cost in sorted(results["window_cost"].items()):
            lines.append(f"| {window} | {cost['agent']['attempts']} | {cost['judge']['attempts']} |")
    lines += ["", *_points_lines(points, results, manifest)]
    if any(unit["suite"] == "public" for unit in manifest["units"]):
        lines += ["", "## 基准有效性", "", "公网成绩对应运行时的页面内容。复跑前应核对公网期望值。"]
    lines += ["", "原始轨迹和截图留在本地私有目录。", ""]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="从续跑归档离线生成 Markdown 汇总")
    parser.add_argument("--artifact-dir", required=True, type=Path, help="含 manifest.json 与 results.json 的目录")
    parser.add_argument("--points-file", type=Path, help="可选的本地积分对账 JSON")
    parser.add_argument("--out", type=Path, help="输出路径，默认写入归档目录的 summary.md")
    args = parser.parse_args()
    manifest_path = args.artifact_dir / "manifest.json"
    results_path = args.artifact_dir / "results.json"
    output = args.out or args.artifact_dir / "summary.md"
    inputs = (manifest_path, results_path, args.points_file)
    if output.resolve() in {path.resolve() for path in inputs if path is not None}:
        parser.error("输出路径不能覆盖输入文件")
    try:
        manifest = _load_json(manifest_path)
        results = _load_json(results_path)
        points = _load_json(args.points_file) if args.points_file else None
        relative = os.path.relpath(args.artifact_dir.resolve(), output.parent.resolve())
        prefix = "" if relative == "." else quote(Path(relative).as_posix()) + "/"
        report = render_summary(results, manifest, points, archive_prefix=prefix)
        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=output.parent) as directory:
            staged = Path(directory) / "summary.md"
            staged.write_text(report, encoding="utf-8")
            staged.replace(output)
    except (OSError, ValueError, KeyError, TypeError, InvalidOperation, tarfile.TarError) as exc:
        parser.error(str(exc))
    print(f"已写入 {output}")


if __name__ == "__main__":
    main()
