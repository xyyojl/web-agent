"""Agent 文本写入路径审计 Contract。"""

import ast
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1]
_AUDIT = _ROOT / "docs" / "review" / "write-path-audit.md"
_SOURCE_ROOTS = (_ROOT / "agent", _ROOT / "eval")
_GREP_PATTERN = re.compile(r"fill\(|press_sequentially\(|\.type\(|evaluate\(")


@dataclass(frozen=True)
class _Operation:
    path: str
    function: str
    operation: str

    @property
    def source(self) -> str:
        return f"{self.path}::{self.function}"


_EXPECTED_OPERATIONS = [
    _Operation("agent/config.py", "from_env", "type"),
    _Operation("agent/browser_tools.py", "_compute_fingerprint", "evaluate"),
    _Operation("agent/browser_tools.py", "browser_type", "fill"),
    _Operation("agent/browser_tools.py", "_format_links_info", "evaluate"),
    _Operation("agent/browser_tools.py", "browser_scroll", "evaluate"),
    _Operation("agent/browser_tools.py", "browser_scroll", "evaluate"),
    _Operation("agent/observer.py", "observe", "evaluate"),
    _Operation("agent/observer.py", "observe", "evaluate"),
]


class _OperationVisitor(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.operations: list[_Operation] = []
        self._functions: list[str] = []

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._functions.append(node.name)
        self.generic_visit(node)
        self._functions.pop()

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr in {
            "fill", "press_sequentially", "type", "evaluate",
        }:
            self.operations.append(_Operation(
                self.path,
                self._functions[-1] if self._functions else "<module>",
                node.func.attr,
            ))
        self.generic_visit(node)


def _operations() -> list[_Operation]:
    operations: list[_Operation] = []
    for root in _SOURCE_ROOTS:
        for path in sorted(root.rglob("*.py")):
            visitor = _OperationVisitor(path.relative_to(_ROOT).as_posix())
            visitor.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
            operations.extend(visitor.operations)
    return operations


def _markers() -> list[dict[str, str]]:
    audit = _AUDIT.read_text(encoding="utf-8")
    return [
        dict(item.split("=", 1) for item in payload.split() if "=" in item)
        for payload in re.findall(r"<!-- write-path-audit: (.*?) -->", audit)
    ]


def _grep_hits() -> list[str]:
    return [
        match.group(0)
        for root in _SOURCE_ROOTS
        for path in sorted(root.rglob("*.py"))
        for line in path.read_text(encoding="utf-8").splitlines()
        for match in _GREP_PATTERN.finditer(line)
    ]


def test_write_operation_audit_enumerates_all_actual_operation_calls():
    """正向 Contract：所有写入类 AST 调用必须与审计记录同步。"""
    assert Counter(_operations()) == Counter(_EXPECTED_OPERATIONS)


def test_write_path_audit_lists_every_current_grep_hit():
    """审计范围 Contract：指定 grep 的所有命中都要有对应的审计行。"""
    audit = _AUDIT.read_text(encoding="utf-8")

    assert Counter(_grep_hits()) == Counter({
        "fill(": 4,
        "evaluate(": 7,
        ".type(": 2,
    })
    for item in range(1, 14):
        assert f"| M{item:02d} |" in audit


def test_browser_type_is_the_only_agent_text_write_entrypoint():
    """负向 Contract：evaluate、配置 type 与后续新增调用不得被当作文本写入。"""
    text_writes = [operation for operation in _operations() if operation.operation in {
        "fill", "press_sequentially",
    }]
    assert text_writes == [
        _Operation("agent/browser_tools.py", "browser_type", "fill"),
    ]
    assert not [operation for operation in _operations() if operation.operation == "press_sequentially"]

    browser_tools = (_ROOT / "agent" / "browser_tools.py").read_text(encoding="utf-8")
    controller = (_ROOT / "agent" / "agent_controller.py").read_text(encoding="utf-8")
    assert browser_tools.index("_check_sensitive(selector)") < browser_tools.index(
        "page.locator(selector).fill(text)"
    )
    assert controller.index("register_sensitive_value(action.get(\"text\"))") < controller.index(
        "await self.executor.execute(action, obs=obs)"
    )


def test_write_path_audit_marks_the_unique_entrypoint_and_nontext_equivalents():
    """等价反例：非文本 evaluate 与 config type 必须显式标注为非文本写入。"""
    markers = _markers()
    unique_entry = next(marker for marker in markers if marker["text_write"] == "yes")
    assert unique_entry == {
        "source": "agent/browser_tools.py::browser_type",
        "operation": "fill",
        "page_write": "yes",
        "text_write": "yes",
        "safeguards": "sensitive_check,sensitive_registration",
    }
    assert all(
        marker["text_write"] == "no"
        for marker in markers
        if marker["source"] != "agent/browser_tools.py::browser_type"
    )
