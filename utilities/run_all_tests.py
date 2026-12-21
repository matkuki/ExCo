"""
Run the documented Ex.Co. test suites.

Parses the ``testing/`` block from AGENTS.md so the documented inventory is the
single source of truth, then runs each suite with the offscreen/headless
environment expected by the GUI tests.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def parse_documented_suites(root: Path) -> list[Path]:
    text = (root / "AGENTS.md").read_text(encoding="utf-8")
    marker = "  ```\n  testing/\n"
    if marker not in text:
        raise RuntimeError("Could not find testing inventory block in AGENTS.md")
    block = text.split(marker, 1)[1].split("\n  ```", 1)[0]
    tests: list[Path] = []
    seen: set[Path] = set()
    for line in block.splitlines():
        directory_match = re.match(r"\s*([A-Za-z0-9_]+)/", line)
        if directory_match is None:
            continue
        for match in re.finditer(r"([A-Za-z0-9_]+\.py)", line):
            test = Path("testing") / directory_match.group(1) / match.group(1)
            if test not in seen:
                seen.add(test)
                tests.append(test)
    return tests


# A check-level failure line as the suites print it, e.g. "FAIL | name",
# "  FAIL  name" or "[terminal_find_test] FAIL  3/35 checks". An optional
# "[suite]" prefix may come first; "FAIL" has to be a whole word, so text such
# as "FAILED" or "FAILURES" does not count.
_FAIL_LINE = re.compile(r"^\s*(?:\[[^\]\n]*\]\s*)?FAIL\b", re.MULTILINE)


def _reported_failure(output: str) -> str | None:
    """
    Return the first check-level FAIL line in a suite's output, or None.

    This is a safety net under the exit-code test in 'main'. A suite whose
    '__main__' block forgets to turn failed checks into a non-zero exit
    status would otherwise be reported as passing. That actually happened:
    16 suites exited 0 after printing FAIL lines, so "N/N suites passed"
    could hide real failures.
    """
    match = _FAIL_LINE.search(output)
    return match.group(0).strip() if match else None


def main() -> int:
    # Every run gets a throwaway settings directory (see 'data.py',
    # EXCO_SETTINGS_DIRECTORY). Importing 'settings' reads and can rewrite
    # 'exco.mk3.ini', so without this the suites touched the user's real
    # '~/.exco', against the rule that tests never write it. The suites
    # share the directory within one run, and it is deleted afterwards.
    with tempfile.TemporaryDirectory(
        prefix="exco-tests-settings-", ignore_cleanup_errors=True
    ) as settings_directory:
        return _run_suites(settings_directory)


def _run_suites(settings_directory: str) -> int:
    """Run every documented suite; return the process exit status."""
    root = Path(__file__).resolve().parent.parent
    tests = parse_documented_suites(root)
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONIOENCODING"] = "utf-8"
    env["EXCO_SETTINGS_DIRECTORY"] = settings_directory

    failures: list[tuple[Path, int, str]] = []
    for test in tests:
        try:
            result = subprocess.run(
                [sys.executable, "-X", "utf8", str(test)],
                cwd=root,
                env=env,
                capture_output=True,
                # The children write UTF-8 ('-X utf8', PYTHONIOENCODING), so
                # decode their output as UTF-8. 'text=True' alone decodes with
                # the console code page (cp1250 here). A byte that page cannot
                # map killed the reader thread and left 'stdout' as None.
                # Before the FAIL-line scan below read every suite's output,
                # that went unnoticed.
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=600,
            )
        except subprocess.TimeoutExpired:
            failures.append((test, -1, "TIMEOUT"))
            print(f"TIMEOUT {test}", flush=True)
            continue
        output = result.stdout + result.stderr
        if result.returncode != 0:
            tail = output[-1200:]
            failures.append((test, result.returncode, tail))
            print(f"FAIL {test} (exit {result.returncode})", flush=True)
        elif (fail_line := _reported_failure(result.stdout)) is not None:
            # Exit status 0, but the suite printed a failed check: count it as
            # a failure (see '_reported_failure').
            tail = output[-1200:]
            failures.append((test, result.returncode, tail))
            print(
                f"FAIL {test} (exit 0, but reported: {fail_line!r})",
                flush=True,
            )
        else:
            print(f"OK   {test}", flush=True)

    print(
        f"\n{len(tests) - len(failures)}/{len(tests)} suites passed",
        flush=True,
    )
    for test, code, tail in failures:
        print(f"\n--- {test} (exit {code}) ---\n{tail}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
