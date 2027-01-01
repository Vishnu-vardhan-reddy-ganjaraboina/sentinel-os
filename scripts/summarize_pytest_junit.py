"""Write concise pytest JUnit results to the GitHub Actions job summary."""

from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def main() -> int:
    report = Path("pytest-results.xml")
    if not report.is_file():
        print("Pytest JUnit report was not produced.")
        return 0

    root = ET.parse(report).getroot()
    cases = root.findall(".//testcase")
    failures: list[tuple[str, str, str]] = []
    for case in cases:
        issue = next(
            (child for child in case if child.tag in {"failure", "error"}),
            None,
        )
        if issue is not None:
            name = ".".join(
                part
                for part in (case.get("classname", ""), case.get("name", ""))
                if part
            )
            detail = issue.get("message", "").strip()
            body = (issue.text or "").strip()
            failures.append((name, detail, body))

    skipped = sum(
        1 for case in cases if any(child.tag == "skipped" for child in case)
    )
    lines = [
        "## Pytest results",
        "",
        f"- Tests reported: {len(cases)}",
        f"- Failures/errors: {len(failures)}",
        f"- Skipped: {skipped}",
    ]
    if failures:
        lines.extend(["", "### Failing tests"])
        for name, message, body in failures:
            lines.extend(["", f"**{name}**", ""])
            if message:
                lines.append(message)
            if body:
                lines.extend(["", "~~~text", body[-12000:], "~~~"])

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as stream:
            stream.write("\\n".join(lines) + "\\n")
    else:
        print("\\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
