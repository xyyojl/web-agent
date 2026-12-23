import asyncio
import json
import os
import sys
from pathlib import Path
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from filelock import FileLock

from agent.exceptions import LLMProviderStopped
from agent.llm_usage import collect_llm_usage, current_accumulator
from agent.request_usage import summarize_requests
from agent.tracer import TraceLogger
from eval import eval_core, resume, run_ablation, run_eval


def _case(case_id, mode="exact", value="record"):
    return dict(id=case_id, task="read a fixed fixture", type="local", url="http://localhost:8080/",
                expected_output=value, verify_mode=mode, level="L2")


def _meter(ledger, phase):
    key = dict(run_id=ledger.run_id, phase=phase, logical_call_id=uuid4().hex, attempt=1)
    ledger.append(dict(**key, event="start", caller="judge" if phase == "judge" else "planner",
                       provider="anthropic"))
    ledger.append(dict(**key, event="native_response", snapshot_index=1, terminal=True, usage_present=True,
                       tokens={field: 5 if field == "output_tokens" else None for field in resume.TOKEN_FIELDS}))
    ledger.append(dict(**key, event="finish", duration_ms=1, terminal_stage="success"))


@pytest.fixture
def harness(tmp_path, monkeypatch):
    cases = [_case("L01"), _case("L02")]
    calls = []
    control = {}
    trace = tmp_path / "traces"
    monkeypatch.setenv("WEBAGENT_TRACE_DIR", str(trace))
    monkeypatch.setenv("WEBAGENT_CASE_DELAY", "0")
    monkeypatch.setattr(run_eval, "select_cases", lambda *_args: cases)
    monkeypatch.setattr(run_eval, "load_cases", lambda *_args: cases)
    monkeypatch.setattr(run_ablation, "_select_cases", lambda *_args: cases)

    class Controller:
        def __init__(self, config):
            self.config = config
            self.tracer = TraceLogger(config.trace_dir)
            self.request_usage = None

        async def run(self, task, url, task_id):
            arm = "vision" if self.config.vision else self.config.planning_mode
            calls.append(("agent", task_id, arm))
            with collect_llm_usage(self.tracer.run_id, sink=self.tracer.record_request_event) as usage:
                _meter(usage.requests, "agent")
                self.request_usage = summarize_requests(usage.requests.events)
                if (stop := control.get("interrupt_at")) == len(calls):
                    raise LLMProviderStopped("synthetic quota", reason="quota_exhausted")
                output = control.get("output", "record")
                secret = control.get("secret")
                if secret:
                    self.tracer.register_sensitive_value(secret)
                result = dict(task=task, url=url, task_id=task_id, trace_dir=self.tracer.run_dir,
                              last_screenshot=None, success=not control.get("open_failed"),
                              fail_reason="open_failed: simulated" if control.get("open_failed") else None,
                              steps=0, duration_s=1, output=output, llm_usage={})
                report = {**result, "output": None if control.get("omit_output") else output}
                self.tracer.write_report(task, report)
                return result

    async def judge(self, case, result):
        calls.append(("judge", case["id"], result["output"]))
        _meter(current_accumulator().requests, "judge")
        if control.get("judge_stop"):
            raise LLMProviderStopped("synthetic quota", reason="quota_exhausted")
        status = control.get("judge_status", "passed")
        return dict(case_id=case["id"], success=status == "passed", status=status,
                    confidence=1.0, reason=control.get("judge_reason", "synthetic"))

    monkeypatch.setattr(eval_core, "AgentController", Controller)
    monkeypatch.setattr(eval_core.Verifier, "_verify_llm_judge", judge)
    return cases, calls, control, trace


def _cli(monkeypatch, tmp_path, runner, *args, state="state", output=None, experiment="offline"):
    flags = ["--resume-dir", str(tmp_path / state), "--experiment-id", experiment, "--suite", "local"]
    serial = [str(x) for x in (*flags, *args)]
    if output:
        name = "eval-20261223" if runner is run_eval else "ablation-20261223-planning"
        artifact = tmp_path / output / name
        serial += ["--artifact-dir", str(artifact)]
    monkeypatch.setattr(sys, "argv", [runner.__name__, *serial])
    runner.main()
    if output:
        return json.loads((artifact / "results.json").read_text())


