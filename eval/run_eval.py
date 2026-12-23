"""批量 Eval 执行脚本：加载 eval case，逐个跑 AgentController + Verifier，
汇总 6 项指标并生成 eval_summary.md。

用法：
    uv run python eval/run_eval.py --suite local     # 本地 32 条
    uv run python eval/run_eval.py --suite public    # 公开 5 条
    uv run python eval/run_eval.py --suite all       # 全部
    uv run python eval/run_eval.py --cases L18,L19   # 只跑指定的几条
    uv run python eval/run_eval.py --level L2        # 只跑某一分级（L2/L3 批量复跑用）
    uv run python eval/run_eval.py --level L2,L3     # 多个分级
    uv run python eval/run_eval.py --level L3 --cases L17,L18,L19   # 两者是与关系

--cases 的语义与 eval/run_ablation.py 的同名参数一致，两者共用
eval_core.select_cases() 的筛选实现。注意跑子集同样会覆盖 eval_summary.md，
它是固定路径的单份文件——子集报告不能当全量基线用。

case 加载 / 单 case 执行 / 指标计算的实现在 eval/eval_core.py 里，本文件
只保留 markdown 汇总报告相关的部分（与 eval/run_ablation.py 共用 core，
避免同一份逻辑两处维护、行为漂移）。
"""

import argparse
from pathlib import Path
import asyncio
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx
from dotenv import load_dotenv

load_dotenv()

