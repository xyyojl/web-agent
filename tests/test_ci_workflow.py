"""Tests workflow 的触发范围契约。"""

from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOW = _ROOT / ".github" / "workflows" / "test.yml"


def _event_block(workflow: str, event: str) -> str:
    lines = workflow.splitlines()
    start = lines.index(f"  {event}:")
    block = []
    for line in lines[start + 1:]:
        if line and not line.startswith("    "):
            break
        block.append(line)
    return "\n".join(block)


def test_tests_workflow_runs_for_every_push_and_pull_request():
    """push 与 pull request 都不得限定为 main 分支。"""
    workflow = _WORKFLOW.read_text(encoding="utf-8")

    for event in ("push", "pull_request"):
        event_block = _event_block(workflow, event)
        assert "branches:" not in event_block
        assert "branches-ignore:" not in event_block
