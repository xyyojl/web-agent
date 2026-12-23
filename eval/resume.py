"""Opt-in durable execution for the two evaluation entry points."""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from filelock import FileLock, Timeout

from agent.chatgpt_auth import _profile_name
from agent.config import AgentConfig
from agent.privacy import redact_data, redact_text
from agent.request_usage import KEY_FIELDS, TOKEN_FIELDS, summarize_requests, validate_request_event
from eval.eval_core import (
    ArtifactError, CaseOutcome, EvalAborted, InfraFailureStreak, _build_case_record, _load_step_records,
    _get_git_info, aggregate_attempt_cost, aggregate_step_metrics, outcome_sensitive_values,
    ensure_artifact_dir_available, stable_counts, step_metric_entries_from_records,
)

logger = logging.getLogger(__name__)
_ROOT = Path(__file__).resolve().parent.parent
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")
_ID = re.compile(r"[a-f0-9]{32}\Z")
_DIGEST = re.compile(r"[a-f0-9]{64}\Z")
_STOP_REASONS = (None, "paused", "interrupted", "quota_exhausted", "provider_stopped", "environment_degraded", "state_error")
_TERMINAL_KEYS = (
    "succeeded", "verify_mode", "is_infra_error", "infra_failure_prefix", "judge_status",
    "score_exclusion", "completion_status", "failure_kind", "step_success_count", "step_total",
    "had_failed_step", "evidence_status", "safety_omitted_screenshots", "selector_level_counts",
    "non_click_steps", "step_durations_ms",
)
_CALLERS = ("planner", "selector", "extractor", "judge", "merged_decider", "other")
_LEGACY_FIELDS = ("calls", "input_tokens", "output_tokens", "cache_read_input_tokens")
_PHASES = ("agent", "judge")


class ResumeError(Exception):
    """A configuration, state, or recovery mismatch requiring operator attention."""


