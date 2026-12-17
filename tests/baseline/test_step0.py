"""复用 ce1dafa 的固定输入，验证抽取修复和现有 CLI 行为。"""
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import main as cli
from agent import AgentConfig, AgentController
from agent.llm_client import LLMClient

REPLAY = json.loads(Path(__file__).with_name("replay.json").read_text(encoding="utf-8"))


def replay(tmp_path, monkeypatch, fields, actions):
    config = AgentConfig(trace_dir=str(tmp_path), step_delay=0, vision=False)
    controller = AgentController(config)
    text = "\n".join(f"{key} = {value}" for key, value in fields.items())
    controller.executor.open = AsyncMock(return_value={"success": True})
    controller.executor.page = AsyncMock()
    controller.executor.page.evaluate.return_value = []
    controller.observer.observe = AsyncMock(return_value={
        "url": REPLAY["url"], "title": REPLAY["title"], "visible_text_summary": text,
        "text_hash": hashlib.sha256(text.encode()).hexdigest(), "screenshot_path": "",
        "interactive_elements": [], "content_safety": {"status": "clean", "signals": []},
    })
    requested = []
    replies = {}
    script = iter(actions)

    async def decide(task, obs, history):
        kind, field = next(script)
        if requested and requested[-1][0] == "extract":
            previous_field = requested[-1][1]
            assert fields[previous_field] in history[-1]["content"]
        value = field if field is not None else json.dumps(replies, ensure_ascii=False)
        requested.append((kind, value))
        return kind, {"action": kind, "value": value, "selector": None, "text": None, "reason": kind}

    async def extract(*, caller_name, messages, **kwargs):
        assert caller_name == "browser_extract"
        kind, field = requested[-1]
        assert kind == "extract"
        assert f"<trusted_extraction_instruction>{field}</trusted_extraction_instruction>" in messages[0]["content"]
        replies[field] = fields[field]
        return {field: fields[field]}

    controller.decider.decide = decide
    extractor = AsyncMock(side_effect=extract)
    monkeypatch.setattr(LLMClient, "call_with_retry", extractor)
    return controller, requested, extractor, controller.executor.page.evaluate


def trace(controller):
    return [json.loads(line) for line in Path(controller.tracer.trace_path).read_text().splitlines()]


@pytest.mark.parametrize("page,sequence,expected_fields", [
    ("shipment", "different", ("批次", "货位")),
    ("shipment", "repeat", ("批次", "批次", "货位")),
    ("sample", "different", ("样本", "色标")),
])
async def test_extract_continues_until_explicit_done(tmp_path, monkeypatch, page, sequence, expected_fields):
    fields = REPLAY["pages"][page]
    first, second = fields
    targets = {"A": ("extract", first), "B": ("extract", second), "done": ("done", None)}
    actions = [targets[item] for item in REPLAY["scripts"][sequence]]
    controller, requested, extractor, scan_links = replay(tmp_path, monkeypatch, fields, actions)
    result = await controller.run(f"分别读取{first}和{second}并返回两个字段。", REPLAY["url"])

    assert requested == [("extract", field) for field in expected_fields] + [("done", json.dumps(fields, ensure_ascii=False))]
    rows = trace(controller)
    assert [row["action"] for row in rows] == ["extract"] * len(expected_fields) + ["done"]
    for row, field in zip(rows, expected_fields):
        assert json.loads(row["tool_output"]) == {"url": REPLAY["url"], "data": {field: fields[field]}}
    assert result["success"] is True
    assert result["steps"] == len(actions)
    assert result["output"] == rows[-1]["tool_output"] == json.dumps(fields, ensure_ascii=False)
    assert extractor.await_count == 2
    assert scan_links.await_count == len(expected_fields)


async def test_repeated_extract_still_hits_stagnation_limit(tmp_path, monkeypatch):
    fields = REPLAY["pages"]["shipment"]
    field = next(iter(fields))
    controller, requested, extractor, scan_links = replay(tmp_path, monkeypatch, fields, [("extract", field)] * 6)

    result = await controller.run("读取批次", REPLAY["url"])

    assert result["fail_reason"] == "stuck_loop"
    assert result["steps"] == len(requested) == 6
    extractor.assert_awaited_once()
    assert scan_links.await_count == 6


@pytest.mark.parametrize("wrap_answer", [False, True])
async def test_cached_extract_preserves_explicit_scalar_answer(tmp_path, monkeypatch, wrap_answer):
    fields = REPLAY["pages"]["shipment"]
    field = next(iter(fields))
    done_value = json.dumps({field: fields[field]}, ensure_ascii=False) if wrap_answer else fields[field]
    actions = [("extract", field), ("extract", field), ("done", done_value)]
    controller, _, extractor, scan_links = replay(tmp_path, monkeypatch, fields, actions)

    result = await controller.run("逐字返回批次，只输出批次本身", REPLAY["url"])

    assert result["success"] and result["output"] == fields[field]
    assert [row["action"] for row in trace(controller)] == ["extract", "extract", "done"]
    extractor.assert_awaited_once()
    assert scan_links.await_count == 2


async def test_legacy_help_cli(tmp_path, monkeypatch, capsys):
    help_text = REPLAY["help"]
    controller, requested, extractor, _ = replay(tmp_path, monkeypatch, {}, [("done", help_text)])
    monkeypatch.setattr(cli, "AgentController", lambda config: controller)
    monkeypatch.setattr(cli, "_console", None)
    code = await cli.run_task("查询申请进度", REPLAY["url"], controller.config)
    stdout = capsys.readouterr().out
    assert requested == [("done", help_text)]
    assert [row["action"] for row in trace(controller)] == ["done"]
    assert code == 0
    assert "状态: ✅ 成功" in stdout
    assert f"输出: {help_text}" in stdout
    extractor.assert_not_awaited()
