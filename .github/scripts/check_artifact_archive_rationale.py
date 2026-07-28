"""Validate the PR rationale required when archived trace files change."""

import argparse
import re
import subprocess
import sys
from pathlib import Path
from typing import Iterable


_TRACE_ARCHIVE = re.compile(r"^eval/artifacts/[^/]+/traces/([^/]+)/")
_HEADING = "## Artifact archive rationale"
_CASE_ID = re.compile(r"[A-Za-z]\d+")


def changed_case_ids(changed_files: Iterable[str]) -> set[str]:
    """Extract the exact case IDs represented by changed trace archive paths."""
    return {
        match.group(1)
        for path in changed_files
        if (match := _TRACE_ARCHIVE.match(path)) is not None
    }


def _field_value(pr_body: str, field: str) -> str:
    match = re.search(rf"(?m)^\s*-\s*{re.escape(field)}\s*:\s*(.*)$", pr_body)
    if match is None:
        return ""
    return re.sub(r"<!--.*?-->", "", match.group(1)).strip()


def _case_ids(value: str) -> set[str] | None:
    case_ids = [case_id.strip() for case_id in value.split(",")]
    if not case_ids or any(not _CASE_ID.fullmatch(case_id) for case_id in case_ids):
        return None
    if len(case_ids) != len(set(case_ids)):
        return None
    return set(case_ids)


def _decision_has_explanation(value: str) -> bool:
    return bool(re.fullmatch(r"(?:Yes|No)\s*[-—;:]\s+.+", value, re.IGNORECASE))


def rationale_errors(changed_files: Iterable[str], pr_body: str) -> list[str]:
    """Return PR rationale violations only when a trace archive changed."""
    actual_case_ids = changed_case_ids(changed_files)
    if not actual_case_ids:
        return []
    if _HEADING not in pr_body:
        return [f"missing required PR section: {_HEADING}"]

    errors = []
    archived_case_ids = _case_ids(_field_value(pr_body, "Archived case IDs"))
    if archived_case_ids is None:
        errors.append("Archived case IDs must be a unique comma-separated case ID list")
    elif archived_case_ids != actual_case_ids:
        errors.append(
            "Archived case IDs must exactly match changed trace cases: "
            f"{', '.join(sorted(actual_case_ids))}"
        )

    if not _field_value(pr_body, "Archive necessity"):
        errors.append("missing rationale value: Archive necessity")

    for field in (
        "Includes screenshots",
        "Robots/ToS and third-party data risk checked",
    ):
        if not _decision_has_explanation(_field_value(pr_body, field)):
            errors.append(f"{field} must be Yes/No followed by an explanation")
    return errors


def _changed_files(base_sha: str, head_sha: str) -> list[str]:
    result = subprocess.run(
        ["git", "diff", "--name-only", base_sha, head_sha],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.splitlines()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-sha", required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--pr-body-file", type=Path, required=True)
    args = parser.parse_args()

    errors = rationale_errors(
        _changed_files(args.base_sha, args.head_sha),
        args.pr_body_file.read_text(encoding="utf-8"),
    )
    if errors:
        print("Artifact trace archive rationale validation failed:", file=sys.stderr)
        print("\n".join(f"- {error}" for error in errors), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