def _encoded(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def _digest(value) -> str:
    return hashlib.sha256(_encoded(value)).hexdigest()


def _write_json(path: Path, value) -> None:
    """Atomically replace durable state with a complete, already projected snapshot."""
    data = _encoded(value) + b"\n"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _read_json(path: Path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def _label(value: str) -> str:
    if _IDENTIFIER.fullmatch(value) is None:
        raise ResumeError("实验、窗口和用例标识只接受简短字母数字标识")
    return value


def _reset_time(value: str) -> float:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("重置时间须为带时区的 ISO-8601 时间") from None
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("重置时间须包含时区")
    return parsed.timestamp()


def add_resume_arguments(parser) -> None:
    parser.add_argument("--resume-dir", type=Path, help="本次实验专用的私有状态目录")
    parser.add_argument("--experiment-id", help="新建与恢复时均使用相同实验标识")
    parser.add_argument("--slice", dest="unit_slice", help="全局单元的 0 起始半开区间 START:STOP")
    parser.add_argument("--max-units", type=int, help="本次窗口能覆盖的完整题或配对数")
    parser.add_argument("--window", help="本次额度窗口的短标识")
    parser.add_argument("--window-reset-at", type=_reset_time, help="已知自然重置时刻，带时区")
    parser.add_argument("--report-only", action="store_true", help="从已保存的状态结算，不派发任务")
    parser.add_argument("--seal", action="store_true", help="因运行环境降级封存实验")
    parser.add_argument("--import-state", type=Path, action="append", default=[], help="导入同清单的私有状态")
    parser.add_argument("--pause-file", type=Path, help="该文件出现后在下一完整单元前暂停")


@dataclass(frozen=True)
class ResumeOptions:
    directory: Path
    experiment_id: str
    window: str | None
    unit_slice: str | None = None
    max_units: int | None = None
    reset_at: float | None = None
    report_only: bool = False
    seal: bool = False
    imports: tuple[Path, ...] = ()
    pause_file: Path | None = None


def resume_options(parser, args) -> ResumeOptions | None:
    if args.resume_dir is None:
        if any((args.experiment_id, args.window, args.unit_slice, args.max_units is not None,
                args.window_reset_at is not None, args.report_only, args.seal, args.import_state, args.pause_file)):
            parser.error("恢复选项需要 --resume-dir")
        return None
    if args.infra_state_dir:
        parser.error("恢复入口已保存跨片故障计数，请省略 --infra-state-dir")
    if not args.experiment_id or (not args.report_only and not args.seal and not args.window):
        parser.error("恢复入口需要 --experiment-id，执行时还需指定 --window")
    if args.max_units is not None and args.max_units < 1:
        parser.error("--max-units 必须大于 0")
    return ResumeOptions(
        args.resume_dir, args.experiment_id, args.window, args.unit_slice, args.max_units,
        args.window_reset_at, args.report_only, args.seal, tuple(args.import_state), args.pause_file,
    )


@dataclass(frozen=True)
class Unit:
    suite: str
    index: int
    round: int
    case: dict
    arms: tuple[str, ...]

    @property
    def key(self) -> str:
        return f"{self.suite}/{self.round}/{self.case['id']}"


def _file_fingerprint(paths) -> str:
    return _digest([(str(p.relative_to(_ROOT)), hashlib.sha256(p.read_bytes()).hexdigest())
                    for p in sorted(paths) if p.is_file()])


def _manifest(experiment_id, kind, units, configs, excluded, trace_root, git_info):
    sha, dirty = git_info
    source_files = [*(_ROOT / "agent").rglob("*.py"), *(_ROOT / "eval").rglob("*.py"),
                    _ROOT / "pyproject.toml", _ROOT / "uv.lock"]
    endpoint = os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
    settings = {}
    for arm, config in configs.items():
        settings[arm] = asdict(config)
        settings[arm].pop("trace_dir")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}", config.model):
            raise ResumeError("模型标识格式不适用于恢复清单")
    return {
        "version": 1, "experiment_id": _label(experiment_id), "kind": kind,
        "git_commit": sha, "git_dirty": dirty,
        "code_fingerprint": _file_fingerprint(source_files),
        "fixture_fingerprint": _file_fingerprint((_ROOT / "eval/pages").rglob("*")),
        "settings_fingerprint": _digest({
            "agent": settings, "anthropic_endpoint": endpoint if any(
                cfg.llm_provider == "anthropic" for cfg in configs.values()
            ) else None,
            "chatgpt_profile": {
                "name": _profile_name(),
                "config_root": str(Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config").resolve()),
            } if any(cfg.llm_provider == "chatgpt" for cfg in configs.values()) else None,
            "python": list(sys.version_info[:3]),
            "playwright": version("playwright"),
            "trace_root": str(trace_root),
        }),
        "arms": list(configs), "excluded_cases": sorted(excluded),
        "models": {arm: {"provider": _label(cfg.llm_provider), "model": cfg.model}
                   for arm, cfg in configs.items()},
        "units": [{"key": u.key, "index": u.index, "suite": u.suite, "case_id": _label(u.case["id"]),
                   "round": u.round, "arms": list(u.arms), "case_fingerprint": _digest(u.case)}
                  for u in units],
    }


def _legacy_usage(values: dict) -> dict:
    return {
        caller: {key: count for key in _LEGACY_FIELDS
                 if type(count := bucket.get(key)) is int and count >= 0}
        for caller, bucket in values.items() if caller in _CALLERS and isinstance(bucket, dict)
    }


def _safe_agent(outcome: CaseOutcome) -> dict | None:
    result = outcome.agent_result
    if result is None:
        return None
    return {
        "success": result["success"], "steps": result["steps"], "duration_s": result["duration_s"],
        "completion_status": result.get("completion_status"), "llm_usage": _legacy_usage(result["llm_usage"]),
    }


def _report_output(trace_dir: str) -> str | dict | None:
    try:
        report = _read_json(Path(trace_dir) / "report.json")
    except (OSError, ValueError):
        return None
    if not isinstance(report, dict) or report.get("privacy_redaction_version") != 1:
        return None
    output = report.get("output")
    return output if isinstance(output, (str, dict)) else None


def _output_digest(output: str | dict | None, sensitive_values: set[str] | None = None) -> str | None:
    if not isinstance(output, (str, dict)):
        return None
    try:
        encoded = _encoded(output)
    except (TypeError, ValueError, RecursionError):
        return None
    if sensitive_values is not None:
        # Structured answers can also contain sensitive text in object keys.
        text = encoded.decode("utf-8")
        if redact_text(text, sensitive_values) != text:
            return None
    return hashlib.sha256(encoded).hexdigest()


def _trace_path(trace_root: Path, outcome: CaseOutcome) -> str | None:
    trace = (outcome.agent_result or {}).get("trace_dir")
    if not trace:
        return None
    path = Path(trace).resolve()
    if path.parent != trace_root or not _IDENTIFIER.fullmatch(path.name):
        return None
    return path.name


def _checkpoint(outcome: CaseOutcome, trace_root: Path) -> dict:
    # Only a digest of the unchanged, already safe report output may enter state.
    # The report remains the source of the input on recovery.
    trace = _trace_path(trace_root, outcome)
    output = (outcome.agent_result or {}).get("output")
    proof = None
    if (
        trace and outcome.case.get("verify_mode") in ("llm_judge", "exact", "contains", "json_schema")
        and not outcome.needs_input
        and outcome.agent_result["success"]
    ):
        sensitive_values = outcome_sensitive_values(outcome)
        if output == redact_data(output, sensitive_values):
            digest = _output_digest(output, sensitive_values)
            if digest is not None and digest == _output_digest(_report_output(str(trace_root / trace))):
                proof = digest
    checkpoint = {
        "agent": _safe_agent(outcome), "trace": trace, "verification_input_digest": proof,
        "agent_request_usage": _safe_usage(outcome.agent_request_usage),
    }
    _validate_result(checkpoint, terminal=False)
    return checkpoint


def _terminal(outcome: CaseOutcome, suite: str, trace_root: Path) -> dict:
    row = _build_case_record(outcome, suite)
    result = {field: row[field] for field in _TERMINAL_KEYS if field in row}
    result.update(
        agent_result=_safe_agent(outcome), trace=_trace_path(trace_root, outcome),
        verify_llm_usage=_legacy_usage(outcome.verify_llm_usage),
        agent_request_usage=_safe_usage(outcome.agent_request_usage),
        judge_request_usage=_safe_usage(outcome.judge_request_usage),
    )
    _validate_result(result, terminal=True)
    return result


def _restore_verification(record: dict, trace_root: Path, case: dict) -> CaseOutcome | None:
    if not record or not record["verification_input_digest"] or not record["trace"]:
        return None
    trace = trace_root / record["trace"]
    output = _report_output(str(trace))
    if _output_digest(output) != record["verification_input_digest"]:
        return None
    return CaseOutcome(
        case=case, agent_result={**record["agent"], "output": output, "trace_dir": str(trace),
                                 "fail_reason": None, "task": "", "task_id": case["id"],
                                 "url": case["url"], "last_screenshot": None},
        agent_request_usage=record["agent_request_usage"], step_records=_load_step_records(str(trace)),
    )


def _events(directories):
    events = {phase: [] for phase in _PHASES}
    for directory in directories:
        for path in sorted(directory.glob("*/requests.jsonl")):
            lines = path.read_bytes().splitlines(keepends=True)
            for number, line in enumerate(lines, 1):
                if not line.endswith(b"\n") and number == len(lines):
                    continue
                try:
                    value = json.loads(line)
                    validate_request_event(value)
                except (ValueError, KeyError, TypeError, AttributeError):
                    raise ResumeError("请求日志含无效事件") from None
                events[value["phase"]].append(value)
    return events


def _attempt_cost(record: dict, root: Path, seen: set) -> tuple[dict, list[dict]]:
    dispatches = record["dispatches"]
    journal = [_events([root / dispatch["id"]]) for dispatch in dispatches]
    per_dispatch = []
    for dispatch, journal_events in zip(dispatches, journal):
        row = {}
        for phase in _PHASES:
            key = f"{phase}_request_usage"
            events = journal_events[phase]
            ids = {tuple(event[field] for field in KEY_FIELDS) for event in events}
            if ids & seen:
                raise ResumeError("不同执行尝试引用同一个请求身份")
            seen.update(ids)
            snapshot = dispatch["usage"].get(key)
            if snapshot is not None:
                row[key] = snapshot
            elif events:
                # A durable journal prefix cannot prove that later requests were recorded.
                row[key] = summarize_requests(events)
                row[f"{phase}_usage_incomplete"] = True
            else:
                row[key] = None if dispatch["started"] is not None else summarize_requests([])
        per_dispatch.append(row)
    costs = {}
    for phase, aggregate in aggregate_attempt_cost(per_dispatch).items():
        key = f"{phase}_request_usage"
        incomplete = aggregate.pop("unknown_runs")
        costs[key] = aggregate if any(row[key] is not None for row in per_dispatch) else None
        if incomplete:
            costs[f"{phase}_usage_incomplete"] = True
    return costs, per_dispatch


def _indices(value: str | None, length: int) -> range:
    if value is None:
        return range(length)
    match = re.fullmatch(r"(\d+):(\d+)", value)
    if not match:
        raise ResumeError("--slice 使用 START:STOP 格式")
    start, stop = map(int, match.groups())
    if not 0 <= start < stop <= length:
        raise ResumeError("--slice 超出冻结清单")
    return range(start, stop)


def _validate_numbers(value, keys) -> None:
    if set(value) - set(keys) or any(type(n) not in (int, float) or n < 0 for n in value.values()):
        raise ResumeError("状态包含未知计量字段")


def _validate_usage(value) -> None:
    if value is None:
        return
    totals = dict(value)
    tokens = totals.pop("tokens")
    _validate_numbers(totals, set(summarize_requests([])) - {"tokens"})
    if set(tokens) != set(TOKEN_FIELDS):
        raise ResumeError("状态包含未知 Token 字段")
    for counts in tokens.values():
        _validate_numbers(counts, ("known_total", "unknown_attempts"))


def _safe_usage(value) -> dict | None:
    if value is None:
        return None
    standard = summarize_requests([])
    return {
        key: value[key] for key in standard if key != "tokens"
    } | {
        "tokens": {
            field: {key: value["tokens"][field][key] for key in standard["tokens"][field]}
            for field in TOKEN_FIELDS
        }
    }


def _validate_agent(value) -> None:
    if value is None:
        return
    if (set(value) != {"success", "steps", "duration_s", "completion_status", "llm_usage"}
            or type(value["success"]) is not bool or value["completion_status"] not in (None, "answered", "needs_input")
            or value["llm_usage"] != _legacy_usage(value["llm_usage"])):
        raise ResumeError("状态包含未知 Agent 字段")
    _validate_numbers({"steps": value["steps"], "duration_s": value["duration_s"]}, ("steps", "duration_s"))


def _validate_result(value, *, terminal: bool) -> None:
    if value is None:
        return
    extra = ("agent_result", "trace", "verify_llm_usage", "agent_request_usage", "judge_request_usage")
    allowed = (*_TERMINAL_KEYS, *extra) if terminal else (
        "agent", "trace", "verification_input_digest", "agent_request_usage",
    )
    if set(value) - set(allowed):
        raise ResumeError("状态包含未知执行字段")
    if value["trace"] is not None:
        _label(value["trace"])
    _validate_agent(value["agent_result" if terminal else "agent"])
    _validate_usage(value.get("agent_request_usage"))
    if not terminal:
        if value["verification_input_digest"] is not None and not _DIGEST.fullmatch(value["verification_input_digest"]):
            raise ResumeError("无效判题输入摘要")
        return
    _validate_usage(value.get("judge_request_usage"))
    if value["verify_llm_usage"] != _legacy_usage(value["verify_llm_usage"]):
        raise ResumeError("状态包含未知 Judge 用量字段")
    enums = {
        "verify_mode": (None, "exact", "contains", "json_schema", "llm_judge", "safety_block"),
        "infra_failure_prefix": (None, "open_failed:", "llm_unavailable:", "llm_error:", "runner_crash:"),
        "judge_status": ("not_run", "passed", "failed", "unavailable", "unparseable"),
        "score_exclusion": (None, "infrastructure", "judge_unavailable", "judge_unparseable", "robots_denied"),
        "completion_status": (None, "answered", "needs_input"),
        "failure_kind": ("", "基础设施故障", "Judge 无法判定", "输出约束违规", "任务失败"),
        "evidence_status": ("complete", "safety_omitted", "missing", "incomplete", "not_applicable", "not_dispatched"),
    }
    for key, allowed_values in enums.items():
        if key in value and value[key] not in allowed_values:
            raise ResumeError(f"状态包含未知结构化结果（{key}）")
    for key in ("succeeded", "is_infra_error", "had_failed_step"):
        if type(value[key]) is not bool:
            raise ResumeError("状态含无效判定字段")
    _validate_numbers({k: value[k] for k in ("step_success_count", "step_total", "non_click_steps",
                                             "safety_omitted_screenshots")},
                      ("step_success_count", "step_total", "non_click_steps", "safety_omitted_screenshots"))
    _validate_numbers(value["selector_level_counts"], ("css", "text", "role", "miss", "unresolved"))
    _validate_numbers({i: n for i, n in enumerate(value["step_durations_ms"]) if n is not None},
                      range(len(value["step_durations_ms"])))


class State:
    def __init__(self, directory: Path, manifest: dict):
        self.path = directory / "state.json"
        self.manifest = manifest
        if self.path.exists():
            self.data = self.read(self.path)
            self.manifest = self.data["manifest"]
        else:
            self.data = {"manifest": manifest, "attempts": {}, "domains": {}, "stop_reason": None}
            self.save()

    def read(self, path: Path) -> dict:
        data = _read_json(path)
        # Publication can change checkout dirtiness without changing any frozen input.
        def identity(manifest):
            return {key: value for key, value in manifest.items() if key != "git_dirty"}

        if (set(data) != {"manifest", "attempts", "domains", "stop_reason"}
                or identity(data["manifest"]) != identity(self.manifest)
                or type(data["manifest"].get("git_dirty")) is not bool):
            raise ResumeError("状态与冻结的实验清单不一致")
        if data["stop_reason"] not in _STOP_REASONS:
            raise ResumeError("状态包含未知停止原因")
        unit_arms = {u["key"]: set(u["arms"]) for u in self.manifest["units"]}
        dispatch_ids = set()
        attempt_ids = set()
        for key, attempts in data["attempts"].items():
            if key not in unit_arms:
                raise ResumeError("状态含未计划的单元")
            for attempt in attempts:
                if (set(attempt) != {"id", "arms"} or not _ID.fullmatch(attempt["id"])
                        or attempt["id"] in attempt_ids or set(attempt["arms"]) - unit_arms[key]):
                    raise ResumeError("无效配对身份")
                attempt_ids.add(attempt["id"])
                for record in attempt["arms"].values():
                    if set(record) != {"dispatches", "agent", "terminal"} or not record["dispatches"]:
                        raise ResumeError("无效执行记录")
                    _validate_result(record["agent"], terminal=False)
                    _validate_result(record["terminal"], terminal=True)
                    for dispatch in record["dispatches"]:
                        if (set(dispatch) != {"id", "window", "reset_at", "started", "ended", "phase", "usage"}
                                or not _ID.fullmatch(dispatch["id"]) or dispatch["id"] in dispatch_ids
                                or dispatch["phase"] not in _PHASES):
                            raise ResumeError("无效请求归属")
                        dispatch_ids.add(dispatch["id"])
                        _label(dispatch["window"])
                        _validate_numbers({k: dispatch[k] for k in ("reset_at", "started", "ended")
                                           if dispatch[k] is not None}, ("reset_at", "started", "ended"))
                        if set(dispatch["usage"]) - {f"{phase}_request_usage" for phase in _PHASES}:
                            raise ResumeError("状态包含未知阶段用量")
                        for usage in dispatch["usage"].values():
                            _validate_usage(usage)
        for domain, stamp in data["domains"].items():
            if not _DIGEST.fullmatch(domain) or type(stamp) not in (int, float) or stamp < 0:
                raise ResumeError("无效公网间隔记录")
        return data

    def save(self) -> None:
        _write_json(self.path, self.data)

    def import_from(self, paths) -> None:
        imported_states = [self.read(p / "state.json") for p in paths]
        by_id = {a["id"]: (key, a) for key, items in self.data["attempts"].items() for a in items}
        dispatch_ids = {d["id"] for _, attempt in by_id.values()
                        for record in attempt["arms"].values() for d in record["dispatches"]}
        for source in imported_states:
            for key, attempts in source["attempts"].items():
                local = self.data["attempts"].setdefault(key, [])
                for attempt in attempts:
                    existing = by_id.get(attempt["id"])
                    if existing is not None:
                        if existing != (key, attempt):
                            raise ResumeError("相同尝试身份的内容冲突，原始状态已保留")
                        continue
                    incoming = {d["id"] for record in attempt["arms"].values() for d in record["dispatches"]}
                    if dispatch_ids & incoming:
                        raise ResumeError("相同执行身份归属冲突，原始状态已保留")
                    dispatch_ids.update(incoming)
                    local.append(attempt)
                    by_id[attempt["id"]] = (key, attempt)
            for domain, timestamp in source["domains"].items():
                self.data["domains"][domain] = max(timestamp, self.data["domains"].get(domain, 0))
            if source["stop_reason"] == "environment_degraded":
                self.data["stop_reason"] = "environment_degraded"
        if imported_states:
            self.save()


def _complete(attempt, arms) -> bool:
    return all((attempt["arms"].get(arm) or {}).get("terminal") is not None for arm in arms)


def _selection(attempts, arms):
    def settlement_time(attempt):
        dispatches = [attempt["arms"][arm]["dispatches"][-1] for arm in arms]
        return max(d["ended"] or d["started"] for d in dispatches), attempt["id"]

    return min((a for a in attempts if _complete(a, arms)), key=settlement_time, default=None)


def _streaks(state, by_suite: bool, prefixes):
    options = {"prefixes": prefixes} if prefixes is not None else {}
    streaks = defaultdict(lambda: InfraFailureStreak(**options))
    chronological = []
    for unit in state.manifest["units"]:
        for attempt in state.data["attempts"].get(unit["key"], []):
            for record in attempt["arms"].values():
                terminal = record["terminal"]
                if terminal is not None:
                    dispatch = record["dispatches"][-1]
                    chronological.append((dispatch["ended"], dispatch["id"], unit, terminal))
    for _, dispatch_id, unit, terminal in sorted(chronological):
        streak = streaks[unit["suite"] if by_suite else "ablation"]
        # Robots 抑制派发不参与原有的连续失败计数。
        if terminal["evidence_status"] != "not_dispatched":
            streak.record(_streak_outcome(dispatch_id, terminal, unit["case_id"]))
    return streaks


def _streak_outcome(dispatch_id, result, case_id):
    return CaseOutcome(
        case={"id": case_id}, execution_id=dispatch_id, recorded_success=result["succeeded"],
        archived_scoring={k: result[k] for k in ("judge_status", "score_exclusion", "infra_failure_prefix")},
    )


def _window_segments(dispatch):
    if dispatch["started"] is None:
        return []
    label = dispatch["window"]
    reset = dispatch["reset_at"]
    if reset is None:
        return [label]
    if dispatch["started"] >= reset:
        return [label + "/after_reset"]
    if dispatch["ended"] is None:
        return ["unknown"]
    if dispatch["ended"] >= reset:
        return [label, label + "/after_reset"]
    return [label]


async def _polite(state, url, interval):
    domain = _digest(urlsplit(url).netloc.casefold())
    last = state.data["domains"].get(domain, 0)
    delay = min(interval, max(0, interval - (time.time() - last)))
    if delay:
        await asyncio.sleep(delay)
    state.data["domains"][domain] = time.time()
    state.save()
    return domain


async def _execute_arm(state, unit, arm, record, cfg, options, trace_root, run_case, on_completion, robots, interval):
    previous_agent = record["agent"]
    first_root = trace_root / record["dispatches"][0]["id"] if record["dispatches"] else None
    restored = _restore_verification(previous_agent, first_root, unit.case) if first_root else None
    public_preflight = unit.suite == "public" and restored is None
    new_dispatch = {
        "id": uuid4().hex, "window": options.window, "reset_at": options.reset_at,
        "started": None if public_preflight else time.time(), "ended": None,
        "phase": "judge" if restored else "agent",
        "usage": {"agent_request_usage": summarize_requests([])} if restored else {},
    }
    record["dispatches"].append(new_dispatch)
    state.save()
    dispatch_root = trace_root / new_dispatch["id"]
    allowed = True
    public_domain = None

    def save_agent(outcome):
        record["agent"] = _checkpoint(outcome, dispatch_root)
        new_dispatch["usage"]["agent_request_usage"] = record["agent"]["agent_request_usage"]
        state.save()

    def save_usage(outcome):
        if not restored:
            new_dispatch["usage"]["agent_request_usage"] = _safe_usage(outcome.agent_request_usage)
        new_dispatch["usage"]["judge_request_usage"] = _safe_usage(outcome.judge_request_usage)

    try:
        if public_preflight:
            public_domain = await _polite(state, unit.case["url"], interval)
            allowed = robots(unit.case["url"])
            if allowed:
                new_dispatch["started"] = time.time()
                state.save()
        if allowed:
            outcome = await run_case(
                unit.case, replace(cfg, trace_dir=str(dispatch_root)), checkpoint_agent=save_agent,
                resume_verification=restored, checkpoint_interruption=save_usage,
            )
        else:
            outcome = CaseOutcome(case=unit.case, crash_reason="robots_txt_disallowed",
                                  agent_request_usage=summarize_requests([]), judge_request_usage=summarize_requests([]))
    except (EvalAborted, asyncio.CancelledError, KeyboardInterrupt) as exc:
        if isinstance(exc, EvalAborted) and exc.interrupted_outcome is not None:
            save_usage(exc.interrupted_outcome)
        new_dispatch["ended"] = time.time()
        if public_domain is not None:
            state.data["domains"][public_domain] = new_dispatch["ended"]
        state.save()
        raise
    outcome.run_index = unit.round
    record["terminal"] = _terminal(outcome, unit.suite, first_root if restored else dispatch_root)
    save_usage(outcome)
    if not allowed:
        record["terminal"]["evidence_status"] = "not_dispatched"
        record["terminal"]["score_exclusion"] = "robots_denied"
    new_dispatch["ended"] = time.time()
    if public_domain is not None:
        state.data["domains"][public_domain] = new_dispatch["ended"]
    state.save()
    if allowed:
        logged = outcome
        if restored is not None:
            # Original browser_type values are intentionally unavailable on resume.
            # Keep the usual outcome class in logs without replaying free text.
            verdict = outcome.verify_result
            reason = outcome.judge_status if unit.case.get("verify_mode") == "llm_judge" else "local_verification"
            logged = replace(
                outcome, case={**outcome.case, "task": ""},
                verify_result={**verdict, "reason": reason} if verdict else None,
                crash_reason="judge_crash" if outcome.crash_reason else None,
            )
        on_completion(arm, logged)
    else:
        logger.info("[%s] case %s 跳过：robots.txt 禁止访问", arm, unit.case["id"])
    return allowed


def _attempt_record(state, unit, attempts, trace_root):
    if len(unit.arms) == 1 and attempts:
        history = sorted(attempts, key=lambda a: (a["arms"][unit.arms[0]]["dispatches"][0]["started"] or 0)
                         if a["arms"].get(unit.arms[0], {}).get("dispatches") else 0)
        last = history[-1]
        record = last["arms"].get(unit.arms[0])
        if record and record["dispatches"]:
            original = trace_root / record["dispatches"][0]["id"]
            if _restore_verification(record["agent"], original, unit.case):
                return last
    attempt = {"id": uuid4().hex, "arms": {}}
    attempts.append(attempt)
    state.save()
    return attempt


async def _run(state, units, options, configs, trace_root, run_case, on_completion, prefixes, robots, interval):
    by_suite = len(configs) == 1
    streaks = _streaks(state, by_suite, prefixes)
    remaining = options.max_units
    for i in _indices(options.unit_slice, len(units)):
        unit = units[i]
        attempts = state.data["attempts"].setdefault(unit.key, [])
        if _selection(attempts, unit.arms) is not None:
            continue
        if remaining == 0 or (options.pause_file is not None and options.pause_file.exists()):
            return "paused"
        streak = streaks[unit.suite if by_suite else "ablation"]
        attempt = _attempt_record(state, unit, attempts, trace_root)
        for arm in unit.arms:
            streak.check()
            record = attempt["arms"].setdefault(arm, {"dispatches": [], "agent": None, "terminal": None})
            logger.info("[%s] 第 %d 轮，开始运行 case %s", arm, unit.round + 1, unit.case["id"])
            allowed = await _execute_arm(state, unit, arm, record, configs[arm], options, trace_root,
                                         run_case, on_completion, robots, interval)
            if allowed:
                streak.record(_streak_outcome(record["dispatches"][-1]["id"], record["terminal"], unit.case["id"]))
            if configs[arm].case_delay:
                await asyncio.sleep(configs[arm].case_delay)
        if remaining is not None:
            remaining -= 1
    return None


def _result_metrics(rows, planned_rounds):
    scored = [row for row in rows if row["score_exclusion"] is None]
    by_case = defaultdict(list)
    for row in rows:
        if row["evidence_status"] != "not_dispatched":
            by_case[row["case_id"]].append(row)
    complete_sets = [runs for runs in by_case.values() if len(runs) == planned_rounds]
    stable_passes, stable_samples = stable_counts(
        [r["succeeded"] for r in runs if r["score_exclusion"] is None] for runs in by_case.values()
    )
    return {
        "selected": len(rows), "determinate": len(scored), "success_count": sum(r["succeeded"] for r in scored),
        "task_success_rate": sum(r["succeeded"] for r in scored) / len(scored) if scored else None,
        "complete_case_count": len(complete_sets), "stable_sample_cases": stable_samples,
        "stable_pass_count": stable_passes,
        "stable_pass_rate": stable_passes / stable_samples if stable_samples else None,
        "incomplete_case_ids": sorted(case for case, runs in by_case.items() if len(runs) < planned_rounds),
        "score_exclusions": dict(Counter(r["score_exclusion"] for r in rows if r["score_exclusion"])),
        "step_metrics": aggregate_step_metrics(step_metric_entries_from_records(rows)),
    }


def _public_result(state, trace_root):
    seen = set()
    costs, rows, physical = [], [], []
    metrics = defaultdict(list)
    started = set()
    coverage = Counter()
    pair_scores = Counter()
    excluded = set(state.manifest["excluded_cases"])
    windows = defaultdict(list)
    for unit in state.manifest["units"]:
        key, arms = unit["key"], unit["arms"]
        attempts = state.data["attempts"].get(key, [])
        selected = _selection(attempts, arms)
        if selected:
            coverage["complete_units"] += 1
            if len(arms) == 2 and all(
                selected["arms"][arm]["terminal"]["evidence_status"] != "not_dispatched" for arm in arms
            ):
                coverage["complete_pairs"] += 1
                if unit["case_id"] not in excluded:
                    a, b = (selected["arms"][arm]["terminal"] for arm in state.manifest["arms"])
                    if a["score_exclusion"] is None and b["score_exclusion"] is None:
                        pair_scores["determinate"] += 1
                        if a["succeeded"] == b["succeeded"]:
                            pair_scores["tie"] += 1
                        else:
                            pair_scores["baseline_win" if a["succeeded"] else "variant_win"] += 1
        def attempt_order(attempt):
            started_at = [d["started"] for row in attempt["arms"].values() for d in row["dispatches"]
                          if d["started"] is not None]
            return min(started_at, default=0), attempt["id"]

        for attempt in sorted(attempts, key=attempt_order):
            used_windows = set()
            for arm in arms:
                if arm not in attempt["arms"]:
                    continue
                record = attempt["arms"][arm]
                skipped = (record["terminal"] or {}).get("evidence_status") == "not_dispatched"
                if not skipped and any(dispatch["started"] is not None for dispatch in record["dispatches"]):
                    started.add((key, arm))
                cost, dispatch_costs = _attempt_cost(record, trace_root, seen)
                costs.extend(dispatch_costs)
                for dispatch, dispatch_cost in zip(record["dispatches"], dispatch_costs):
                    segments = _window_segments(dispatch)
                    used_windows.update(segments)
                    if segments:
                        windows[segments[0] if len(segments) == 1 else "cross_window"].append(dispatch_cost)
                entry = {
                    "unit": key, "arm": arm, "attempt_id": attempt["id"],
                    "selected": attempt is selected, "dispatches": [
                        {**dispatch, "usage": usage}
                        for dispatch, usage in zip(record["dispatches"], dispatch_costs)
                    ],
                    "terminal": record["terminal"] is not None, **cost,
                }
                evidence = (record["terminal"] or record["agent"] or {}).get("trace")
                entry["trace_ref"] = f"{record['dispatches'][0]['id']}/{evidence}" if evidence else None
                physical.append(entry)
                if attempt is selected:
                    if skipped:
                        coverage["not_dispatched_slots"] += 1
                    row = {
                        **record["terminal"], **cost,
                        "case_id": unit["case_id"], "suite": unit["suite"], "run_index": unit["round"],
                        "arm": arm, "execution_id": record["dispatches"][0]["id"], "trace_ref": entry["trace_ref"],
                    }
                    row.pop("trace", None)
                    rows.append(row)
                    if unit["case_id"] not in excluded:
                        metrics[f"{unit['suite']}/{arm}"].append(row)
            if (attempt is selected and len(arms) == 2 and len(used_windows) > 1
                    and all(attempt["arms"][arm]["terminal"]["evidence_status"] != "not_dispatched"
                            for arm in arms)):
                coverage["cross_window_pairs"] += 1
    rounds = 1 + max(unit["round"] for unit in state.manifest["units"])
    groups = {}
    for (suite, arm) in {(unit["suite"], arm) for unit in state.manifest["units"] for arm in unit["arms"]}:
        group = f"{suite}/{arm}"
        groups[group] = _result_metrics(metrics[group], rounds)
        planned = {u["case_id"] for u in state.manifest["units"]
                   if u["suite"] == suite and arm in u["arms"] and u["case_id"] not in excluded}
        groups[group]["planned_slots"] = len(planned) * rounds
        ran = {r["case_id"] for r in metrics[group] if r["evidence_status"] != "not_dispatched"}
        groups[group]["incomplete_case_ids"] = sorted(planned - ran | set(groups[group]["incomplete_case_ids"]))
    return {
        "resume_format_version": 1, "manifest": state.manifest,
        "stop_reason": state.data["stop_reason"], "cases": rows, "attempts": physical, "groups": groups,
        "planned_units": len(state.manifest["units"]), "complete_units": coverage["complete_units"],
        "planned_slots": sum(len(unit["arms"]) for unit in state.manifest["units"]),
        "started_slots": len(started), "selected_slots": len(rows),
        "not_dispatched_slots": coverage["not_dispatched_slots"],
        "complete_pairs": coverage["complete_pairs"], "cross_window_pairs": coverage["cross_window_pairs"],
        "business_pairs": {k: pair_scores[k] for k in ("determinate", "baseline_win", "variant_win", "tie")},
        "all_attempt_cost": aggregate_attempt_cost(costs),
        "window_cost": {label: aggregate_attempt_cost(entries) for label, entries in sorted(windows.items())},
    }


def _publish(path: Path, payload) -> None:
    ensure_artifact_dir_available(str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".resume-artifact-", dir=path.parent) as work:
        staging = Path(work) / "publish"
        staging.mkdir()
        _write_json(staging / "manifest.json", payload["manifest"])
        _write_json(staging / "results.json", payload)
        if path.is_dir():
            placeholder = path / ".gitkeep"
            if placeholder.exists():
                placeholder.rename(staging / ".gitkeep")
            path.rmdir()
        staging.rename(path)


async def run_resumable(
    options: ResumeOptions, *, kind: str, suites: dict[str, list], configs: dict[str, AgentConfig],
    run_count: int, run_case, on_completion, artifact_dir: str | None, robots, public_interval: float,
    trace_dir: str, excluded=(), prefixes=None,
):
    """Schedule complete units, settle the first complete attempt and publish safe results."""
    directory = options.directory.resolve()
    artifact = Path(artifact_dir).resolve() if artifact_dir else None
    trace_root = Path(trace_dir).resolve() / "resume" / _label(options.experiment_id)
    if any(p == directory or directory in p.parents or p in directory.parents
           for p in (trace_root, artifact) if p is not None):
        raise ResumeError("状态、轨迹及公开归档须使用各自的目录")
    if artifact is not None and (trace_root in artifact.parents or artifact in trace_root.parents or trace_root == artifact):
        raise ResumeError("公开归档不能包含私有轨迹")
    if artifact is not None:
        try:
            ensure_artifact_dir_available(str(artifact))
        except ArtifactError as exc:
            raise ResumeError(str(exc)) from None
    if options.window is not None:
        _label(options.window)
    labels = tuple(configs)
    cases = [(suite, case) for suite, rows in suites.items() for case in rows]
    units = []
    # Preserve the eval runner's suite-first execution; ablation interleaves the
    # selected cases across suites with a single global case index.
    blocks = [[pair for pair in cases if pair[0] == suite] for suite in suites] if len(labels) == 1 else [cases]
    for block in blocks:
        for round_index in range(run_count):
            for i, (suite, case) in enumerate(block):
                ordered = labels if (i + round_index) % 2 == 0 else labels[::-1]
                units.append(Unit(suite, i, round_index, case, ordered))
    if not units or len({unit.key for unit in units}) != len(units):
        raise ResumeError("冻结清单为空或存在重复用例")
    manifest = _manifest(options.experiment_id, kind, units, configs, excluded, trace_root, _get_git_info())
    if options.report_only and not options.imports and not (directory / "state.json").is_file():
        raise ResumeError("找不到可结算的实验状态")
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        raise ResumeError("状态目录权限须仅对当前用户开放")
    try:
        trace_root.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (
            FileLock(directory / "writer.lock", timeout=0, mode=0o600),
            FileLock(trace_root / "experiment.lock", timeout=0, mode=0o600),
        ):
            state = State(directory, manifest)
            state.import_from(options.imports)
            if options.seal:
                state.data["stop_reason"] = "environment_degraded"
                state.save()
            elif not options.report_only:
                if state.data["stop_reason"] == "environment_degraded":
                    raise ResumeError("环境降级批次已封存，恢复服务后请使用新实验标识")
                # If the process dies before it can record a reason, the durable
                # state still identifies the last invocation as interrupted.
                state.data["stop_reason"] = "interrupted"
                state.save()
                try:
                    state.data["stop_reason"] = await _run(
                        state, units, options, configs, trace_root, run_case, on_completion,
                        prefixes, robots, public_interval,
                    )
                except (asyncio.CancelledError, KeyboardInterrupt):
                    state.data["stop_reason"] = "interrupted"
                    state.save()
                    raise
                except EvalAborted as exc:
                    state.data["stop_reason"] = exc.reason
                    state.save()
                    if exc.reason not in ("quota_exhausted", "provider_stopped", "environment_degraded"):
                        raise
                state.save()
            payload = _public_result(state, trace_root)
            if artifact is not None:
                _publish(artifact, payload)
            print(f"实验 {options.experiment_id}：{payload['selected_slots']}/{payload['planned_slots']} 已结算，"
                  f"状态 {payload['stop_reason'] or 'ready'}")
            return payload
    except Timeout:
        raise ResumeError("该实验已有执行进程") from None
    except ArtifactError as exc:
        raise ResumeError(str(exc)) from None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ResumeError(f"无法读写实验状态（{type(exc).__name__}）") from None
