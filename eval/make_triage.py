"""从评测 artifact 生成失败分诊表，作为后续 failure_analysis.md 的原料。

    uv run python eval/make_triage.py --artifact-dir eval/artifacts/eval-20260814

产出 `eval/triage_<YYYYMMDD>.md`，**一行一个失败 run**（不是一行一个 case）。
理由：失败步号、实际 output、最后一个 action 这些字段本质是 per-run 的。
同一条 case 三轮的现象常常不同——典型的是同一条 selector 前两轮超时、
第三轮点击成功却点错了行——压成一行必然要选一轮丢两轮，描述就失真了。

## 这张表只记录现象

不含根因判断，也不含修复方案。三列固定留空由人工填写：

- `分诊结论`：A / B
  - **B 类（case 本身坏了，必须当场修）**：页面加载不出来、selector 在页面上
    根本不存在、verifier 判据写错导致对的答案被判负、任务目标本身有歧义。
    不修的话指标测的就是夹具的 bug，不是 agent 的能力。
  - **A 类（agent 的能力缺陷，一律不修，只记录）**：选错元素、规划走偏、
    没等待就操作、超步数、抽取内容不全。A 类恰恰是 eval 想测出来的东西，
    为了让 case 通过去改 agent 只会把指标洗好看。
- `failure_id`、`根因猜测`：做根因分析时才补。

## 重跑不覆盖手工填写

目标文件已存在时写到 `.new` 旁路文件并提示，绝不原地覆盖——手工判断被
冲掉的代价远高于多一次 diff。
"""

import argparse
import json
import os
import sys
from datetime import datetime

