#!/usr/bin/env python3
"""Tests for watchdog.py - run with: python -m unittest test_watchdog -v"""
import json
import tempfile
import unittest
from pathlib import Path

import watchdog


class TestFingerprint(unittest.TestCase):
    def test_stable_and_case_insensitive(self):
        self.assertEqual(watchdog.fingerprint("Hello World"),
                         watchdog.fingerprint("  hello   world "))

    def test_differs_on_content(self):
        self.assertNotEqual(watchdog.fingerprint("answer A"),
                            watchdog.fingerprint("answer B"))

    def test_arg_fp_ignores_key_order(self):
        self.assertEqual(watchdog.arg_fingerprint({"a": 1, "b": 2}),
                         watchdog.arg_fingerprint({"b": 2, "a": 1}))


class TestRecord(unittest.TestCase):
    def test_envelope_survives_exception(self):
        with tempfile.TemporaryDirectory() as td:
            p = str(Path(td) / "calls.jsonl")
            r = watchdog.record("t-1", "prov", "model", path=p)
            with self.assertRaises(RuntimeError):
                with r:
                    raise RuntimeError("body parse blew up")
            rec = json.loads(Path(p).read_text().strip())
            self.assertEqual(rec["finish_reason"], "client_exception")
            self.assertEqual(rec["trace_id"], "t-1")
            for f in watchdog.SCHEMA_FIELDS:
                self.assertIn(f, rec)

    def test_normal_path(self):
        with tempfile.TemporaryDirectory() as td:
            p = str(Path(td) / "calls.jsonl")
            with watchdog.record("t-2", "prov", "model", path=p) as r:
                r.set_response(200, "full answer", finish_reason="stop",
                               usage={"prompt_tokens": 5, "completion_tokens": 5},
                               max_tokens=4096, request_id="req_1")
                r.write()
            rec = json.loads(Path(p).read_text().strip())
            self.assertEqual(rec["status"], 200)
            self.assertEqual(rec["finish_reason"], "stop")
            self.assertTrue(rec["resp_fp"].startswith("sha256:"))


class TestQueries(unittest.TestCase):
    def _rec(self, **kw):
        base = {"trace_id": "t", "attempt": 1, "resp_fp": None, "tool_calls": []}
        base.update(kw)
        return base

    def test_q1(self):
        recs = [self._rec(finish_reason="stop"), self._rec(finish_reason="length")]
        self.assertEqual(len(watchdog.q1_abnormal_stops(recs)), 1)

    def test_q2(self):
        recs = [self._rec(trace_id="a", attempt=n) for n in (1, 2, 3)]
        self.assertEqual(watchdog.q2_attempts_per_trace(recs)[0], ("a", 3))

    def test_q3(self):
        recs = [self._rec(resp_fp="sha256:aaa")] * 5 + [self._rec(resp_fp="sha256:bbb")]
        clusters = watchdog.q3_fingerprint_clusters(recs, min_count=3)
        self.assertEqual(clusters, [("sha256:aaa", 5)])

    def test_q4(self):
        recs = [self._rec(tool_calls=[{"tool": "fetch", "arg_fp": "sha256:x", "ok": False}])] * 4
        deg = watchdog.q4_degenerate_tools(recs)
        self.assertEqual(deg, [("fetch", "sha256:x", 4)])


class TestAlerts(unittest.TestCase):
    def test_families_fire(self):
        recs = [
            {"trace_id": "t", "attempt": 1, "finish_reason": "length", "resp_fp": None, "tool_calls": []},
            {"trace_id": "t2", "attempt": 3, "finish_reason": "stop", "resp_fp": "sha256:z", "tool_calls": []},
            {"trace_id": "t2b", "attempt": 1, "finish_reason": "stop", "resp_fp": "sha256:z", "tool_calls": []},
            {"trace_id": "t2c", "attempt": 1, "finish_reason": "stop", "resp_fp": "sha256:z", "tool_calls": []},
            {"trace_id": "t3", "attempt": 1, "finish_reason": "stop", "resp_fp": "sha256:y",
             "tool_calls": [{"tool": "g", "arg_fp": "sha256:g", "ok": False}] * 3},
            {"trace_id": "t4", "attempt": 1, "canary": True, "canary_ok": False,
             "finish_reason": "stop", "resp_fp": None, "tool_calls": []},
        ]
        alerts = watchdog.evaluate_alerts(recs)
        fams = {fam for _, fam, _ in alerts}
        self.assertIn(4, fams)   # truncation
        self.assertIn(1, fams)   # retry storm
        self.assertIn(5, fams)   # fingerprint cluster (quota swallow)
        self.assertIn(3, fams)   # degeneracy
        self.assertIn(2, fams)   # canary miss

    def test_quiet(self):
        recs = [{"trace_id": "t", "attempt": 1, "finish_reason": "stop",
                 "resp_fp": "sha256:unique", "tool_calls": []}]
        self.assertEqual(watchdog.evaluate_alerts(recs), [])


if __name__ == "__main__":
    unittest.main()