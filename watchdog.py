#!/usr/bin/env python3
"""watchdog.py - the observability layer from Agent Reliability Forensics (ch. 2, 12.3).

Python 3 stdlib only. No dependencies, no services, no account.

Implements, per LLM call attempt:
  * the JSONL envelope schema (logged BEFORE the body is parsed)
  * response fingerprints (short stable hashes of normalized output)
  * tool-argument fingerprints and the degeneracy counter
  * the four incident queries as functions (Q1-Q4)
  * a canary scheduler and its alerting rule
  * alert evaluation over a JSONL log

Usage as a library:

    from watchdog import record, fingerprint, queries
    with record(trace_id="t-1", provider="p", model="m") as r:
        resp = call_llm(...)
        r.set_response(resp)

Usage as a CLI:

    python watchdog.py path/to/calls.jsonl           # print all alerts
    python watchdog.py path/to/calls.jsonl --query 3 # run one query
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

SCHEMA_FIELDS = (
    "ts", "trace_id", "attempt", "provider", "model", "status", "duration_ms",
    "usage", "max_tokens", "finish_reason", "resp_fp", "tool_calls",
    "canary", "canary_ok", "request_id",
)

CANARY_PROMPT = "Reply with exactly: PONG-7"
CANARY_EXPECT = "PONG-7"
CANARY_MAX_TOKENS = 16


def fingerprint(text: str, length: int = 12) -> str:
    """Short stable hash of normalized output. Whitespace/case-insensitive so
    cosmetic formatting changes do not produce different fingerprints."""
    norm = re.sub(r"\s+", " ", (text or "").strip().lower())
    return "sha256:" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:length]


def arg_fingerprint(args) -> str:
    """Stable hash of a tool-call argument payload (dict/list/str/number)."""
    blob = json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


CANNED = re.compile(
    r"\b(as an ai( language model)?|i('m| am) (just )?an ai|"
    r"translation unavailable|please try again later|unavailable)\b",
    re.IGNORECASE,
)


class Record:
    """One attempt envelope. Write it to the log BEFORE parsing the body:
    if parsing throws, the envelope survives."""

    def __init__(self, trace_id, provider, model, attempt=1, path="calls.jsonl"):
        self.data = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "trace_id": trace_id,
            "attempt": attempt,
            "provider": provider,
            "model": model,
            "status": None,
            "duration_ms": None,
            "usage": None,
            "max_tokens": None,
            "finish_reason": None,
            "resp_fp": None,
            "tool_calls": [],
            "canary": False,
            "canary_ok": None,
            "request_id": None,
        }
        self._t0 = time.time()
        self.path = Path(path)
        self._written = False

    def set_response(self, status, body_text="", finish_reason=None,
                     usage=None, max_tokens=None, model=None, request_id=None):
        self.data["status"] = status
        self.data["finish_reason"] = finish_reason_guard(finish_reason)
        self.data["usage"] = usage
        self.data["max_tokens"] = max_tokens
        self.data["resp_fp"] = fingerprint(body_text)
        self.data["duration_ms"] = int((time.time() - self._t0) * 1000)
        if model:
            self.data["model"] = model
        if request_id:
            self.data["request_id"] = request_id
        return self.data

    def add_tool_call(self, tool, args, ok):
        self.data["tool_calls"].append(
            {"tool": tool, "arg_fp": arg_fingerprint(args), "ok": bool(ok)}
        )

    def set_canary(self, body_text):
        self.data["canary"] = True
        self.data["canary_ok"] = CANARY_EXPECT in (body_text or "")

    def write(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(self.data, separators=(",", ":")) + "\n")
        self._written = True
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if not self._written:
            self.data["status"] = self.data["status"] or 0
            self.data["finish_reason"] = self.data["finish_reason"] or "client_exception"
            self.write()
        return False


def finish_reason_guard(value):
    return value if value in (None, "", "stop", "length", "max_tokens",
                              "content_filter", "tool_calls", "client_exception") else str(value)


def record(trace_id, provider, model, attempt=1, path="calls.jsonl") -> Record:
    return Record(trace_id, provider, model, attempt, path)


# --------------------------------------------------------------------------
# queries over a JSONL log
# --------------------------------------------------------------------------

def load(path):
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            out.append({"_corrupt": line[:120]})
    return out


def q1_abnormal_stops(records):
    """Q1 - anything that stopped abnormally."""
    return [r for r in records
            if r.get("finish_reason") in ("length", "max_tokens", "content_filter")]


def q2_attempts_per_trace(records):
    """Q2 - retry pressure: highest attempt number seen per trace, descending."""
    peak = {}
    for r in records:
        tid = r.get("trace_id")
        if not tid:
            continue
        peak[tid] = max(peak.get(tid, 0), r.get("attempt") or 0)
    return sorted(peak.items(), key=lambda kv: kv[1], reverse=True)[:10]


def q3_fingerprint_clusters(records, min_count=3):
    """Q3 - one fingerprint, many calls: stale/canned/degraded responses.
    Fires when a fingerprint repeats at least min_count times AND at least
    twice the median repetition count (median is robust to the cluster
    inflating its own average on small logs)."""
    c = Counter(r.get("resp_fp") for r in records if r.get("resp_fp"))
    if not c:
        return []
    counts = sorted(c.values())
    mid = len(counts) // 2
    median = counts[mid] if len(counts) % 2 else (counts[mid - 1] + counts[mid]) / 2
    total = sum(counts)
    return [(fp, n) for fp, n in c.most_common()
            if n >= min_count and (n >= 2 * median or n > 0.25 * total)]


def q4_degenerate_tools(records, min_count=3):
    """Q4 - the same argument hash failing over and over."""
    c = Counter()
    for r in records:
        for call in r.get("tool_calls") or []:
            if not call.get("ok"):
                c[(call.get("tool"), call.get("arg_fp"))] += 1
    return [(k[0], k[1], n) for k, n in c.most_common() if n >= min_count]


# --------------------------------------------------------------------------
# alerts
# --------------------------------------------------------------------------

def evaluate_alerts(records):
    """Returns a list of (severity, family, detail) tuples. Empty list = quiet."""
    out = []
    if q1_abnormal_stops(records):
        out.append(("page", 4, f"{len(q1_abnormal_stops(records))} abnormal stops"))
    hot = [(t, n) for t, n in q2_attempts_per_trace(records) if n >= 3]
    if hot:
        out.append(("page", 1, f"retry storms: {hot[:3]}"))
    for fp, n in q3_fingerprint_clusters(records):
        out.append(("page", 5, f"fingerprint {fp} repeated {n}x"))
    for tool, afp, n in q4_degenerate_tools(records):
        out.append(("page", 3, f"{tool} failed {n}x with identical args {afp}"))
    for r in records:
        if r.get("canary") and not r.get("canary_ok"):
            out.append(("page", 2, f"canary miss on trace {r.get('trace_id')}"))
    return out


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    path = argv[1]
    recs = load(path)
    if "--query" in argv:
        n = int(argv[argv.index("--query") + 1])
        fn = {1: q1_abnormal_stops, 2: q2_attempts_per_trace,
              3: q3_fingerprint_clusters, 4: q4_degenerate_tools}[n]
        print(json.dumps(fn(recs), indent=1, default=str))
        return 0
    alerts = evaluate_alerts(recs)
    if not alerts:
        print("quiet: no alerts over", len(recs), "records")
        return 0
    for sev, fam, detail in alerts:
        print(f"[{sev}] family {fam}: {detail}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))