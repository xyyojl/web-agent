"""生成 / 更新 level 标签冻结清单 `eval/cases/level_freeze.json`。

    uv run python eval/freeze_levels.py            # 校验，有差异则打印并以 1 退出
    uv run python eval/freeze_levels.py --write    # 确认要改标签时，写入新清单

## 为什么需要这个东西

分层成功率曲线之所以能当难度证据，前提是 **level 是跑之前就标好的**，不是
跑完之后按结果反贴的。这个前提没法靠一句声明保证——尤其是 2026-08-13 确实
按证据重贴过 10 条标签（判据从"步数"改成"障碍是否给出可归因反馈"，见
`case_schema.md`）。一份被单元测试钉住的冻结清单可以：

1. 任何 level 改动都必须显式更新本清单，会在 diff 里留下一条带日期的记录；
2. 清单同时存 case 规格的 hash（task / url / expected_output / verify_mode），
   所以"只改了分级、没动题目和基准值"这句话是可被机器验证的，而不是自述。

也就是说，重贴标签本身不被禁止——按证据修正分类是对的——被禁止的是**悄悄**
重贴，以及**改分级的同时顺手改了基准值**。
"""

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone

_PROJECT_ROOT: str = str(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from eval.eval_core import select_cases  #（sys.path 必须先于这行执行）

FREEZE_PATH = os.path.join(_PROJECT_ROOT, "eval", "cases", "level_freeze.json")

# 参与 hash 的字段：一条 case 的"题目和判分标准"。difficulty / task_type 是
# 纯标注、不参与任何判定，改它们不影响这条 case 测的是什么，因此不进 hash。
_SPEC_FIELDS = ("task", "url", "expected_output", "verify_mode")


def spec_sha256(case: dict) -> str:
    """对 case 的题目与判分标准取 hash，与键序无关。"""
    payload = json.dumps(
        {field: case.get(field) for field in _SPEC_FIELDS},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_manifest(cases: list[dict]) -> dict[str, dict[str, str]]:
    return {
        case["id"]: {
            "level": case.get("level"),
            "capability": case.get("capability"),
            "spec_sha256": spec_sha256(case),
        }
        for case in sorted(cases, key=lambda c: c.get("id", ""))
    }


def load_manifest() -> dict:
    if not os.path.isfile(FREEZE_PATH):
        return {}
    with open(FREEZE_PATH, encoding="utf-8") as f:
        return json.load(f)


def diff_manifest(expected: dict[str, dict], actual: dict[str, dict]) -> list[str]:
    """返回人类可读的差异说明；无差异时返回空列表。

    差异分三类，报告时不混在一起：新增 case、退役 case、以及已有 case 的
    标签或规格变化。第三类里还要把"只改了分级"和"连基准值一起改了"分开
    ——后者才是真正需要解释的事情。
    """
    problems: list[str] = []
    for case_id in sorted(set(actual) - set(expected)):
        problems.append(f"{case_id}: 清单里没有这条 case（新增后需要重新冻结）")
    for case_id in sorted(set(expected) - set(actual)):
        problems.append(f"{case_id}: case 已不存在，但仍留在清单里（退役后需要重新冻结）")
    for case_id in sorted(set(expected) & set(actual)):
        was, now = expected[case_id], actual[case_id]
        if was.get("level") != now.get("level"):
            problems.append(
                f"{case_id}: level 由 {was.get('level')} 改为 {now.get('level')}"
            )
        if was.get("capability") != now.get("capability"):
            problems.append(
                f"{case_id}: capability 由 {was.get('capability')} 改为 {now.get('capability')}"
            )
        if was.get("spec_sha256") != now.get("spec_sha256"):
            problems.append(
                f"{case_id}: task / url / expected_output / verify_mode 发生了变化"
                f"——这不再是同一道题，分层成绩不能跨这条改动比较"
            )
    return problems


def main() -> None:
    parser = argparse.ArgumentParser(description="生成或校验 level 标签冻结清单")
    parser.add_argument(
        "--write", action="store_true",
        help="确认要改动标签时写入新清单；缺省只校验，不落盘",
    )
    args = parser.parse_args()

    actual = build_manifest(select_cases("all"))
    stored = load_manifest()
    problems = diff_manifest(stored.get("cases", {}), actual)

    if not problems:
        print(f"level 标签与冻结清单一致（{len(actual)} 条 case）")
        return

    print("与冻结清单存在差异：")
    for problem in problems:
        print(f"  - {problem}")

    if not args.write:
        print(
            "\n如果这些改动是有意为之，用 --write 重新冻结，"
            "并在 commit message 里说明改动理由。"
        )
        sys.exit(1)

    manifest = {
        "frozen_at": datetime.now(timezone.utc).isoformat(),
        "note": (
            "level / capability 标签的冻结快照。分层成功率曲线要能当难度证据，"
            "前提是标签在评测运行之前就已确定；spec_sha256 覆盖 task / url / "
            "expected_output / verify_mode，用于证明重贴标签时没有同时改动题目"
            "或基准值。改标签不被禁止，悄悄改才是。"
        ),
        "spec_fields": list(_SPEC_FIELDS),
        "cases": actual,
    }
    with open(FREEZE_PATH, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"\n已重新冻结: {FREEZE_PATH}（{len(actual)} 条 case）")


if __name__ == "__main__":
    main()
