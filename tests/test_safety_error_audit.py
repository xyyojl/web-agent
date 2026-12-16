"""SafetyError 审计清单与 AST 扫描结果保持同步。"""

import ast
import hashlib
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1]
_AUDIT = _ROOT / "docs" / "review" / "safetyerror-path-audit.md"
_SOURCE_ROOTS = (_ROOT / "agent", _ROOT / "eval")
_REQUIRED_MARKERS = {
    "source", "branch", "condition", "handler", "report", "trace", "redaction", "status",
}


@dataclass(frozen=True)
class _RaiseSite:
    path: str
    function: str
    branch: str
    condition: str

    @property
    def source(self) -> str:
        return f"{self.path}::{self.function}"


def _condition_hash(condition: ast.expr | None) -> str:
    """Stable key for the innermost guarding condition of one raise site."""
    # ast.dump's defaults for empty fields differ between Python versions.
    condition_key = ast.unparse(condition) if condition is not None else "<unconditional>"
    return hashlib.sha256(condition_key.encode("utf-8")).hexdigest()


def _condition(expression: str) -> str:
    return _condition_hash(ast.parse(expression, mode="eval").body)


_EXPECTED_SITES = [
    _RaiseSite("agent/browser_tools.py", "_check_sensitive", "selector_pattern", _condition("selector and _SENSITIVE_RE.search(selector)")),
    _RaiseSite("agent/browser_tools.py", "browser_open", "login_abort", _condition('choice != "continue"')),
    _RaiseSite("agent/browser_tools.py", "browser_type", "attribute_check", _condition("evidence")),
    _RaiseSite("agent/browser_tools.py", "browser_extract", "extractor_link_content_safety", _condition('extractor_content_safety["status"] == "blocked"')),
    _RaiseSite("agent/agent_controller.py", "_run_step", "observation_content_safety", _condition('content_safety["status"] == "blocked"')),
    _RaiseSite("agent/agent_controller.py", "_run_step", "extract_content_safety", _condition('extract_safety["status"] == "blocked"')),
]
_EXPECTED_IDS_BY_SITE = {
    _EXPECTED_SITES[0]: "TYPE-SELECTOR",
    _EXPECTED_SITES[1]: "OPEN",
    _EXPECTED_SITES[2]: "TYPE-ATTR",
    _EXPECTED_SITES[3]: "EXTRACT-LINK-INJECTION",
    _EXPECTED_SITES[4]: "OBSERVE-INJECTION",
    _EXPECTED_SITES[5]: "EXTRACT-INJECTION",
}
_EXPECTED_DELIVERY_SEMANTICS = {
    "OPEN": {
        "handler": "run_open",
        "report": "safety_violation",
        "trace": "none",
        "redaction": "not_applicable",
    },
    "TYPE-SELECTOR": {
        "handler": "run_step",
        "report": "safety_violation",
        "trace": "step_recorded",
        "redaction": "typed_input",
    },
    "TYPE-ATTR": {
        "handler": "run_step",
        "report": "safety_violation",
        "trace": "step_recorded",
        "redaction": "typed_input",
    },
    "EXTRACT-LINK-INJECTION": {
        "handler": "run_step",
        "report": "safety_violation",
        "trace": "safety_event",
        "redaction": "payload_and_screenshot_omitted",
    },
    "OBSERVE-INJECTION": {
        "handler": "run_step",
        "report": "safety_violation",
        "trace": "safety_event",
        "redaction": "payload_omitted",
    },
    "EXTRACT-INJECTION": {
        "handler": "run_step",
        "report": "safety_violation",
        "trace": "step_recorded",
        "redaction": "extract_output_omitted",
    },
}


def _python_files() -> list[Path]:
    return sorted(path for root in _SOURCE_ROOTS for path in root.rglob("*.py"))


def _name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _safety_constructor_names(trees: dict[Path, ast.Module]) -> set[str]:
    """Collect SafetyError and all project-local subclasses before inspecting raises."""
    names = {"SafetyError"}
    changed = True
    while changed:
        changed = False
        for tree in trees.values():
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                if any(_name(base) in names for base in node.bases) and node.name not in names:
                    names.add(node.name)
                    changed = True
    return names


def _imported_safety_names(tree: ast.Module, safety_names: set[str]) -> set[str]:
    names = set(safety_names)
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        for imported in node.names:
            if imported.name in safety_names:
                names.add(imported.asname or imported.name)
    return names