@pytest.mark.parametrize("kind,expected", [
    ("planning", ["split", "merged", "merged", "split"]),
    ("vision", ["split", "vision", "vision", "split"]),
])
def test_pair_interrupts_after_first_arm_then_restarts_same_pair(harness, monkeypatch, tmp_path, kind, expected):
    _, calls, _, _ = harness
    options = ["--experiment", kind, "--run-count", 2]
    original_write = resume._write_json

    def interrupted(path, data):
        original_write(path, data)
        keys = data.get("attempts", {})
        if path.name == "state.json" and keys.get("local/0/L02"):
            pair = keys["local/0/L02"][0]["arms"]
            if sum(row["terminal"] is not None for row in pair.values()) == 1:
                monkeypatch.setattr(resume, "_write_json", original_write)
                raise KeyboardInterrupt

    monkeypatch.setattr(resume, "_write_json", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _cli(monkeypatch, tmp_path, run_ablation, *options, "--slice", "0:2", "--window", "one")
    assert [c[2] for c in calls] == expected[:3]
    first = _cli(monkeypatch, tmp_path, run_ablation, *options, "--slice", "1:2", "--window", "two", output="first")
    assert [c[2] for c in calls] == expected[:3] + expected[2:]
    assert first["complete_pairs"] == 2
    assert first["selected_slots"] == first["started_slots"] == 4
    assert first["all_attempt_cost"]["agent"]["attempts"] == 5
    again = _cli(monkeypatch, tmp_path, run_ablation, *options, "--slice", "0:2", "--window", "three", output="again")
    assert len(calls) == 5 and first == again
    last = _cli(monkeypatch, tmp_path, run_ablation, *options, "--window", "three", output="last")
    assert len(calls) == 9 and last["selected_slots"] == 8
    assert [c[2] for c in calls[5:]] == expected[2:] + expected[:2]
    uninterrupted = _cli(monkeypatch, tmp_path, run_ablation, *options, "--window", "one",
                         state="comparison-state", experiment="uninterrupted", output="comparison")
    assert [c[2] for c in calls[9:]] == expected + expected[2:] + expected[:2]
    assert last["groups"] == uninterrupted["groups"]
    assert last["business_pairs"] == uninterrupted["business_pairs"]
    assert uninterrupted["all_attempt_cost"]["agent"]["attempts"] == 8


@pytest.mark.parametrize("mode", ["planning", "vision"])
def test_pair_survives_interrupt_after_both_arm_commits(harness, monkeypatch, tmp_path, mode):
    _, calls, _, _ = harness
    original = resume._write_json

    def after_commit(path, data):
        original(path, data)
        if path.name == "state.json" and data.get("attempts"):
            attempts = data["attempts"].get("local/0/L01", [])
            if attempts and resume._complete(attempts[0], data["manifest"]["arms"]):
                monkeypatch.setattr(resume, "_write_json", original)
                raise KeyboardInterrupt

    monkeypatch.setattr(resume, "_write_json", after_commit)
    flags = ["--experiment", mode, "--slice", "0:1", "--window", "one"]
    with pytest.raises(KeyboardInterrupt):
        _cli(monkeypatch, tmp_path, run_ablation, *flags)
    report = _cli(monkeypatch, tmp_path, run_ablation, *flags, output="done")
    assert len(calls) == report["selected_slots"] == 2
    assert report["complete_pairs"] == 1


@pytest.mark.parametrize("omit,with_secret", [(False, False), (True, False), (False, True)])
def test_judge_recovery_and_private_write_boundary(harness, monkeypatch, tmp_path, omit, with_secret):
    cases, calls, control, _ = harness
    cases[:] = [_case("L01", "llm_judge")]
    sensitive = "unique_browser_type_secret"
    restricted = "unique_restricted_extractor_output"
    why = "unique_judge_reason_private"
    answer = sensitive if with_secret else restricted if omit else "record"
    control.update(judge_stop=True, output=answer, omit_output=omit, secret=sensitive if with_secret else None)
    original_replace = os.replace
    observed = []

    def scan_temporary(source, target):
        if Path(target).name == "state.json":
            observed.append(Path(source).read_bytes())
        original_replace(source, target)

    monkeypatch.setattr(os, "replace", scan_temporary)
    first = _cli(monkeypatch, tmp_path, run_eval, "--window", "one", output="interrupted")
    assert first["stop_reason"] == "quota_exhausted"
    assert first["started_slots"] == 1 and first["selected_slots"] == 0
    control.update(judge_stop=False, judge_reason=why, output="record", omit_output=False, secret=None)
    done = _cli(monkeypatch, tmp_path, run_eval, "--window", "two", output="done")
    again = _cli(monkeypatch, tmp_path, run_eval, "--window", "two", output="again")
    assert done == again
    assert done["selected_slots"] == 1
    agent_attempts = 2 if omit or with_secret else 1
    assert sum(c[0] == "agent" for c in calls) == agent_attempts
    assert sum(c[0] == "judge" for c in calls) == 2
    assert done["all_attempt_cost"]["agent"]["attempts"] == agent_attempts
    assert done["all_attempt_cost"]["judge"]["attempts"] == 2
    assert observed
    for blob in (*observed, (tmp_path / "state/state.json").read_bytes()):
        assert all(raw.encode() not in blob for raw in (sensitive, restricted, why))
    assert all(raw not in json.dumps(done) for raw in (sensitive, restricted, why))


def test_import_idempotent_conflicting_and_concurrent_state(harness, monkeypatch, tmp_path):
    _, calls, _, _ = harness
    _cli(monkeypatch, tmp_path, run_eval, "--window", "one", "--max-units", "1")
    source = tmp_path / "state"
    other = "other"
    options = ["--report-only", "--import-state", source]
    first = _cli(monkeypatch, tmp_path, run_eval, *options, state=other, output="first")
    again = _cli(monkeypatch, tmp_path, run_eval, *options, state=other, output="again")
    assert first == again and len(calls) == first["selected_slots"] == 1
    file = source / "state.json"
    snapshot = json.loads(file.read_text())
    row = snapshot["attempts"]["local/0/L01"][0]["arms"]["default"]["terminal"]
    row["succeeded"] = False
    file.write_text(json.dumps(snapshot))
    saved = (tmp_path / other / "state.json").read_bytes()
    with pytest.raises(SystemExit):
        _cli(monkeypatch, tmp_path, run_eval, *options, state=other)
    assert saved == (tmp_path / other / "state.json").read_bytes()
    with FileLock(tmp_path / other / "writer.lock"):
        with pytest.raises(SystemExit):
            _cli(monkeypatch, tmp_path, run_eval, "--window", "two", state=other)
    assert len(calls) == 1


def test_environment_stop_across_slices_is_sealed(harness, monkeypatch, tmp_path):
    cases, calls, control, _ = harness
    cases.append(_case("L03"))
    cases.append(_case("L04"))
    control["open_failed"] = True
    _cli(monkeypatch, tmp_path, run_eval, "--slice", "0:2", "--window", "one")
    stopped = _cli(monkeypatch, tmp_path, run_eval, "--slice", "2:4", "--window", "two", output="stopped")
    assert stopped["stop_reason"] == "environment_degraded"
    assert stopped["selected_slots"] == len(calls) == 3
    with pytest.raises(SystemExit):
        _cli(monkeypatch, tmp_path, run_eval, "--slice", "2:4", "--window", "three")
    assert len(calls) == 3


def test_pause_and_incompatible_manifest(harness, monkeypatch, tmp_path):
    _, calls, _, _ = harness
    marker = tmp_path / "pause"
    marker.touch()
    paused = _cli(monkeypatch, tmp_path, run_eval, "--pause-file", marker, "--window", "one", output="paused")
    assert paused["stop_reason"] == "paused" and not calls
    with pytest.raises(SystemExit):
        _cli(monkeypatch, tmp_path, run_eval, "--window", "two", "--run-count", "2")
    completed = _cli(monkeypatch, tmp_path, run_eval, "--window", "two", output="done")
    assert completed["selected_slots"] == len(calls) == 2


@pytest.mark.parametrize("phase", ["agent", "judge"])
@pytest.mark.parametrize("after_replace", [False, True])
def test_private_snapshot_when_process_dies_during_replace(
    harness, monkeypatch, tmp_path, phase, after_replace,
):
    cases, calls, control, _ = harness
    cases[:] = [_case("L01", "llm_judge")]
    forbidden = ("unique_type_write", "unique_omitted_answer", "unique_judge_explanation")
    control.update(secret=forbidden[0], output=forbidden[1], omit_output=True, judge_reason=forbidden[2])
    original = os.replace
    scanned = []

    class PowerCut(BaseException):
        pass

    def replace_file(source, target):
        if Path(target).name != "state.json":
            return original(source, target)
        blob = Path(source).read_bytes()
        scanned.append(blob)
        entries = json.loads(blob)["attempts"].get("local/0/L01", [])
        arm = entries[0]["arms"].get("default", {}) if entries else {}
        hit = (arm.get("agent") is not None if phase == "agent" else arm.get("terminal") is not None)
        if not hit:
            return original(source, target)
        if after_replace:
            original(source, target)
        for path in Path(target).parent.glob("*"):
            if path.is_file():
                assert not any(secret.encode() in path.read_bytes() for secret in forbidden)
        monkeypatch.setattr(os, "replace", original)
        raise PowerCut

    monkeypatch.setattr(os, "replace", replace_file)
    with pytest.raises(PowerCut):
        _cli(monkeypatch, tmp_path, run_eval, "--window", "first")
    assert scanned and all(secret.encode() not in blob for secret in forbidden for blob in scanned)
    control.update(secret=None, output="record", omit_output=False)
    merged = _cli(monkeypatch, tmp_path, run_eval, "--window", "second", output="final")
    assert merged["selected_slots"] == 1
    assert sum(c[0] == "agent" for c in calls) == (1 if phase == "judge" and after_replace else 2)
    assert merged["all_attempt_cost"]["agent"]["attempts"] == sum(c[0] == "agent" for c in calls)


@pytest.mark.parametrize("reset_offset,cross_window", [(1.5, False), (0.5, True)])
def test_indeterminate_judge_settles_pair_and_natural_reset(harness, monkeypatch, tmp_path, reset_offset, cross_window):
    cases, calls, control, _ = harness
    cases[1]["verify_mode"] = "llm_judge"
    control["judge_status"] = "unavailable"
    clock = iter(range(1_767_000_000, 1_767_000_200))
    monkeypatch.setattr(resume, "time", type("Clock", (), {"time": staticmethod(lambda: next(clock))}))
    result = _cli(
        monkeypatch, tmp_path, run_ablation, "--experiment", "planning", "--window", "before",
        "--window-reset-at", datetime.fromtimestamp(1_767_000_000 + reset_offset, timezone.utc).isoformat(),
        output="archive",
    )
    assert result["complete_pairs"] == 2 and result["business_pairs"]["determinate"] == 1
    assert result["selected_slots"] == 4 and result["all_attempt_cost"]["judge"]["attempts"] == 2
    assert result["cross_window_pairs"] == 1
    expected = {"before/after_reset", "cross_window" if cross_window else "before"}
    assert set(result["window_cost"]) == expected


def test_normally_failed_judge_is_scored_without_redispatch(harness, monkeypatch, tmp_path):
    cases, calls, control, _ = harness
    cases[:] = [_case("L01", "llm_judge")]
    control["judge_status"] = "failed"
    report = _cli(monkeypatch, tmp_path, run_eval, "--window", "one", output="first")
    row, = report["cases"]
    assert not row["succeeded"] and row["judge_status"] == "failed" and row["score_exclusion"] is None
    assert _cli(monkeypatch, tmp_path, run_eval, "--window", "two", output="second") == report
    assert len(calls) == 2


def test_public_rules_are_applied_across_commands(harness, monkeypatch, tmp_path):
    cases, calls, _, _ = harness
    cases[:] = [{**case, "type": "public", "url": f"https://fixture.example/{case['id']}"} for case in cases]
    visited = []
    sleeps = []

    def robots(url):
        visited.append(url)
        return not url.endswith("L02")

    async def wait(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(run_eval, "_check_robots_txt", robots)
    monkeypatch.setattr(resume.asyncio, "sleep", wait)
    _cli(monkeypatch, tmp_path, run_eval, "--suite", "public", "--slice", "0:1", "--window", "one")
    report = _cli(monkeypatch, tmp_path, run_eval, "--suite", "public", "--slice", "1:2",
                  "--window", "two", output="last")
    assert visited == [case["url"] for case in cases]
    assert len(sleeps) == 1 and 0 < sleeps[0] <= 2
    assert len(calls) == 1 and report["selected_slots"] == 2
    assert report["cases"][1]["evidence_status"] == "not_dispatched"


def test_public_robots_skip_remains_unscored_in_both_arms(harness, monkeypatch, tmp_path):
    cases, calls, _, _ = harness
    cases[:] = [{**cases[0], "type": "public", "url": "https://fixture.example/denied"}]
    monkeypatch.setattr(run_eval, "_check_robots_txt", lambda _url: False)

    async def wait(_seconds):
        return None

    monkeypatch.setattr(resume.asyncio, "sleep", wait)
    first = _cli(monkeypatch, tmp_path, run_ablation, "--suite", "public", "--window", "one", output="first")
    assert not calls and first["started_slots"] == first["complete_pairs"] == first["business_pairs"]["tie"] == 0
    assert first["selected_slots"] == first["not_dispatched_slots"] == 2
    assert all(group["determinate"] == 0 for group in first["groups"].values())
    assert _cli(monkeypatch, tmp_path, run_ablation, "--suite", "public", "--window", "two", output="again") == first


def test_publication_does_not_change_frozen_checkout_provenance(harness, monkeypatch, tmp_path):
    _, calls, _, _ = harness
    monkeypatch.setattr(resume, "_get_git_info", lambda: ("fixed-sha", False))
    first = _cli(monkeypatch, tmp_path, run_eval, "--window", "first", "--max-units", "1", output="first")
    monkeypatch.setattr(resume, "_get_git_info", lambda: ("fixed-sha", True))
    resumed = _cli(monkeypatch, tmp_path, run_eval, "--window", "second", output="resumed")
    assert len(calls) == resumed["selected_slots"] == 2
    assert resumed["manifest"] == first["manifest"] and not first["manifest"]["git_dirty"]
    monkeypatch.setattr(resume, "_get_git_info", lambda: ("different-sha", True))
    with pytest.raises(SystemExit):
        _cli(monkeypatch, tmp_path, run_eval, "--report-only")


def test_chatgpt_profile_is_frozen_without_service_access(harness, monkeypatch, tmp_path):
    _, calls, _, _ = harness
    monkeypatch.setenv("WEBAGENT_LLM_PROVIDER", "chatgpt")
    monkeypatch.setenv("WEBAGENT_CHATGPT_PROFILE", "  profile-alpha  ")
    _cli(monkeypatch, tmp_path, run_eval, "--window", "first", "--max-units", "1")
    recipe = (tmp_path / "state" / "state.json").read_text()
    assert "profile-alpha" not in recipe
    monkeypatch.setenv("WEBAGENT_CHATGPT_PROFILE", "profile-beta")
    with pytest.raises(SystemExit):
        _cli(monkeypatch, tmp_path, run_eval, "--window", "second")
    assert len(calls) == 1
    monkeypatch.setenv("WEBAGENT_CHATGPT_PROFILE", "profile-alpha")
    assert _cli(monkeypatch, tmp_path, run_eval, "--window", "second", output="resumed")["selected_slots"] == 2


def test_stability_uses_scored_rounds_and_reports_incomplete_coverage(harness, monkeypatch, tmp_path):
    cases, _, control, _ = harness
    cases[:] = [_case("L01", "llm_judge"), _case("L02", "llm_judge")]
    flags = ["--run-count", "3", "--window", "one"]
    _cli(monkeypatch, tmp_path, run_eval, *flags, "--slice", "0:3")
    control["judge_status"] = "unavailable"
    _cli(monkeypatch, tmp_path, run_eval, *flags, "--slice", "4:5")
    report = _cli(monkeypatch, tmp_path, run_eval, "--run-count", "3", "--report-only", output="scored")
    group = report["groups"]["local/default"]
    assert group["stable_sample_cases"] == group["stable_pass_count"] == 2
    assert group["complete_case_count"] == 1 and group["incomplete_case_ids"] == ["L02"]


def test_report_includes_usage_from_interrupted_judge_dispatches(harness, monkeypatch, tmp_path):
    cases, calls, _, _ = harness
    cases[:] = [_case("L01", "llm_judge")]

    async def judge_interrupted(self, case, result):
        calls.append(("judge", case["id"], result["output"]))
        _meter(current_accumulator().requests, "judge")
        raise KeyboardInterrupt

    monkeypatch.setattr(eval_core.Verifier, "_verify_llm_judge", judge_interrupted)
    for window in ("first", "second"):
        with pytest.raises(KeyboardInterrupt):
            _cli(monkeypatch, tmp_path, run_eval, "--window", window)
    report = _cli(monkeypatch, tmp_path, run_eval, "--report-only", output="open")
    record, = report["attempts"]
    assert [c[0] for c in calls] == ["agent", "judge", "judge"]
    assert [d["usage"]["judge_request_usage"]["attempts"] for d in record["dispatches"]] == [1, 1]
    for dispatch in record["dispatches"]:
        assert report["window_cost"][dispatch["window"]]["judge"]["attempts"] == 1


def test_resumed_ablation_logs_arm_failures(harness, monkeypatch, tmp_path, caplog):
    _, _, control, _ = harness
    control["open_failed"] = True
    _cli(monkeypatch, tmp_path, run_ablation, "--experiment", "planning", "--window", "one", "--max-units", "1")
    for label in ("split", "merged"):
        assert f"[{label}] case L01 失败原因: open_failed:" in caplog.text


def test_report_only_rejects_missing_state(harness, monkeypatch, tmp_path):
    with pytest.raises(SystemExit):
        _cli(monkeypatch, tmp_path, run_eval, "--report-only", state="absent", output="unexpected")
    assert not (tmp_path / "absent").exists() and not (tmp_path / "unexpected").exists()


def test_resumed_judge_logs_keep_status_without_unknown_sensitive_echo(harness, monkeypatch, tmp_path, caplog):
    cases, calls, control, _ = harness
    cases[:] = [_case("L01", "llm_judge")]
    secret = "original_browser_type_value"
    control.update(secret=secret, judge_stop=True)
    _cli(monkeypatch, tmp_path, run_eval, "--window", "first")
    control.update(judge_stop=False, judge_status="failed", judge_reason=secret)
    _cli(monkeypatch, tmp_path, run_eval, "--window", "second")
    assert [c[0] for c in calls] == ["agent", "judge", "judge"]
    assert "verify_failed: failed" in caplog.text
    assert secret not in caplog.text


class SimulatedProcessLoss(BaseException):
    """Exit without the handled-interruption checkpoint."""


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, asyncio.CancelledError, SimulatedProcessLoss])
def test_interrupted_judge_retains_usage_after_journal_write_failure(harness, monkeypatch, tmp_path, interruption):
    cases, _, _, _ = harness
    cases[:] = [_case("L05", "llm_judge")]
    original_sink = TraceLogger.record_request_event
    first_judge_saved = False

    def sink(tracer, event):
        nonlocal first_judge_saved
        if event["phase"] == "judge":
            if first_judge_saved:
                raise OSError("offline journal write failure")
            first_judge_saved = event["event"] == "finish"
        original_sink(tracer, event)

    async def interrupt_judge(*_args):
        for _ in range(2):
            _meter(current_accumulator().requests, "judge")
        raise interruption

    monkeypatch.setattr(TraceLogger, "record_request_event", sink)
    monkeypatch.setattr(eval_core.Verifier, "_verify_llm_judge", interrupt_judge)
    with pytest.raises(interruption):
        _cli(monkeypatch, tmp_path, run_eval, "--window", "one")
    report = _cli(monkeypatch, tmp_path, run_eval, "--report-only", output="partial")
    dispatch, = report["attempts"][0]["dispatches"]
    abrupt = interruption is SimulatedProcessLoss
    measured = 1 if abrupt else 2
    assert report["selected_slots"] == 0
    assert dispatch["usage"]["judge_request_usage"]["attempts"] == measured
    assert report["all_attempt_cost"]["judge"]["attempts"] == measured
    assert report["all_attempt_cost"]["judge"]["unknown_runs"] == int(abrupt)
    assert report["window_cost"]["one"]["judge"] == report["all_attempt_cost"]["judge"]


