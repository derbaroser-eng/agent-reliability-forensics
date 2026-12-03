## 3. Case file 01 — The retry storm that looked like a slow model

### What we saw

A summarization service. Nothing errored. Latency p95 climbed from 4s to 31s
over a week, and the support inbox slowly filled with "the AI is being slow"
— no wrong answers, no failures, just glacial responses. Cost per request
tripled. Every dashboard was "healthy".

### The fingerprint

The latency histogram had a fat right tail (lots of 20–40s calls) while the
*provider-side* latency — the duration of the actual HTTP round trip — was
normal (2–3s). That mismatch is the tell: the time is not in the network, it is
in *your own client between attempts*. Counting attempts per trace confirmed
it: a third of traces had 3–7 attempts.

### What was actually happening

The provider had tightened per-minute quotas. Our client's 429 handling was:

```python
for attempt in range(8):
    r = post(...)
    if r.status_code == 429:
        sleep(1)          # <-- the bug
        continue
    return r
```

A fixed 1-second sleep under a *per-minute* quota is a busy-wait. Every retry
landed inside the same quota window, consumed quota, and re-triggered the
limit. Eight attempts per request, eight quota tokens, at eight seconds per
request. The system was not slow. It was arguing with the rate limiter and
losing, politely, in a loop.

Worse: two of those attempts eventually succeeded, so the failure rate stayed
low enough that no alert fired. The cost was the only thing that looked wrong,
and cost alerts were on the *daily* budget, which absorbed it silently.

### The fix (and the small patch that would have prevented it)

```python
def call_with_backoff(req, max_attempts=5):
    delay = 0.5
    for attempt in range(1, max_attempts + 1):
        r = post(req)
        if r.status_code != 429:
            return r
        retry_after = r.headers.get("Retry-After")
        wait = float(retry_after) if retry_after else delay
        log({"attempt": attempt, "wait_s": wait, "quota_remaining": r.headers.get("X-RateLimit-Remaining")})
        sleep(wait * (0.5 + random.random()))   # jitter
        delay = min(delay * 2, 30)
    return r
```

Three rules from this one:

1. **Honor `Retry-After`.** If the server tells you when to come back, that is
   not a suggestion. Log the quota headers on every 429 — they tell you
   whether you are approaching a wall or already inside it.
2. **Add jitter.** Two workers waking from a synchronized backoff collide and
   re-trigger the limit together. Jitter de-synchronizes them.
3. **Alert on attempt count, not just error count.** `p95(attempts) > 1.5` is
   an early warning of a quota problem days before the error rate moves.

### The check you can run today

```bash
rg -c '"attempt":\s*[2-9]' calls.jsonl    # what share of calls retried?
rg '"attempt":\s*1' calls.jsonl | wc -l   # baseline share
```

If more than 5% of your traffic retries, you have a client-side capacity
problem regardless of what the provider says.

---

## 4. Case file 02 — Cached stale context: yesterday's truth, today's timestamp

### What we saw

A support-bot rollout. New policy documents were uploaded nightly at 02:00.
For two days the bot answered with the *old* policy, confidently and in full
detail, while the admin panel showed the new policy as active. No error
anywhere. The bot even quoted the version date of the old document — the one
we had replaced.

### The fingerprint

Response fingerprints for semantically different inputs were identical, and
the canary's answer text drifted away from the expected string while the
canary's *latency* dropped to near zero. Near-zero latency plus wrong content
is a cache hit, every time. Something was serving an old answer through the
new pipeline.

### What was actually happening

We had prefix caching at the provider enabled with a long TTL, and our system
prompt was assembled as `[system prompt][documents]`. The documents changed at
02:00; the system prompt string did not. The cache key covered the *prefix*,
which was byte-identical, so every request after the update got the cached
completion path. The model was never consulted about the new documents at all
until the cache expired — a window we had never measured.

### The fix

1. **Put volatile content last, or outside the cached prefix.** We moved the
   document block to the end of the prompt and set the cache TTL to one
   deployment window instead of one week.
2. **Version every context block.** Each document block carries
   `doc_version` and the version string is part of the request payload *and*
   logged. A response whose `doc_version` predates the latest upload is a bug
   by definition.
3. **Canary after every content update.** After a document push, the canary
   prompt asks a question whose answer changed with the update. If the canary
   fails, the pipeline is serving stale context and the alarm is immediate.

### The lesson