def _branch_anchor(condition: ast.expr | None) -> str:
    """Return the source-level branch key, independent of physical line numbers."""
    if condition is None:
        return "unconditional"
    condition_names = {
        node.id for node in ast.walk(condition) if isinstance(node, ast.Name)
    }
    if "_SENSITIVE_RE" in condition_names and "selector" in condition_names:
        return "selector_pattern"
    if "choice" in condition_names:
        return "login_abort"
    if condition_names == {"evidence"}:
        return "attribute_check"
    if "content_safety" in condition_names:
        return "observation_content_safety"
    if "extract_safety" in condition_names:
        return "extract_content_safety"
    if "extractor_content_safety" in condition_names:
        return "extractor_link_content_safety"
    return "unclassified"


class _SafetyRaiseVisitor(ast.NodeVisitor):
    def __init__(self, path: str, safety_names: set[str]) -> None:
        self.path = path
        self.safety_names = safety_names
        self.sites: list[_RaiseSite] = []
        self._functions: list[str] = []
        self._conditions: list[ast.expr] = []

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._functions.append(node.name)
        self.generic_visit(node)
        self._functions.pop()

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    def visit_If(self, node: ast.If) -> None:
        self._conditions.append(node.test)
        self.generic_visit(node)
        self._conditions.pop()

    def visit_Raise(self, node: ast.Raise) -> None:
        exception = node.exc
        if isinstance(exception, ast.Call) and _name(exception.func) in self.safety_names:
            function = self._functions[-1] if self._functions else "<module>"
            condition = self._conditions[-1] if self._conditions else None
            self.sites.append(_RaiseSite(
                path=self.path,
                function=function,
                branch=_branch_anchor(condition),
                condition=_condition_hash(condition),
            ))
        self.generic_visit(node)


def _scan_tree(path: str, tree: ast.Module, safety_names: set[str]) -> list[_RaiseSite]:
    visitor = _SafetyRaiseVisitor(path, safety_names)
    visitor.visit(tree)
    return visitor.sites


def _find_safety_raise_sites() -> list[_RaiseSite]:
    files = _python_files()
    trees = {path: ast.parse(path.read_text(encoding="utf-8"), filename=str(path)) for path in files}
    safety_names = _safety_constructor_names(trees)
    sites: list[_RaiseSite] = []
    for path, tree in trees.items():
        sites.extend(_scan_tree(
            path.relative_to(_ROOT).as_posix(),
            tree,
            _imported_safety_names(tree, safety_names),
        ))
    return sites


def _audit_markers() -> dict[str, dict[str, str]]:
    markers: dict[str, dict[str, str]] = {}
    for payload in re.findall(r"<!-- safetyerror-audit: (.*?) -->", _AUDIT.read_text(encoding="utf-8")):
        fields = dict(item.split("=", 1) for item in payload.split() if "=" in item)
        if "id" in fields:
            markers[fields["id"]] = fields
    return markers


def test_safety_error_audit_ast_sites_map_one_to_one_to_ids():
    """每个直接 SafetyError 构造点必须有一个文件、函数、分支对应的清单 ID。"""
    sites = _find_safety_raise_sites()
    markers = _audit_markers()

    assert Counter(sites) == Counter(_EXPECTED_SITES)
    assert set(markers) == set(_EXPECTED_IDS_BY_SITE.values())
    for site, audit_id in _EXPECTED_IDS_BY_SITE.items():
        marker = markers[audit_id]
        assert marker["source"] == site.source
        assert marker["branch"] == site.branch
        assert marker["condition"] == site.condition


def test_ast_scanner_preserves_duplicate_raise_sites_in_one_function():
    """回归：同一函数的第二个抛出点不能因相同 source/branch 而被去重。"""
    tree = ast.parse('''
from agent.exceptions import SafetyError

async def browser_type():
    if evidence:
        raise SafetyError("first")
    if evidence:
        raise SafetyError("second")
''')

    sites = _scan_tree("agent/browser_tools.py", tree, {"SafetyError"})

    assert len(sites) == 2
    assert Counter(sites) == Counter([
        _RaiseSite(
            "agent/browser_tools.py",
            "browser_type",
            "attribute_check",
            _condition("evidence"),
        ),
        _RaiseSite(
            "agent/browser_tools.py",
            "browser_type",
            "attribute_check",
            _condition("evidence"),
        ),
    ])


def test_safety_audit_marker_semantics():
    """Contract：每个来源都必须登记收口、report、trace 与脱敏语义。"""
    audit = _AUDIT.read_text(encoding="utf-8")
    markers = _audit_markers()

    for audit_id, marker in markers.items():
        assert _REQUIRED_MARKERS <= marker.keys(), audit_id
        assert marker["status"] == "covered", audit_id
        assert {
            key: marker[key]
            for key in _EXPECTED_DELIVERY_SEMANTICS[audit_id]
        } == _EXPECTED_DELIVERY_SEMANTICS[audit_id]
