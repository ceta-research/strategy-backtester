"""Tests for the file list lib/cloud_orchestrator.py uploads to cloud compute."""

import ast
import os
import subprocess
import sys
import unittest
from textwrap import dedent

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.cloud_orchestrator import ROOT, CloudOrchestrator


def _imported_modules(path):
    """Repo files an uploaded file imports, at module level or inside a function."""
    found = set()
    with open(os.path.join(ROOT, path)) as f:
        tree = ast.parse(f.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
        else:
            continue
        for name in names:
            rel = name.replace(".", "/")
            for cand in (rel + ".py", rel + "/__init__.py"):
                if rel.split("/")[0] in ("engine", "lib") and os.path.isfile(os.path.join(ROOT, cand)):
                    found.add(cand)
    return found


class TestDiscoverFiles(unittest.TestCase):

    def test_intraday_cloud_imports_without_polars(self):
        # cloud_sweep.py installs only requests and PyYAML.
        check = dedent("""
            import sys
            from unittest import TestCase

            sys.modules["polars"] = None
            from engine.errors import DataFetchError, reading
            import engine.intraday_pipeline
            import scripts.cloud_main

            with TestCase().assertRaisesRegex(DataFetchError, "signal query failed .*TimeoutError"):
                with reading("signal query"):
                    raise TimeoutError("timed out")
        """)
        subprocess.run([sys.executable, "-c", check], cwd=ROOT, check=True)

    def test_standalone_scripts_can_import_implementation_shortfall(self):
        files = CloudOrchestrator(cr=None).discover_files("all")
        self.assertIn("lib/implementation_shortfall.py", files)
        self.assertIn("lib/backtest_result.py", files)

    def test_standalone_scripts_can_import_factor_validation(self):
        files = CloudOrchestrator(cr=None).discover_files("all")
        self.assertIn("lib/factor_validation.py", files)

    def test_eod_upload_includes_the_rule_evaluator_and_its_contract(self):
        files = CloudOrchestrator.__new__(CloudOrchestrator).discover_files("eod")
        self.assertIn("engine/rule_evaluator.py", files)
        self.assertIn("engine/signal_contract.py", files)

    def test_pipeline_upload_holds_every_repo_module_it_imports(self):
        orch = CloudOrchestrator(cr=None)
        for mode, entry in (("eod", "scripts/cloud_main_eod.py"), ("intraday", "scripts/cloud_main.py")):
            with self.subTest(mode=mode):
                files = set(orch.discover_files(mode))
                sources = {f for f in files if f.endswith(".py")} | {entry}
                missing = {m for f in sources for m in _imported_modules(f)} - files
                self.assertEqual(missing, set())


if __name__ == "__main__":
    unittest.main()