@pytest.mark.parametrize(("mode", "expected", "answer"), [
    ("exact", "unique-fixture-answer", "unique-fixture-answer"),
    ("contains", "needle", "evidence contains the needle"),
    ("json_schema", {"record": 1}, {"record": 1}),
])
def test_resume_only_deterministic_verification(harness, monkeypatch, tmp_path, mode, expected, answer):
    cases, calls, control, _ = harness
    cases[:] = [_case("L06", mode, expected)]
    control["output"] = answer
    original_write = resume._write_json

    def after_agent(path, value):
        original_write(path, value)
        if path.name == "state.json":
            attempts = value["attempts"].get("local/0/L06", [])
            if attempts and attempts[0]["arms"].get("default", {}).get("agent"):
                monkeypatch.setattr(resume, "_write_json", original_write)
                raise KeyboardInterrupt

    monkeypatch.setattr(resume, "_write_json", after_agent)
    with pytest.raises(KeyboardInterrupt):
        _cli(monkeypatch, tmp_path, run_eval, "--window", "first")
    report = _cli(monkeypatch, tmp_path, run_eval, "--window", "second", output="resumed")
    assert [call[0] for call in calls] == ["agent"]
    row, = report["cases"]
    assert row["succeeded"] and row["judge_status"] == "not_run"
    assert report["all_attempt_cost"]["agent"]["attempts"] == 1
    assert report["all_attempt_cost"]["judge"]["attempts"] == 0


