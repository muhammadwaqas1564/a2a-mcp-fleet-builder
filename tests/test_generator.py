"""Repository tests: the generator validates specs, and every example generates a project whose own
test suite (real agent processes, A2A, MCP, review loop, crash-and-resume) passes.

Run from the repository root:  python -m unittest discover -s tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GEN = ROOT / "scripts" / "fleetgen.py"
EXAMPLES = sorted((ROOT / "examples").glob("*.json"))


def run(args, cwd=None, timeout=600):
    env = dict(os.environ)
    for k in list(env):                       # tests must not inherit a user's fleet settings
        if k.startswith("FLEET_"):
            env.pop(k)
    return subprocess.run([sys.executable, *args], cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=timeout)


class TestGenerator(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fleetgen-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_build_is_up_to_date(self):
        r = run([str(ROOT / "src" / "build.py"), "--check"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_examples_validate(self):
        self.assertTrue(EXAMPLES)
        for ex in EXAMPLES:
            r = run([str(GEN), str(ex), "--validate"])
            self.assertEqual(r.returncode, 0, f"{ex.name}: {r.stdout}{r.stderr}")

    def test_bad_specs_are_rejected_with_clear_messages(self):
        cases = {
            '{"name": "Bad Name", "description": "d", "workers": [{"id": "a", "role": "does one thing"}]}': "'name'",
            '{"name": "ok", "description": "d", "workers": [{"id": "a", "role": "does one thing", "tool": []}]}': "unknown key",
            '{"name": "ok", "description": "d", "workers": [{"id": "a", "role": "does one thing"}], "pipeline": ["b"]}': "not a worker id",
            '{"name": "ok", "description": "d", "workers": [{"id": "a", "role": "does one thing"}], "llm": {"api_key_env": "gsk_123"}}': "NAME",
        }
        for i, (spec, expected) in enumerate(cases.items()):
            p = self.tmp / f"bad{i}.json"
            p.write_text(spec, encoding="utf-8")
            r = run([str(GEN), str(p), "--validate"])
            self.assertEqual(r.returncode, 1)
            self.assertIn(expected, r.stderr)

    def test_existing_folder_is_protected(self):
        out = self.tmp / "fleet"
        self.assertEqual(run([str(GEN), str(EXAMPLES[0]), "--out", str(out)]).returncode, 0)
        agent = next((out / "agents").glob("[!_]*.py"))
        agent.write_text("def handle(task, ctx):\n    return {'text': 'custom'}\n", encoding="utf-8")
        self.assertEqual(run([str(GEN), str(EXAMPLES[0]), "--out", str(out)]).returncode, 1)
        self.assertEqual(run([str(GEN), str(EXAMPLES[0]), "--out", str(out), "--force"]).returncode, 0)
        self.assertIn("custom", agent.read_text(encoding="utf-8"))

    def test_every_example_generates_a_passing_project(self):
        for ex in EXAMPLES:
            with self.subTest(example=ex.stem):
                out = self.tmp / ex.stem
                r = run([str(GEN), str(ex), "--out", str(out)])
                self.assertEqual(r.returncode, 0, r.stderr)
                spec = json.loads((out / "fleet.json").read_text(encoding="utf-8"))
                for w in spec["workers"]:
                    self.assertTrue((out / "agents" / f"{w['id']}.py").exists())
                r = run(["-m", "unittest", "discover", "-s", "tests"], cwd=out)
                self.assertEqual(r.returncode, 0, f"{ex.stem} project tests failed:\n{r.stderr[-3000:]}")


if __name__ == "__main__":
    unittest.main()
