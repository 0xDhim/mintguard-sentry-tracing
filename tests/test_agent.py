import collections
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import agent  # noqa: E402


def span_ops(capture_path):
    ops, names, errors = collections.Counter(), collections.Counter(), 0
    for line in open(capture_path, encoding="utf-8", errors="replace"):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue

        def walk(o):
            nonlocal errors
            if isinstance(o, dict):
                attrs = o.get("attributes") or {}
                op = attrs.get("sentry.op")
                if isinstance(op, dict):
                    op = op.get("value")
                if isinstance(op, str):
                    ops[op] += 1
                if isinstance(o.get("name"), str):
                    names[o["name"]] += 1
                if o.get("status") == "error":
                    errors += 1
                for x in o.values():
                    walk(x)
            elif isinstance(o, list):
                for x in o:
                    walk(x)

        walk(obj)
    return ops, names, errors


class ToolTests(unittest.TestCase):
    def test_parse_fee_indonesian_decimal_comma(self):
        self.assertEqual(agent.parse_fee("Biaya redeem: 0,005 BNB", "v2")["fee"], 0.005)

    def test_parse_fee_v1_fails_on_decimal_comma(self):
        with self.assertRaises(ValueError):
            agent.parse_fee("Biaya redeem: 0,005 BNB", "v1")

    def test_outline_is_capped_and_keeps_fee_line(self):
        out = agent.read_announcement(os.path.join(ROOT, "sample_announcement.txt"), "v2")
        self.assertLessEqual(len(out), 1200)
        self.assertIn("0,005 BNB", out)


class TraceShapeTests(unittest.TestCase):
    def run_agent(self, version):
        with tempfile.TemporaryDirectory() as td:
            capture = os.path.join(td, "capture.bin")
            env = dict(os.environ, SENTRY_CAPTURE_FILE=capture)
            env.pop("SENTRY_DSN", None)
            env.pop("GEMINI_API_KEY", None)
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "agent.py"), "--version", version],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout), span_ops(capture)

    def test_v1_trace_has_broken_tool_and_retry(self):
        out, (ops, names, errors) = self.run_agent("v1")
        self.assertEqual(out["stats"]["tool_errors"], 2)
        self.assertIsNone(out["result"]["fee"])
        self.assertGreaterEqual(ops["gen_ai.invoke_agent"], 1)
        self.assertGreaterEqual(ops["gen_ai.chat"], 5)
        self.assertGreaterEqual(ops["gen_ai.execute_tool"], 4)
        self.assertGreaterEqual(errors, 1)

    def test_v2_trace_clean_and_fee_known(self):
        out, (ops, names, errors) = self.run_agent("v2")
        self.assertEqual(out["stats"]["tool_errors"], 0)
        self.assertEqual(out["result"]["fee"]["fee"], 0.005)
        self.assertGreaterEqual(ops["gen_ai.invoke_agent"], 1)
        self.assertGreaterEqual(ops["gen_ai.chat"], 4)
        self.assertGreaterEqual(ops["gen_ai.execute_tool"], 3)


if __name__ == "__main__":
    unittest.main()
