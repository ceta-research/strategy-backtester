"""Report Ruff findings that start on the new side of a pull request diff."""

import json
import os
import re
import shutil
import subprocess
import sys
from html import escape
from pathlib import Path


def git(*args):
    result = subprocess.run(["git", *args], capture_output=True, check=False)
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        if args[0] == "merge-base" and result.returncode == 1:
            detail = "base and head have no common ancestor"
        raise RuntimeError(f"git {args[0]} failed ({result.returncode}): {detail}")
    return result.stdout


def added_ranges(old, new):
    patch = git("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--text", "-U0", old, new)
    for start, count in re.findall(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", patch, re.MULTILINE):
        size = int(count or 1)
        if size:
            yield range(int(start), int(start) + size)


def changed_files(base, head):
    if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (base, head)):
        raise RuntimeError("Expected full base and head commit IDs")
    ancestor = git("merge-base", base, head).decode().strip()
    raw = git("diff", "--raw", "-z", "--no-abbrev", "--find-renames", "--diff-filter=AMRT",
              ancestor, head, "--")
    # Raw records keep paths NUL-delimited and give us both blobs even for a rename.
    fields = iter(raw.split(b"\0")[:-1])
    for header in fields:
        old_mode, mode, old, new, status = header[1:].decode().split()
        path = next(fields)
        if status.startswith("R"):
            path = next(fields)
        if not mode.startswith("100") or old == new or not path.endswith((b".py", b".pyi")):
            continue
        ranges = None
        if old_mode.startswith("100"):
            ranges = list(added_ranges(old, new))
            if not ranges:
                continue
        yield os.fsdecode(path), git("cat-file", "blob", new), ranges


def diagnostics(path, source):
    result = subprocess.run(
        ["ruff", "check", "--isolated", "--no-cache", "--select", "F401,F841",
         "--output-format", "json", f"--stdin-filename={path}", "-"],
        input=source, capture_output=True, check=False,
    )
    if result.returncode not in (0, 1):
        detail = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"Ruff failed ({result.returncode}) for {path}: {detail}")
    try:
        records = json.loads(result.stdout)
        if not isinstance(records, list) or bool(records) != bool(result.returncode):
            raise ValueError
        for item in records:
            row, column = item["location"]["row"], item["location"]["column"]
            code, message = item["code"], item["message"]
            if (not all(type(n) is int and n > 0 for n in (row, column))
                    or item["filename"] != str(Path(path).absolute())
                    or not isinstance(message, str) or not message):
                raise ValueError
            if code not in ("F401", "F841"):
                raise RuntimeError(f"Unexpected Ruff diagnostic at {path}:{row}: {code} {message}")
            yield row, column, code, message
    except (ValueError, KeyError, TypeError) as error:
        raise RuntimeError(f"Malformed Ruff report for {path}") from error


def main():
    if not shutil.which("ruff"):
        raise RuntimeError("Ruff not found on PATH")
    findings = []
    for path, source, ranges in changed_files(os.getenv("BASE_SHA", ""), os.getenv("HEAD_SHA", "")):
        for row, column, code, message in diagnostics(path, source):
            if ranges is None or any(row in span for span in ranges):
                findings.append(f"{path}:{row}:{column}: {code} {message}")

    count = f"Unused imports or variables on changed Python lines: {len(findings)}"
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8", errors="backslashreplace") as summary:
        print(f"## {count}", file=summary)
        if findings:
            print("\n<pre>", file=summary)
            for finding in findings:
                print(escape(" ".join(finding.splitlines())), file=summary)
            print("</pre>", file=summary)
    print(count)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError) as error:
        # Keep arbitrary filenames and tool output out of runner command syntax.
        detail = ascii(str(error)).replace("##[", r"##\[")
        sys.exit(f"Unused Python report failed: {detail}")