# 把项目根目录加进 sys.path，这样无论从哪个工作目录执行
# `python eval/run_eval.py`，`from eval.eval_core import ...` /
# `from agent import ...` 都能正常解析，不依赖调用者提前设置 PYTHONPATH。
_PROJECT_ROOT: str = str(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from eval.eval_core import (  #（sys.path 必须先于这行执行）
    CASE_DIRS,
    AgentConfig,
    ArtifactError,
    CaseOutcome,
    EvalAborted,
    EvalCase,
    InfraFailureStreak,
    _METRIC_ORDER,
    _SUITE_LABELS,
    _get_git_info,
    compute_metrics,
    ensure_artifact_dir_available,
    load_cases,
    redact_outcome_failure_fields,
    share_sensitive_values_across_runs,
    summarize_requests,
    render_failure_table,
    render_group_tables,
    resolve_suites,
    run_one_case,
    select_cases,
    write_artifact,
)
from eval.resume import ResumeError, ResumeOptions, add_resume_arguments, resume_options, run_resumable

logger = logging.getLogger(__name__)

_SUMMARY_PATH = os.path.join(_PROJECT_ROOT, "eval", "eval_summary.md")

# [R3-5] public suite 礼貌性约束：同一域名请求间最小间隔（秒）。
# 实现者判断点：2 秒足以避免对目标站点造成突发请求压力，同时不过分拖慢 eval。
_PUBLIC_REQUEST_MIN_INTERVAL = 2.0

_ARTIFACT_DIR_NAME_RE = re.compile(r"^eval-(\d{8})$")

# 记录各域名最近一次访问时间，用于同域名礼貌性间隔控制
_last_domain_access: dict[str, float] = {}


def _is_valid_artifact_dir(artifact_dir: str) -> bool:
    """Return whether an Eval artifact path uses the reviewed date-based name.

    The parent directory intentionally remains configurable for test isolation, while
    the final path component is stable for committed Eval evidence.
    """
    name = os.path.basename(os.path.normpath(artifact_dir))
    match = _ARTIFACT_DIR_NAME_RE.fullmatch(name)
    if match is None:
        return False
    try:
        datetime.strptime(match.group(1), "%Y%m%d")
    except ValueError:
        return False
    return True


def _artifact_dir_argument(value: str) -> str:
    """Argparse validator for the committed Eval artifact naming contract."""
    if not _is_valid_artifact_dir(value):
        raise argparse.ArgumentTypeError(
            "artifact directory must end with eval-YYYYMMDD (for example "
            "eval/artifacts/eval-20260725)"
        )
    return value


def _render_summary_md(
    suite_metrics: dict[str, dict[str, str]],
    all_outcomes: dict[str, list[CaseOutcome]],
) -> str:
    """按实际跑过的 suite 动态生成列，避免例如只跑 local 时表格里出现空的公开网页列。"""
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    lines = [f"# Eval Summary — {date_str}", ""]

    suites_present = [s for s in ("local", "public") if s in suite_metrics]

    header = "| 指标 | " + " | ".join(_SUITE_LABELS[s] for s in suites_present) + " |"
    divider = "|" + "---|" * (len(suites_present) + 1)
    lines.append(header)
    lines.append(divider)
    for metric in _METRIC_ORDER:
        # stable_pass_rate 只在多轮运行时存在，单跑时整行不出现。
        if not all(metric in suite_metrics[s] for s in suites_present):
            continue
        row_values = " | ".join(suite_metrics[s][metric] for s in suites_present)
        lines.append(f"| {metric} | {row_values} |")

    for suite in suites_present:
        group_lines = render_group_tables(all_outcomes[suite])
        if group_lines:
            lines.append("")
            lines.append(f"## {_SUITE_LABELS[suite]}")
            lines.extend(group_lines)

    lines.append("")
    lines.extend(render_failure_table(suites_present, all_outcomes))
    return "\n".join(lines) + "\n"


def _log_case_completion(outcome: CaseOutcome) -> None:
    """记录 case 结果；所有来自 outcome 的自由文本先走 T1 脱敏边界。"""
    case_id = outcome.case.get("id", "?")
    status = "PASS" if outcome.succeeded else "FAIL"
    safe_task, safe_reason = redact_outcome_failure_fields(outcome)
    logger.info("case %s 完成: %s（任务：%s）", case_id, status, safe_task)
    if not outcome.succeeded:
        logger.warning("case %s 失败原因: %s", case_id, safe_reason)


def _check_robots_txt(url: str) -> bool:
    """[R3-5] 检查 URL 是否被目标站点的 robots.txt 允许。

    public suite 礼貌性约束之一。使用 httpx 同步获取 robots.txt（设置超时），
    用 RobotFileParser 判定是否允许 WebAgent 访问。
    无法获取 robots.txt（网络错误、404 等）时保守地返回 True（允许），
    避免因 robots.txt 不可达而阻止正常评测。
    """
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    rp = RobotFileParser()
    try:
        resp = httpx.get(robots_url, timeout=5, follow_redirects=True)
        if resp.status_code == 200:
            rp.parse(resp.text.splitlines())
            return rp.can_fetch("WebAgent", url)
        # 404 或其他状态码：没有 robots.txt 限制，允许
        return True
    except (httpx.RequestError, OSError, ValueError) as exc:
        logger.warning(
            "无法获取 robots.txt: %s，保守允许访问（%s）",
            robots_url,
            type(exc).__name__,
        )
        return True


async def _enforce_domain_politeness(url: str) -> None:
    """[R3-5] 同一域名请求间增加最小间隔。

    public suite 礼貌性约束之一。记录各域名最近一次访问时间，
    若距上次访问不足 _PUBLIC_REQUEST_MIN_INTERVAL 秒则等待。
    """
    parsed = urlparse(url)
    domain = parsed.netloc
    now = time.monotonic()
    last = _last_domain_access.get(domain)
    if last is not None:
        elapsed = now - last
        if elapsed < _PUBLIC_REQUEST_MIN_INTERVAL:
            wait = _PUBLIC_REQUEST_MIN_INTERVAL - elapsed
            logger.info("域名 %s 礼貌性等待 %.1f 秒", domain, wait)
            await asyncio.sleep(wait)
    _last_domain_access[domain] = time.monotonic()


async def _run_suite(
    suite: str,
    config: AgentConfig,
    cases: list[EvalCase] | None = None,
    run_count: int = 1,
    state_path: Path | None = None,
) -> list[CaseOutcome]:
    """运行一个 suite 的 case，返回"一次运行一条记录"的扁平列表。

    cases 缺省为 None 时跑该 suite 下全部 case；调用方也可以传入已经按
    --cases / --level 过滤好的子集，此时 robots.txt 检查、域名礼貌性间隔、
    case_delay 这些约束仍然照常生效——过滤只决定跑哪些，不改变怎么跑。

    run_count > 1 时按**轮次**外层循环（跑完整套再跑第二轮），而不是同一条
    case 连跑 n 次。理由是把时段性噪声（模型服务抖动、外网波动）摊到所有
    case 上，而不是集中砸在某一条身上——后者会让"这条 case 不稳定"和
    "跑它的那三分钟不稳定"变得无法区分。run_ablation.py 的多轮实现同理。

    连续多条 case 因基础设施故障失败时抛 EvalAborted 中止，不把剩下的 case
    跑完（见 InfraFailureStreak）。
    """
    if cases is None:
        cases = load_cases(CASE_DIRS[suite])
    outcomes: list[CaseOutcome] = []
    infra_streak = InfraFailureStreak(state_path=state_path)
    for run_idx in range(run_count):
        if run_count > 1:
            # run_index 从 0 起序列化，但日志按人类习惯显示第 1..n 轮。
            logger.info("suite=%s 第 %d/%d 轮开始", suite, run_idx + 1, run_count)
        for idx, case in enumerate(cases):
            infra_streak.check()
            case_id = case.get("id", "?")

            # [R3-5] public suite 礼貌性约束：robots.txt 检查 + 域名间隔
            if suite == "public":
                url = case.get("url", "")
                if url and not _check_robots_txt(url):
                    logger.warning("case %s 的 URL 被 robots.txt 禁止，跳过: %s", case_id, url)
                    outcome = CaseOutcome(case=case, run_index=run_idx)
                    outcome.crash_reason = "robots_txt_disallowed"
                    outcome.agent_request_usage = summarize_requests([])
                    outcome.judge_request_usage = summarize_requests([])
                    outcomes.append(outcome)
                    continue
                if url:
                    await _enforce_domain_politeness(url)

            logger.info("开始运行 case %s", case_id)
            with infra_streak.record_interruption():
                outcome = await run_one_case(case, config)
            outcome.run_index = run_idx
            _log_case_completion(outcome)
            outcomes.append(outcome)
            infra_streak.record(outcome)
            # 免费模型 RPM 较低，case 之间主动等待可避免触发 429。
            # 付费模型保持默认 case_delay=0，此分支不会执行。
            # 轮次之间同样要等——跨轮的第一条 case 紧跟着上一轮最后一条，
            # 对限流来说和普通的相邻 case 没有区别。
            is_last = run_idx == run_count - 1 and idx == len(cases) - 1
            if config.case_delay > 0 and not is_last:
                logger.info(
                    "case_delay=%.0fs：等待 %.0f 秒后运行下一个 case（可通过 WEBAGENT_CASE_DELAY=0 关闭）",
                    config.case_delay, config.case_delay,
                )
                await asyncio.sleep(config.case_delay)
    return outcomes


def _parse_case_ids(case_arg: str | None) -> list[str] | None:
    """把 --cases/--case 的原始字符串解析成 case id 列表；空值返回 None（表示不过滤）。

    容忍两种历史写法：条目带 .json 后缀（旧 --case 支持传文件名），以及
    分隔符两侧的空格。全部条目都是空白时按"没有过滤条件"处理，避免
    `--cases ""` 这种输入静默地把选择集清空。
    """
    if not case_arg:
        return None
    ids = [item.strip().removesuffix(".json") for item in case_arg.split(",")]
    ids = [item for item in ids if item]
    return ids or None


async def main_async(
    suite_arg: str,
    case_arg: str | None = None,
    artifact_dir: str | None = None,
    archive_case_ids: list[str] | None = None,
    levels: list[str] | None = None,
    run_count: int = 1,
    infra_state_dir: Path | None = None,
    recovery: ResumeOptions | None = None,
) -> None:
    """跑一次批量评测。

    case_arg 是逗号分隔的 case id 列表（如 "L18,L19"），缺省表示不按 id 过滤；
    levels 是要跑的分级（如 ["L2"]），缺省表示不按分级过滤。两者是与关系。

    run_count 是每条 case 的运行次数（默认 1）。>1 时 task_success_rate 的
    分母变成 run 数，并额外产出 stable_pass_rate（分母是 case 数）。
    """
    if artifact_dir and not _is_valid_artifact_dir(artifact_dir):
        raise ValueError(
            "artifact directory must end with eval-YYYYMMDD (for example "
            "eval/artifacts/eval-20260725)"
        )
    if artifact_dir:
        # 开跑前就确认目录可用：写 artifact 是最后一步，撞上占用要几小时后才知道。
        try:
            ensure_artifact_dir_available(artifact_dir, infra_state_dir=infra_state_dir)
        except ArtifactError as exc:
            logger.error("%s", exc)
            sys.exit(1)
    git_info = _get_git_info() if artifact_dir else None
    config = AgentConfig.from_env()
    if recovery is not None:
        if archive_case_ids or infra_state_dir:
            raise ResumeError("恢复归档保留私有轨迹引用，请省略 --archive-case-traces 和 --infra-state-dir")
        cases = select_cases(suite_arg, _parse_case_ids(case_arg), levels)
        suites = {suite: [case for case in cases if case["type"] == suite]
                  for suite in resolve_suites(suite_arg)}
        return await run_resumable(
            recovery, kind="eval", suites=suites, configs={"default": config}, run_count=run_count,
            run_case=run_one_case, on_completion=lambda _arm, outcome: _log_case_completion(outcome),
            artifact_dir=artifact_dir, robots=_check_robots_txt,
            public_interval=_PUBLIC_REQUEST_MIN_INTERVAL, trace_dir=config.trace_dir,
        )

    all_outcomes: dict[str, list[CaseOutcome]] = {}
    suite_metrics: dict[str, dict[str, str]] = {}

    case_ids = _parse_case_ids(case_arg)
    filtered = case_ids is not None or levels is not None

    if filtered:
        # 过滤后仍然逐 suite 运行，而不是把选中的 case 拍平成一个列表：
        # public suite 的 robots.txt 检查与域名礼貌性间隔是按 suite 归属决定的，
        # 拍平之后就无从判断某条 case 该不该走这套约束。
        selected = select_cases(suite_arg, case_ids, levels)
        if not selected:
            logger.error(
                "按 cases=%s / level=%s 过滤后没有任何可运行的 case，已终止",
                case_arg, levels,
            )
            sys.exit(1)
        logger.info(
            "本次只运行 %d 条 case: %s",
            len(selected), ",".join(c.get("id", "?") for c in selected),
        )
        # eval_summary.md 是固定路径的单份文件，跑子集会把上一次全量的结果覆盖掉。
        # 这里显式提醒，避免事后把一份子集报告误当成全量基线来比。
        logger.warning(
            "运行的是子集，%s 将只反映这 %d 条 case，不再是全量基线",
            _SUMMARY_PATH, len(selected),
        )

    work = []
    suite_ids = {c.get("id") for c in selected} if filtered else None
    for suite in resolve_suites(suite_arg):
        suite_cases = None
        if suite_ids is not None:
            suite_cases = [c for c in load_cases(CASE_DIRS[suite]) if c.get("id") in suite_ids]
            if not suite_cases:
                continue
        state_options = {"state_path": infra_state_dir / f"eval-{suite}.json"} if infra_state_dir else {}
        work.append((suite, suite_cases, state_options))

    try:
        for _, _, state_options in work:
            if state_options:
                InfraFailureStreak(**state_options).check()
        for suite, suite_cases, state_options in work:
            outcomes = await _run_suite(suite, config, suite_cases, run_count=run_count, **state_options)
            if not outcomes:
                logger.warning("suite=%s 没有可运行的 case，已跳过该 suite 的汇总", suite)
                continue
            # 同一条 case 各轮登记的敏感输入在落盘前合并。
            share_sensitive_values_across_runs(outcomes)
            all_outcomes[suite] = outcomes
            suite_metrics[suite] = compute_metrics(outcomes)
    except EvalAborted as exc:
        logger.error("%s", exc)
        logger.error(
            "本次结果不可用，%s 与 artifact 都不会写出；请先修好运行环境再从头重跑",
            _SUMMARY_PATH,
        )
        sys.exit(1)

    if not suite_metrics:
        logger.warning("本次运行没有任何 suite 产出结果，仍会写出一份空的 eval_summary.md")

    summary_md = _render_summary_md(suite_metrics, all_outcomes)
    with open(_SUMMARY_PATH, "w", encoding="utf-8") as f:
        f.write(summary_md)

    print(summary_md)
    print(f"已写入 {_SUMMARY_PATH}")

    # DS-R3: 生成可提交 artifact
    if artifact_dir:
        try:
            write_artifact(
                artifact_dir=artifact_dir,
                all_outcomes=all_outcomes,
                suite_metrics=suite_metrics,
                config=config,
                suite_arg=suite_arg,
                case_arg=case_arg,
                archive_case_ids=archive_case_ids,
                git_info=git_info,
            )
            print(f"artifact 已生成: {os.path.abspath(artifact_dir)}")
        except ArtifactError as exc:
            logger.error("生成 artifact 失败: %s", type(exc).__name__)
            sys.exit(1)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="批量运行 WebAgent Eval Case")
    parser.add_argument(
        "--suite",
        choices=["local", "public", "all"],
        default="all",
        help="要运行的 case 套件（默认 all）",
    )
    parser.add_argument(
        "--cases",
        default=None,
        help="逗号分隔的 case id 列表（如 L18,L19），缺省表示跑该 suite 下全部 case",
    )
    parser.add_argument(
        "--case",
        default=None,
        help="[已废弃] --cases 的旧名字，只接受单个 case ID 或文件名；请改用 --cases",
    )
    parser.add_argument(
        "--level",
        default=None,
        help="只跑指定分级的 case，逗号分隔（如 L2 或 L2,L3）；可与 --cases 叠加（与关系）",
    )
    parser.add_argument(
        "--run-count",
        type=int,
        default=1,
        help="每条 case 运行几次（默认 1）。多轮运行会额外报告 stable_pass_rate，"
             "即计分轮均通过的用例占比，分母为至少有一轮计分的用例数。",
    )
    parser.add_argument(
        "--artifact-dir",
        default=None,
        type=_artifact_dir_argument,
        help="指定 artifact 输出目录（相对路径），生成可提交的评测证据",
    )
    parser.add_argument(
        "--archive-case-traces",
        default=None,
        help="逗号分隔的 case ID 列表，归档指定 case 的 trace（仅在 --artifact-dir 有效时生效）",
    )
    parser.add_argument("--infra-state-dir", type=Path, help="跨分片保留连续故障状态，每个实验版本使用独立目录")
    add_resume_arguments(parser)
    args = parser.parse_args()
    recovery = resume_options(parser, args)

    if args.run_count < 1:
        parser.error(f"--run-count 必须 >= 1，收到: {args.run_count}")

    # --case 是 --cases 的历史别名。两个都给且不一致时直接报错，不猜用户想要哪个。
    if args.case and args.cases and args.case != args.cases:
        parser.error("--case 与 --cases 同时给出且取值不同，请只用 --cases")
    case_arg = args.cases or args.case
    if args.case and not args.cases:
        logger.warning("--case 已废弃，请改用 --cases（本次按 --cases %s 处理）", args.case)

    levels: list[str] | None = None
    if args.level:
        levels = [lv.strip().upper() for lv in args.level.split(",") if lv.strip()]
        unknown = [lv for lv in levels if lv not in {"L1", "L2", "L3"}]
        if unknown:
            parser.error(f"--level 只接受 L1/L2/L3，收到: {','.join(unknown)}")

    # 解析 archive-case-traces
    archive_case_ids: list[str] | None = None
    if args.archive_case_traces:
        archive_case_ids = [c.strip() for c in args.archive_case_traces.split(",") if c.strip()]
        if not args.artifact_dir:
            logger.warning("--archive-case-traces 仅在指定 --artifact-dir 时有效，已忽略")
            archive_case_ids = None

    try:
        asyncio.run(main_async(
            args.suite,
            case_arg,
            artifact_dir=args.artifact_dir,
            archive_case_ids=archive_case_ids,
            levels=levels,
            run_count=args.run_count,
            **({"infra_state_dir": args.infra_state_dir} if args.infra_state_dir else {}),
            **({"recovery": recovery} if recovery else {}),
        ))
    except ResumeError as exc:
        logger.error("%s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
