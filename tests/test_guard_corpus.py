"""Feed guard-corpus.json to the real hook entry, `workflow.py hook --platform claude`.

Commands are only text on the hook's stdin; nothing in the corpus is ever run.
Put this file and guard-corpus.json in the package's tests/ folder, or set EW_ROOT.
Run `python3 workflow.py freeze` after any package edit, or the hook refuses every call.
"""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("EW_ROOT") or HERE.parent).resolve()
CASES = json.loads((HERE / "guard-corpus.json").read_text(encoding="utf-8"))


def decide(case, project):
    """pass, ask or deny; "error" when the hook itself failed."""
    payload = {"hook_event_name": "PreToolUse", "cwd": project, "tool_name": case["tool"],
               "tool_input": {"command": case["command"]}}
    ran = subprocess.run([sys.executable, "-B", str(ROOT / "workflow.py"), "hook", "--platform", "claude"],
                         input=json.dumps(payload), capture_output=True, text=True, timeout=60)
    if ran.returncode:
        return "error"
    return json.loads(ran.stdout).get("hookSpecificOutput", {}).get("permissionDecision", "pass")


def run_corpus():
    with tempfile.TemporaryDirectory() as project:
        subprocess.run(["git", "init", "-q", project], check=True)
        with ThreadPoolExecutor(8) as pool:
            return list(zip(CASES, pool.map(lambda case: decide(case, project), CASES)))


class GuardCorpus(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = run_corpus()

    def test_corpus_is_big_enough(self):
        self.assertGreaterEqual(sum(c["expect"] == "pass" for c in CASES), 45)
        self.assertGreaterEqual(sum(c["expect"] != "pass" for c in CASES), 45)
        self.assertEqual({c["tool"] for c in CASES}, {"Bash", "PowerShell"})

    def test_every_case(self):
        for case, got in self.results:
            with self.subTest(tool=case["tool"], command=case["command"]):
                self.assertEqual(got, case["expect"])


if __name__ == "__main__":
    unittest.main()
