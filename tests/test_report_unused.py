"""Offline checks for the pull request report, using synthetic Git objects."""

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from scripts import report_unused

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "scripts" / "report_unused.py"
WORKFLOW = ROOT / ".github" / "workflows" / "unused-python.yml"
requires_ruff = unittest.skipUnless(shutil.which("ruff"), "requires Ruff on PATH")


class TestReport(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.summary = self.repo / "summary.md"
        self.env = {
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "RAYON_NUM_THREADS": "1",
        }
        self.git("init", "--bare", "-q")

    def git(self, *args, data=""):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
            cwd=self.repo, env=self.env, input=data, text=True, capture_output=True, check=True,
        ).stdout.strip()

    def revision(self, files, parent=None):
        entries = []
        for path, source in files.items():
            blob = self.git("hash-object", "-w", "--stdin", data=source)
            entries.append(f"100644 blob {blob}\t{path}\0")
        tree = self.git("mktree", "-z", data="".join(entries))
        parents = ["-p", parent] if parent else []
        return self.git("commit-tree", tree, *parents, data="fixture")

    def report(self, base, head):
        self.summary.write_text("")
        return subprocess.run(
            [sys.executable, "-I", str(REPORT)], cwd=self.repo, capture_output=True, text=True,
            env={**self.env, "BASE_SHA": base, "HEAD_SHA": head}, check=False,
        )

    def findings(self, base, head):
        result = self.report(base, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.summary.read_text()

    @requires_ruff
    def test_only_new_findings_are_advisory(self):
        (self.repo / "ruff.toml").write_text('lint.ignore = ["F401", "F841"]\n')
        path = "two words.py"
        before = (
            "import os\n"
            "from pathlib import Path\n"
            "Path('executed').touch()\n"
            "def f():\n"
            "    return 1\n"
        )
        base = self.revision({path: before})
        after = "import sys\nimport re  # noqa: F401\n" + before.replace(
            "    return 1", "    unused = 1"
        )
        head = self.revision({path: after}, base)
        (self.repo / path).write_text(after)

        summary = self.findings(base, head)
        self.assertIn("two words.py:1:8: F401", summary)
        self.assertIn("two words.py:7:5: F841", summary)
        self.assertEqual(summary.count("F401"), 1)
        self.assertFalse((self.repo / "executed").exists())

    @requires_ruff
    def test_import_used_outside_the_patch_is_clean(self):
        body = "print(math.pi)\n"
        base = self.revision({"example.py": body})
        head = self.revision({"example.py": "import math\n" + body}, base)
        self.assertIn("changed Python lines: 0", self.findings(base, head))

    @requires_ruff
    def test_change_inside_an_existing_assignment_is_clean(self):
        body = "def f():\n    existing = (\n        1\n    )\n"
        base = self.revision({"example.py": body})
        head = self.revision({"example.py": body.replace("1", "2")}, base)
        self.assertIn("changed Python lines: 0", self.findings(base, head))

    @requires_ruff
    def test_merge_base_and_edited_rename(self):
        source = "import existing\n\ndef answer():\n    return 42\n"
        common = self.revision({"old name.py": source, "unchanged.py": "import untouched\n"})
        base = self.revision({"old name.py": "", "unchanged.py": ""}, common)
        head = self.revision({
            "new name.py": source + "import math\n",
            "unchanged.py": "import untouched\n",
            "<added>.py": "import random\n",
        }, common)
        summary = self.findings(base, head)
        self.assertIn("new name.py:5:8: F401", summary)
        self.assertIn("&lt;added&gt;.py:1:8: F401", summary)
        self.assertEqual(summary.count("F401"), 2)

    @requires_ruff
    def test_no_added_python_lines(self):
        source = "import os\nimport sys\n"
        files = {"old.py": source}
        base = self.revision(files)
        for case, changed in {
            "empty": files,
            "non-Python": {**files, "notes.txt": "import math\n"},
            "deleted": {},
            "pure rename": {"new.py": source},
            "deleted line": {"old.py": "import sys\n"},
        }.items():
            with self.subTest(case=case):
                summary = self.findings(base, self.revision(changed, base))
                self.assertIn("changed Python lines: 0", summary)

    @requires_ruff
    def test_missing_history_fails(self):
        head = self.revision({})
        unrelated = self.revision({"other.py": ""})
        for base, reason in (("a" * 40, "git merge-base failed"), (unrelated, "no common ancestor")):
            with self.subTest(reason=reason):
                result = self.report(base, head)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
                self.assertEqual(self.summary.read_text(), "")

    def test_missing_ruff_fails_even_for_an_empty_diff(self):
        base = self.revision({})
        self.env["PATH"] = str(self.repo)
        result = self.report(base, base)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Ruff not found", result.stderr)
        self.assertEqual(self.summary.read_text(), "")


class TestDiagnostics(unittest.TestCase):
    def check_failure(self, status, output, error):
        result = subprocess.CompletedProcess(["ruff"], status, output, b"tool error")
        with patch.object(subprocess, "run", return_value=result), self.assertRaisesRegex(RuntimeError, error):
            list(report_unused.diagnostics("file.py", b"import os\n"))

    def test_tool_error(self):
        self.check_failure(2, b"", "Ruff failed .*tool error")

    def test_malformed_report(self):
        for output in (b"not JSON", b"{}", b"[]", b"[{}]"):
            with self.subTest(output=output):
                self.check_failure(1, output, "Malformed Ruff report")

    def test_invalid_location_or_path(self):
        record = {"filename": str(Path("file.py").absolute()), "code": "F401",
                  "message": "unused", "location": {"row": 1, "column": 8}}
        for change in ({"location": {"row": 0, "column": 8}}, {"filename": "other.py"}):
            self.check_failure(1, json.dumps([{**record, **change}]), "Malformed Ruff report")


class TestWorkflow(unittest.TestCase):
    def test_standalone_read_only_pull_request(self):
        workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(workflow["on"], "pull_request")
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(list(workflow["jobs"]), ["report"])
        job = workflow["jobs"]["report"]
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertTrue(0 < int(job["timeout-minutes"]) <= 15)
        self.assertNotIn("continue-on-error", job)
        steps = job["steps"]
        for step in steps:
            self.assertNotIn("continue-on-error", step)
            self.assertNotIn("${{", step.get("run", ""))
        checkout = next(s for s in steps if s.get("uses", "").startswith("actions/checkout@"))
        head = "${{ github.event.pull_request.head.sha }}"
        with self.subTest("default pull request checkout"):
            self.assertNotIn("ref", checkout["with"])
        self.assertEqual(checkout["with"]["fetch-depth"], "0")
        self.assertEqual(checkout["with"]["persist-credentials"], "false")
        install, verify, report = [s for s in steps if "run" in s]
        self.assertIn("ruff==0.17.8", shlex.split(install["run"]))
        script = REPORT.relative_to(ROOT).as_posix()
        self.assertEqual(report["env"], {
            "BASE_SHA": "${{ github.event.pull_request.base.sha }}", "HEAD_SHA": head,
        })
        self.assertEqual(shlex.split(report["run"]), ["python", "-I", script])

        with self.subTest("helper added only on base after the PR branched"):
            base_files = {script: REPORT.read_bytes()}
            head_files = {"feature.py": b"import os\n"}
            trees = {
                report["env"]["BASE_SHA"]: base_files,
                head: head_files,
                None: {**base_files, **head_files},  # Default pull_request merge checkout.
            }
            files = trees[checkout["with"].get("ref")]
            self.assertIn(script, files)
            self.assertIn("feature.py", files)
            digest = hashlib.sha256(files[script]).hexdigest()
            self.assertEqual(shlex.split(verify["run"]), [
                "echo", f"{digest}  {script}", "|", "sha256sum", "--check",
            ])
