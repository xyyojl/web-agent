"""ce1dafa 的行为快照。固定输入供后续修复前后重放。"""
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
    return controller, requested, extractor


def trace(controller):
    return [json.loads(line) for line in Path(controller.tracer.trace_path).read_text().splitlines()]


@pytest.mark.parametrize("page,sequence,expected_fields", [
    ("shipment", "different", ("批次", "货位")),
    ("shipment", "repeat", ("批次", "批次")),
    ("sample", "different", ("样本", "色标")),
])
async def test_premature_done(tmp_path, monkeypatch, page, sequence, expected_fields):
    fields = REPLAY["pages"][page]
    first, second = fields
    targets = {"A": ("extract", first), "B": ("extract", second), "done": ("done", None)}
    actions = [targets[item] for item in REPLAY["scripts"][sequence]]
    controller, requested, extractor = replay(tmp_path, monkeypatch, fields, actions)
    result = await controller.run(f"分别读取{first}和{second}并返回两个字段。", REPLAY["url"])

    assert requested == [("extract", field) for field in expected_fields]
    rows = trace(controller)
    assert [row["action"] for row in rows] == ["extract", "done"]
    cached = {first: fields[first]}
    assert json.loads(rows[0]["tool_output"]) == {"url": REPLAY["url"], "data": cached}
    assert result["success"] is True
    assert result["steps"] == 2
    assert result["output"] == rows[1]["tool_output"] == json.dumps(cached, ensure_ascii=False)
    extractor.assert_awaited_once()


async def test_legacy_help_cli(tmp_path, monkeypatch, capsys):
    help_text = REPLAY["help"]
    controller, requested, extractor = replay(tmp_path, monkeypatch, {}, [("done", help_text)])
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