_PROJECT_ROOT: str = str(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from eval.eval_core import (  #（sys.path 必须先于这行执行）
    CaseOutcome,
    _load_step_records,
    outcome_from_record,
    outcome_sensitive_values,
    select_cases,
)
from agent.privacy import redact_text

# 表格单元格的字符上限。`最后一个 action 及 reason` 用它硬截断，而不是按
# 句子边界取首句：done 动作的 reason 有稳定的模板开场白（「任务已完成。」
# 「Planner 已声明任务完成，」），诊断信号在其后，取首句恰好只留下没信息的
# 那一句。实测失败 case 的 reason 全长 44–78 字符，80 的上限基本不会触发。
_CELL_LIMIT = 80


def _clip(text: str, limit: int = _CELL_LIMIT) -> str:
    """截断并转义 markdown 表格里会破坏结构的字符。"""
    text = " ".join(str(text).split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text.replace("|", "\\|")


def _cell(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    return _clip(value)


def _outcome_from_record(record: dict, case: dict) -> CaseOutcome:
    """用 case 原文 + results.json 记录还原 CaseOutcome，复用它的派生属性。

    失败归类（基础设施故障 / 输出约束违规 / 任务失败）和脱敏边界都直接走
    eval_core 里已有的实现，不在本脚本里另写一套判据。
    """
    case = {**case, "verify_mode": record.get("verify_mode", case.get("verify_mode"))}
    return outcome_from_record(record, case, default_run_index=0)


def _failed_step_index(records: list[dict]) -> str:
    """第一个 ToolResult.success=False 的步号；全程无失败步骤时明确说明。

    「7 步全部成功但任务还是失败」本身就是一个重要现象（L23 就是这样），
    不能因为找不到失败步骤就在表里留个空格。
    """
    for record in records:
        if not record.get("success"):
            return f"第 {record.get('step', '?')} 步（{record.get('action', '?')}）"
    return "无失败步骤"


def _last_action_and_reason(records: list[dict], sensitive: set[str]) -> str:
    if not records:
        return "—"
    last = records[-1]
    action = last.get("action") or "?"
    reason = redact_text(last.get("reason") or "", sensitive) or ""
    return _clip(f"`{action}` — {reason}")


def _phenomenon(outcome: CaseOutcome, records: list[dict]) -> str:
    """机械拼出的一句话现象，供人工改写。

    只陈述从 trace 和判定结果里读得到的事实：跑了几步、有没有失败步骤、
    实际输出与基准差在哪。不做任何归因——归因是 `分诊结论` 和 `根因猜测`
    两列的事，而那两列由人填。
    """
    failed_steps = sum(1 for record in records if not record.get("success"))
    parts = [f"{len(records)} 步"]
    parts.append(f"{failed_steps} 步失败" if failed_steps else "无失败步骤")
    if outcome.is_output_constraint_violation:
        parts.append("基准值在输出里但被别的字裹着")
    elif outcome.crash_reason:
        parts.append("runner 崩溃")
    elif outcome.is_infra_error:
        parts.append("基础设施故障，未构成有效测量")
    elif outcome.score_exclusion:
        parts.append("Judge 无法判定")
    return _clip("；".join(parts), 60)


def build_rows(artifact_dir: str) -> list[dict]:
    """把 artifact 里的失败 run 摊平成表格行，按 case id、轮次排序。"""
    with open(os.path.join(artifact_dir, "results.json"), encoding="utf-8") as f:
        results = json.load(f)

    # expected_failure_mode / expected_output 只存在于 case 文件里，results.json
    # 不带它们——这也是分诊表必须同时读两边的原因。
    cases = {case.get("id"): case for case in select_cases("all")}

    records = results.get("cases", [])
    runs_per_case: dict[str, list[dict]] = {}
    for record in records:
        runs_per_case.setdefault(record.get("case_id", "?"), []).append(record)

    rows: list[dict] = []
    for record in records:
        if record.get("succeeded"):
            continue
        case_id = record.get("case_id", "?")
        case = cases.get(case_id, {})
        outcome = _outcome_from_record(record, case or {"id": case_id, "task": ""})
        sensitive = outcome_sensitive_values(outcome)
        siblings = [run for run in runs_per_case.get(case_id, []) if not run.get("score_exclusion")]
        passed = sum(1 for run in siblings if run.get("succeeded"))
        agent_result = record.get("agent_result") or {}
        trace_dir = agent_result.get("trace_dir") or ""
        step_records = _load_step_records(os.path.join(_PROJECT_ROOT, trace_dir)) if trace_dir else []

        rows.append({
            "case_id": case_id,
            "run_index": str(record.get("run_index", 0)),
            "k_n": f"{passed}/{len(siblings)}",
            "level": record.get("level") or "—",
            "失败类型": outcome.failure_kind or "—",
            "expected_failure_mode": _cell(case.get("expected_failure_mode")),
            "expected_output": _cell(case.get("expected_output")),
            "trace": _cell(trace_dir),
            "实际 output": _cell(redact_text(agent_result.get("output") or "", sensitive) or "—"),
            "失败步号": _failed_step_index(step_records),
            "最后一个 action 及 reason": _last_action_and_reason(step_records, sensitive),
            "一句话现象": _phenomenon(outcome, step_records),
        })

    rows.sort(key=lambda row: (row["case_id"], int(row["run_index"])))
    return rows


_COLUMNS = (
    "case_id", "run_index", "k/n", "level", "失败类型", "expected_failure_mode",
    "expected_output", "本地 trace（不入库）", "实际 output", "失败步号",
    "最后一个 action 及 reason", "一句话现象", "分诊结论", "failure_id", "根因猜测",
)
_ROW_KEYS = (
    "case_id", "run_index", "k_n", "level", "失败类型", "expected_failure_mode",
    "expected_output", "trace", "实际 output", "失败步号",
    "最后一个 action 及 reason", "一句话现象",
)


def render_markdown(rows: list[dict], artifact_dir: str, provenance: dict) -> str:
    # 以项目根为基准记录来源：这份 md 要提交进仓库，不该带上生成者的本地绝对路径。
    artifact_dir = os.path.relpath(os.path.abspath(artifact_dir), _PROJECT_ROOT)
    lines = [
        f"# Eval 失败分诊 — {provenance.get('generated_at', '')[:10]}",
        "",
        "本表只记录**观察到的现象**，不含根因判断，也不含修复方案。",
        "最后三列（`分诊结论` / `failure_id` / `根因猜测`）留空，由人工填写；"
        "`分诊结论` 填 A 或 B，判据见文末。",
        "",
        f"- 证据来源：`{artifact_dir}`（`results.json` + 各 case 的 trace）",
        f"- `generated_at`：{provenance.get('generated_at', 'unknown')}",
        f"- model：`{provenance.get('model', 'unknown')}`　"
        f"vision：{provenance.get('vision')}　"
        f"max_steps / max_fail：{provenance.get('max_steps')} / {provenance.get('max_fail')}",
        f"- `git_commit`：`{provenance.get('git_commit') or 'unknown'}`"
        f"{'（工作区有未提交改动）' if provenance.get('git_dirty') else ''}",
        f"- `run_count`：{provenance.get('run_count', 1)}　失败 run 共 {len(rows)} 条",
        "",
        "> `本地 trace（不入库）` 一列是本地复核入口：`traces/` 不进版本库，"
        "clone 仓库的人打不开这些路径，但目录名里的 run id 可以在 artifact 的 "
        "`results.json` 里定位到同一条记录。可公开复核的证据在 failure artifact 里。",
        "",
        "| " + " | ".join(_COLUMNS) + " |",
        "|" + "---|" * len(_COLUMNS),
    ]
    for row in rows:
        cells = [row[key] for key in _ROW_KEYS] + ["", "", ""]
        lines.append("| " + " | ".join(cells) + " |")
    if not rows:
        lines.append("| " + " | ".join(["—"] * len(_COLUMNS)) + " |")

    lines += [
        "",
        "## 分诊判据",
        "",
        "**B 类 —— case 本身坏了，必须当场修。** 判据是「这条 case 已经无法构成一次"
        "有效测量」：页面加载不出来；selector 在页面上根本不存在；verifier 判据写错，"
        "导致正确答案被判负；任务目标本身有歧义。不修的话，指标测的就不是 agent 的"
        "能力，而是夹具的 bug。",
        "",
        "**A 类 —— agent 的能力缺陷，一律不修，只记录。** 判据是「agent 该做对而没"
        "做对」：选错元素；规划走偏；没等待就操作；超步数；抽取内容不全。A 类恰恰是"
        "eval 想要测出来的东西——为了让 case 通过而去改 `agent/` 的行为，只会把指标"
        "洗好看，掩盖真实缺陷。这与 `eval/cases/l2_l3_design.md` 里「不得为了让 "
        "L2/L3 case 通过而调整 agent 行为」的既有约定一致。",
        "",
        "**边界**：缺陷的来源在 `agent/` 里（例如 observer 生成的 selector 字符串被"
        "转义、导致点击必然超时）仍然算 A——B 判的是「case/夹具坏了」，不是「selector "
        "字符串碰巧无效」。这类可以额外标注「基础设施缺陷、会持续污染同类 case」，"
        "但仍然不当场修。",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="从评测 artifact 生成失败分诊表")
    parser.add_argument("--artifact-dir", required=True, help="评测 artifact 目录")
    parser.add_argument("--out", default=None, help="输出路径（默认 eval/triage_<YYYYMMDD>.md）")
    args = parser.parse_args()

    provenance_path = os.path.join(args.artifact_dir, "provenance.json")
    if not os.path.isfile(provenance_path):
        parser.error(f"artifact 目录缺少 provenance.json: {provenance_path}")
    with open(provenance_path, encoding="utf-8") as f:
        provenance = json.load(f)

    rows = build_rows(args.artifact_dir)
    out_path = args.out
    if out_path is None:
        generated_at = provenance.get("generated_at", "")
        try:
            date_str = datetime.fromisoformat(generated_at).strftime("%Y%m%d")
        except ValueError:
            date_str = datetime.now().strftime("%Y%m%d")
        out_path = os.path.join(_PROJECT_ROOT, "eval", f"triage_{date_str}.md")

    content = render_markdown(rows, args.artifact_dir, provenance)

    # 幂等保护：已存在就写旁路文件。手工填好的 A/B 判断被覆盖的代价，
    # 远高于让人多做一次 diff。
    if os.path.exists(out_path):
        sidecar = out_path + ".new"
        with open(sidecar, "w", encoding="utf-8") as f:
            f.write(content)
        print(
            f"{out_path} 已存在，未覆盖。新内容写入 {sidecar}，"
            f"请 diff 后手工合并（避免冲掉已填写的分诊结论）。"
        )
        return

    with open(out_path, "w", encoding="utf-8") as f:
        f.write(content)
    print(f"已写入 {out_path}（{len(rows)} 条失败 run）")


if __name__ == "__main__":
    main()