@pytest.mark.parametrize("reset_during", ["domain_wait", "robots"])
def test_public_window_starts_after_preflight(harness, monkeypatch, tmp_path, reset_during):
    cases, calls, _, _ = harness
    cases[:] = [{**case, "type": "public", "url": f"https://fixture.example/{case['id']}"} for case in cases]
    clock = {"now": 100.0}
    monkeypatch.setattr(resume, "time", type("Clock", (), {"time": staticmethod(lambda: clock["now"])}))

    async def wait(seconds):
        clock["now"] += seconds

    def robots(url):
        if url.endswith("L02") and reset_during == "robots":
            clock["now"] += 2
        return True

    monkeypatch.setattr(resume.asyncio, "sleep", wait)
    monkeypatch.setattr(run_eval, "_check_robots_txt", robots)
    _cli(monkeypatch, tmp_path, run_eval, "--suite", "public", "--window", "first", "--slice", "0:1")
    cutoff = 101 if reset_during == "domain_wait" else 103
    report = _cli(
        monkeypatch, tmp_path, run_eval, "--suite", "public", "--window", "second", "--slice", "1:2",
        "--window-reset-at", datetime.fromtimestamp(cutoff, timezone.utc).isoformat(), output="resumed",
    )
    assert len(calls) == report["started_slots"] == 2
    assert set(report["window_cost"]) == {"first", "second/after_reset"}
    assert report["window_cost"]["second/after_reset"]["agent"]["attempts"] == 1
